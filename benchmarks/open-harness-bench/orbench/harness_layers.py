"""Resolve manifest layers into verified, in-memory artifacts.

Pure resolution only: no writes, no runtime, no registry. ``load_layer_manifest``
needs PyYAML; ``resolve_layers`` does not.

Inputs mirror the manifest maps, for example in
experiments/exchange_rl/model_skill_ablation.yaml:

    layers:   {receipt-recovery: {kind: skill, artifact: layers/receipt-recovery.md}}
    bindings: {agent.instructions: [receipt-recovery]}

Optional per-layer ``digest`` may be ``"<hex>"`` or ``"sha256:<hex>"``.

A ``kind: lora`` layer must name its base model, pinned immutably:

    base_model: {id: org/base, revision: <40 hex commit | sha256:<64 hex>>}

Each slot that binds a LoRA is ``<actor>.<slot>``. The caller passes
``actor_models`` mapping each actor to the ``{id, revision}`` it runs on, and
that must equal the LoRA's base model.

Any problem raises ``LayerError``; no partial result is returned.
"""

from __future__ import annotations

import errno
import hashlib
import math
import os
import re
import stat
from pathlib import Path

__all__ = ["LayerError", "MAX_ARTIFACT_BYTES", "MAX_TOTAL_ARTIFACT_BYTES", "load_layer_manifest", "resolve_layers"]

MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
MAX_TOTAL_ARTIFACT_BYTES = 200 * 1024 * 1024

_LAYER_KEYS = {"kind", "artifact", "digest", "base_model"}
_BASE_MODEL_KEYS = {"id", "revision"}
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")


class LayerError(ValueError):
    """Raised for any malformed, unsafe, unknown or mismatched layer input."""


def _normalize_digest(value, where: str) -> str:
    if not isinstance(value, str):
        raise LayerError(f"{where}: digest must be a string")
    text = value.strip().lower()
    if text.startswith("sha256:"):
        text = text[len("sha256:"):]
    if not _HEX64.match(text):
        raise LayerError(f"{where}: digest must be 64 hex digits")
    return text


def _normalize_revision(value, where: str) -> str:
    """Accept only immutable revisions: a full commit or a sha256 digest."""
    if not isinstance(value, str):
        raise LayerError(f"{where}: revision must be a string")
    text = value.strip().lower()
    if _HEX40.match(text):
        return text
    if text.startswith("sha256:") and _HEX64.match(text[len("sha256:"):]):
        return text
    raise LayerError(
        f"{where}: revision must be a full 40 hex commit or sha256:<64 hex>, got {value!r}"
    )


def _normalize_base_model(value, where: str) -> dict:
    if not isinstance(value, dict):
        raise LayerError(f"{where}: base_model must be a mapping with id and revision")
    unknown = set(value) - _BASE_MODEL_KEYS
    if unknown or set(value) != _BASE_MODEL_KEYS:
        raise LayerError(f"{where}: base_model needs exactly id and revision")
    model_id = value["id"]
    if not isinstance(model_id, str) or not model_id.strip():
        raise LayerError(f"{where}: base_model id must be a non-empty string")
    return {
        "id": model_id.strip(),
        "revision": _normalize_revision(value["revision"], f"{where} base_model"),
    }


