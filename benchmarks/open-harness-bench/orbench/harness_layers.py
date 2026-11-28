"""Resolve manifest layers into verified, in-memory artifacts.

Pure resolution only: no writes, no runtime, no registry, no third-party deps.

Inputs mirror the manifest maps, for example in
experiments/exchange_rl/model_skill_ablation.yaml:

    layers:   {receipt-recovery: {kind: skill, artifact: layers/receipt-recovery.md}}
    bindings: {agent.instructions: [receipt-recovery]}

Optional per-layer ``digest`` may be ``"<hex>"`` or ``"sha256:<hex>"``.

Any problem raises ``LayerError``; no partial result is returned.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

__all__ = ["LayerError", "resolve_layers"]

_LAYER_KEYS = {"kind", "artifact", "digest"}
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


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


def _read_artifact(manifest_dir: Path, name: str, rel: str) -> bytes:
    where = f"layer {name!r}"
    if not rel or Path(rel).is_absolute():
        raise LayerError(f"{where}: artifact must be a relative path")
    root = manifest_dir.resolve()
    # realpath resolves symlinks, so a link pointing outside the manifest
    # directory fails the containment check below.
    target = (root / rel).resolve()
    if not target.is_relative_to(root):
        raise LayerError(f"{where}: artifact escapes manifest directory")
    if not target.is_file():
        raise LayerError(f"{where}: artifact is not a readable file")
    with open(target, "rb") as handle:  # read exactly once
        return handle.read()


def _check_layer(name, definition) -> tuple[str, str, str | None]:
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
    return kind, artifact, digest


def resolve_layers(manifest_dir, layers, bindings):
    """Return ``(artifacts, locked_bindings)``.

    ``artifacts`` maps layer name -> ``{"kind", "digest", "size", "bytes"}``
    where ``digest`` is ``"sha256:<hex>"``.

    ``locked_bindings`` maps each target slot -> list of digests, in the order
    the layer names appear in the binding. A layer bound to several slots
    yields the same artifact entry in each.
    """
    if not isinstance(layers, dict):
        raise LayerError("layers must be a mapping")
    if not isinstance(bindings, dict):
        raise LayerError("bindings must be a mapping")
    base = Path(manifest_dir)

    artifacts: dict[str, dict] = {}
    for name, definition in layers.items():
        kind, rel, expected = _check_layer(name, definition)
        data = _read_artifact(base, name, rel)
        actual = hashlib.sha256(data).hexdigest()
        if expected is not None and actual != expected:
            raise LayerError(
                f"layer {name!r}: digest mismatch (expected sha256:{expected}, "
                f"got sha256:{actual})"
            )
        artifacts[name] = {
            "kind": kind,
            "digest": f"sha256:{actual}",
            "size": len(data),
            "bytes": data,
        }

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
            digests.append(artifacts[layer_name]["digest"])
        locked[slot] = digests
    return artifacts, locked