def _read_artifact(manifest_dir: Path, name: str, rel: str, *, max_bytes: int = MAX_ARTIFACT_BYTES) -> bytes:
    where = f"layer {name!r}"
    if not rel or "\x00" in rel or Path(rel).is_absolute():
        raise LayerError(f"{where}: artifact must be a relative path")
    root = manifest_dir.resolve()
    # realpath resolves symlinks, so a link pointing outside the manifest
    # directory fails the containment check below.
    resolved = (root / rel).resolve()
    if not resolved.is_relative_to(root):
        raise LayerError(f"{where}: artifact escapes manifest directory")
    rel_norm = os.path.normpath(rel)
    if os.path.isabs(rel_norm) or rel_norm in ("", ".", "..") or rel_norm.startswith(".." + os.sep):
        raise LayerError(f"{where}: artifact escapes manifest directory")
    parts = [p for p in Path(rel_norm).parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise LayerError(f"{where}: artifact escapes manifest directory")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | nofollow
    file_flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
    try:
        cur_fd = os.open(root, dir_flags)
    except OSError as exc:
        raise LayerError(f"{where}: manifest directory is not readable") from exc
    fd = -1
    try:
        for seg in parts[:-1]:
            try:
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise LayerError(f"{where}: artifact symlinks are not supported") from exc
                raise LayerError(f"{where}: artifact is not a readable file") from exc
            old_fd = cur_fd
            cur_fd = next_fd
            os.close(old_fd)
        try:
            fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise LayerError(f"{where}: artifact symlinks are not supported") from exc
            raise LayerError(f"{where}: artifact is not a readable file") from exc
    finally:
        os.close(cur_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise LayerError(f"{where}: artifact is not a regular file")
        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise LayerError(f"{where}: artifact exceeds {max_bytes} bytes")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _check_layer(name, definition):
    where = f"layer {name!r}"
    if not isinstance(name, str) or not name:
        raise LayerError("layer names must be non-empty strings")
    if not isinstance(definition, dict):
        raise LayerError(f"{where}: definition must be a mapping")
    unknown = set(definition) - _LAYER_KEYS
    if unknown:
        raise LayerError(f"{where}: unknown keys {sorted(map(str, unknown))}")
    kind = definition.get("kind")
    artifact = definition.get("artifact")
    if not isinstance(kind, str) or not kind:
        raise LayerError(f"{where}: kind must be a non-empty string")
    if not isinstance(artifact, str) or not artifact:
        raise LayerError(f"{where}: artifact must be a non-empty string")
    digest = definition.get("digest")
    if digest is not None:
        digest = _normalize_digest(digest, where)
    base_model = None
    if kind == "lora":
        if "base_model" not in definition:
            raise LayerError(f"{where}: kind lora requires base_model")
        base_model = _normalize_base_model(definition["base_model"], where)
    elif "base_model" in definition:
        raise LayerError(f"{where}: base_model is only allowed for kind lora")
    return kind, artifact, digest, base_model


def _check_actor_models(actor_models) -> dict:
    """Validate the root-level ``actor_models`` map when it is supplied."""
    if not isinstance(actor_models, dict):
        raise LayerError("actor_models must be a mapping")
    checked = {}
    for actor, model in actor_models.items():
        where = f"actor_models {actor!r}"
        if not isinstance(actor, str) or not actor:
            raise LayerError("actor_models keys must be non-empty strings")
        checked[actor] = _normalize_base_model(model, where)
    return checked


def _actor_of(slot: str) -> str:
    actor, dot, _ = slot.rpartition(".")
    if not dot or not actor:
        raise LayerError(f"slot {slot!r}: a LoRA slot must be <actor>.<slot>")
    return actor


def load_layer_manifest(source):
    """Parse manifest YAML from ``bytes`` or ``str`` with duplicate keys rejected.

    PyYAML's SafeLoader silently keeps the last of two equal keys, which can
    override a binding without notice. This loader raises ``LayerError``
    instead. The root must be a mapping.
    """
    import yaml  # lazy: only manifest loading needs PyYAML

    class _StrictLoader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            if self.check_event(yaml.AliasEvent):
                raise LayerError("YAML aliases are not allowed in harness manifests")
            return super().compose_node(parent, index)

    def _construct_mapping(loader, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=True)
            try:
                duplicate = key in seen
            except TypeError as exc:  # unhashable key, such as a list
                raise LayerError(f"unhashable YAML mapping key: {exc}") from exc
            if duplicate:
                raise LayerError(f"duplicate YAML mapping key {key!r}")
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep=True)

    def _construct_float(loader, node):
        value = yaml.SafeLoader.construct_yaml_float(loader, node)
        if not math.isfinite(value):
            raise LayerError(f"non-finite YAML float is not allowed: {node.value!r}")
        return value

    _StrictLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
    )
    _StrictLoader.add_constructor(
        "tag:yaml.org,2002:float", _construct_float
    )
    try:
        data = yaml.load(source, Loader=_StrictLoader)
    except LayerError:
        raise
    except yaml.YAMLError as exc:
        raise LayerError(f"manifest is not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise LayerError("manifest root must be a mapping")
    return data


def resolve_layers(manifest_dir, layers, bindings, *, actor_models=None, max_total_bytes=MAX_TOTAL_ARTIFACT_BYTES):
    """Return ``(artifacts, locked_bindings)``.

    ``artifacts`` maps layer name -> ``{"kind", "digest", "size", "bytes"}``
    where ``digest`` is ``"sha256:<hex>"``. A ``kind: lora`` entry also has a
    ``base_model`` of ``{"id", "revision"}``.

    ``locked_bindings`` maps each target slot -> list of digests, in the order
    the layer names appear in the binding. A layer bound to several slots
    yields the same artifact entry in each.

    ``actor_models`` maps actor name -> ``{"id", "revision"}``. It is optional
    for skills and other ordinary layers. Each bound LoRA needs the actor
    prefix of its slot present here, with a matching base model.
    """
    if not isinstance(layers, dict):
        raise LayerError("layers must be a mapping")
    if not isinstance(bindings, dict):
        raise LayerError("bindings must be a mapping")
    if type(max_total_bytes) is not int or max_total_bytes < 0:
        raise LayerError("max_total_bytes must be a non-negative integer")
    checked_actors = None if actor_models is None else _check_actor_models(actor_models)
    base = Path(manifest_dir)

    artifacts: dict[str, dict] = {}
    total_bytes = 0
    for name, definition in layers.items():
        kind, rel, expected, base_model = _check_layer(name, definition)
        remaining = max_total_bytes - total_bytes
        if remaining < 0:
            raise LayerError(f"total artifact bytes exceed {max_total_bytes}")
        per_limit = min(MAX_ARTIFACT_BYTES, remaining)
        try:
            data = _read_artifact(base, name, rel, max_bytes=per_limit)
        except LayerError as exc:
            if "exceeds" in str(exc) and remaining < MAX_ARTIFACT_BYTES:
                raise LayerError(f"total artifact bytes exceed {max_total_bytes}") from exc
            raise
        total_bytes += len(data)
        if total_bytes > max_total_bytes:
            raise LayerError(f"total artifact bytes exceed {max_total_bytes}")
        actual = hashlib.sha256(data).hexdigest()
        if expected is not None and actual != expected:
            raise LayerError(
                f"layer {name!r}: digest mismatch (expected sha256:{expected}, "
                f"got sha256:{actual})"
            )
        entry = {
            "kind": kind,
            "digest": f"sha256:{actual}",
            "size": len(data),
            "bytes": data,
        }
        if base_model is not None:
            entry["base_model"] = base_model
        artifacts[name] = entry

    locked: dict[str, list[str]] = {}
    for slot, names in bindings.items():
        if not isinstance(slot, str) or not slot:
            raise LayerError("binding slots must be non-empty strings")
        if not isinstance(names, list):
            raise LayerError(f"slot {slot!r}: binding must be a list of layer names")
        seen: set[str] = set()
        digests: list[str] = []
        for layer_name in names:
            if not isinstance(layer_name, str) or not layer_name:
                raise LayerError(f"slot {slot!r}: layer names must be non-empty strings")
            if layer_name in seen:
                raise LayerError(f"slot {slot!r}: duplicate layer {layer_name!r}")
            seen.add(layer_name)
            if layer_name not in artifacts:
                raise LayerError(f"slot {slot!r}: unknown layer {layer_name!r}")
            entry = artifacts[layer_name]
            if entry["kind"] == "lora":
                _check_lora_binding(slot, layer_name, entry["base_model"], checked_actors)
            digests.append(entry["digest"])
        locked[slot] = digests
    return artifacts, locked


def _check_lora_binding(slot, layer_name, base_model, checked_actors):
    actor = _actor_of(slot)
    where = f"slot {slot!r}: lora {layer_name!r}"
    if checked_actors is None or actor not in checked_actors:
        raise LayerError(f"{where}: actor_models has no entry for actor {actor!r}")
    actor_model = checked_actors[actor]
    if actor_model["id"] != base_model["id"] or actor_model["revision"] != base_model["revision"]:
        raise LayerError(
            f"{where}: base model mismatch for actor {actor!r} "
            f"(LoRA {base_model['id']}@{base_model['revision']}, "
            f"actor {actor_model['id']}@{actor_model['revision']})"
        )
