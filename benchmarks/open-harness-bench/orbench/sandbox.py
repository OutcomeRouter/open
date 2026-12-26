"""Hardened OCI/Docker sandbox profile validation and resolution for Open Harness Bench."""

from __future__ import annotations

import hashlib
import math
import re
from pathlib import Path
from typing import Any

from orbench.provenance import _read_regular_file

SANDBOX_MODES = ("local", "hardened-docker")
DEFAULT_COMPOSE_REL = Path("sandbox") / "compose.hardened.yaml"
DEFAULT_DOCKERFILE_REL = Path("sandbox") / "Dockerfile.hardened"

_MAX_COMPOSE_BYTES = 256 * 1024
_MAX_PIDS_LIMIT = 512
_MAX_MEM_BYTES = 16 * 1024 * 1024 * 1024  # 16 GiB
_MAX_TMPFS_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
_MAX_CPUS = 16.0

_UID_GID_RE = re.compile(r"^[1-9][0-9]*:[1-9][0-9]*$")
_MEM_SIZE_RE = re.compile(r"^([0-9]+)(b|k|kb|kib|m|mb|mib|g|gb|gib)?$", re.IGNORECASE)
_SIZE_MULTIPLIERS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024**2,
    "mb": 1024**2,
    "mib": 1024**2,
    "g": 1024**3,
    "gb": 1024**3,
    "gib": 1024**3,
}
_FORBIDDEN_SECURITY_OPTS = frozenset({
    "seccomp:unconfined",
    "seccomp=unconfined",
    "apparmor:unconfined",
    "apparmor=unconfined",
    "label:disable",
    "label=disable",
    "no-new-privileges:false",
    "no-new-privileges=false",
})


def _benchmark_root() -> Path:
    return Path(__file__).resolve().parents[1]


def hardened_docker_compose_path() -> Path:
    """Return the path to the repo's hardened Docker Compose sandbox profile."""
    root = _benchmark_root()
    sandbox_dir = root / "sandbox"
    if sandbox_dir.is_symlink():
        raise ValueError(f"Sandbox directory must not be a symlink: {sandbox_dir}")
    compose_path = root / DEFAULT_COMPOSE_REL
    if compose_path.is_symlink():
        raise ValueError(f"Hardened compose file must not be a symlink: {compose_path}")
    if not compose_path.is_file():
        raise FileNotFoundError(f"Hardened compose file not found: {compose_path}")
    return compose_path


def _load_strict_yaml(raw: bytes) -> dict[str, Any]:
    """Parse YAML rejecting aliases, duplicate keys, and non-finite floats."""
    import yaml

    class _StrictLoader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            if self.check_event(yaml.AliasEvent):
                raise ValueError("YAML aliases are not allowed in sandbox compose files")
            return super().compose_node(parent, index)

    def _construct_mapping(loader, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=True)
            try:
                duplicate = key in seen
            except TypeError as exc:
                raise ValueError(f"Unhashable YAML mapping key in compose file: {exc}") from exc
            if duplicate:
                raise ValueError(f"Duplicate YAML mapping key in compose file: {key!r}")
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep=True)

    def _construct_float(loader, node):
        value = yaml.SafeLoader.construct_yaml_float(loader, node)
        if not math.isfinite(value):
            raise ValueError(f"Non-finite YAML float in compose file: {node.value!r}")
        return value

    _StrictLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
    )
    _StrictLoader.add_constructor("tag:yaml.org,2002:float", _construct_float)
    try:
        data = yaml.load(raw, Loader=_StrictLoader)
    except ValueError:
        raise
    except yaml.YAMLError as exc:
        raise ValueError(f"Invalid YAML in hardened compose file: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Hardened compose root must be a mapping")
    return data


def _parse_size_bytes(value: Any, label: str, *, max_bytes: int) -> int:
    if type(value) is int:
        if value <= 0 or value > max_bytes:
            raise ValueError(f"{label} must be between 1 and {max_bytes} bytes, got {value!r}")
        return value
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a positive byte size string or integer, got {value!r}")
    match = _MEM_SIZE_RE.match(value.strip())
    if not match:
        raise ValueError(f"{label} must be a positive byte size (e.g. '1g', '128m'), got {value!r}")
    amount = int(match.group(1))
    unit = (match.group(2) or "").lower()
    total = amount * _SIZE_MULTIPLIERS[unit]
    if total <= 0 or total > max_bytes:
        raise ValueError(f"{label} must be between 1 and {max_bytes} bytes, got {value!r}")
    return total


def _validate_tmpfs(tmpfs: Any, where: str) -> dict[str, set[str]]:
    if not isinstance(tmpfs, list) or not tmpfs or not all(isinstance(item, str) for item in tmpfs):
        raise ValueError(f"{where}: tmpfs must be a non-empty list of mount strings")
    parsed: dict[str, set[str]] = {}
    for entry in tmpfs:
        target, sep, opts_raw = entry.partition(":")
        target = target.strip()
        if not target.startswith("/") or not sep or not opts_raw.strip():
            raise ValueError(f"{where}: tmpfs entry must specify explicit bounded options: {entry!r}")
        if target in parsed:
            raise ValueError(f"{where}: duplicate tmpfs target {target!r}")
        opts = {opt.strip() for opt in opts_raw.split(",") if opt.strip()}
        if "suid" in opts or "dev" in opts:
            raise ValueError(f"{where}: tmpfs {target!r} must not allow suid or dev")
        if "nosuid" not in opts or "nodev" not in opts:
            raise ValueError(f"{where}: tmpfs {target!r} must enforce nosuid and nodev")
        size_opts = [opt for opt in opts if opt.startswith("size=")]
        if len(size_opts) != 1:
            raise ValueError(f"{where}: tmpfs {target!r} must specify a single size=<limit> option")
        _parse_size_bytes(size_opts[0].split("=", 1)[1], f"{where}: tmpfs {target!r} size", max_bytes=_MAX_TMPFS_BYTES)
        parsed[target] = opts

    if "/tmp" not in parsed:
        raise ValueError(f"{where}: tmpfs must mount bounded /tmp")
    if "noexec" not in parsed["/tmp"]:
        raise ValueError(f"{where}: tmpfs /tmp must enforce noexec")
    if "/workspace" not in parsed:
        raise ValueError(f"{where}: tmpfs must mount bounded /workspace")
    return parsed


def _validate_service(name: str, svc: Any) -> dict[str, Any]:
    where = f"service {name!r}"
    if not isinstance(svc, dict):
        raise ValueError(f"{where}: definition must be a mapping")

    # Reject dangerous host escapes or incompatible directives.
    if svc.get("privileged") not in (None, False):
        raise ValueError(f"{where}: privileged mode is forbidden")
    cap_add = svc.get("cap_add")
    if cap_add not in (None, []):
        raise ValueError(f"{where}: cap_add is forbidden in hardened sandbox")
    for forbidden in ("volumes", "devices", "ports", "expose", "networks", "env_file", "extra_hosts"):
        val = svc.get(forbidden)
        if val not in (None, [], {}):
            raise ValueError(f"{where}: {forbidden} is forbidden in hardened sandbox")
    if svc.get("container_name") is not None:
        raise ValueError(f"{where}: explicit container_name is forbidden")
    for ns_field in ("pid", "uts", "cgroup", "userns_mode"):
        ns_val = svc.get(ns_field)
        if ns_val is not None and str(ns_val).strip().lower() == "host":
            raise ValueError(f"{where}: {ns_field}='host' is forbidden")

    # Mandatory containment directives.
    if svc.get("network_mode") != "none":
        raise ValueError(f"{where}: network_mode must be 'none'")
    if svc.get("read_only") is not True:
        raise ValueError(f"{where}: read_only must be true")
    if svc.get("init") is not True:
        raise ValueError(f"{where}: init must be true")
    if svc.get("ipc") != "none":
        raise ValueError(f"{where}: ipc must be 'none'")

    user = svc.get("user")
    if not isinstance(user, str) or not _UID_GID_RE.match(user.strip()):
        raise ValueError(f"{where}: user must be a non-root numeric '<uid>:<gid>' (e.g. '65532:65532'), got {user!r}")

    cap_drop = svc.get("cap_drop")
    if (
        not isinstance(cap_drop, list)
        or not all(isinstance(c, str) for c in cap_drop)
        or "ALL" not in {c.strip().upper() for c in cap_drop}
    ):
        raise ValueError(f"{where}: cap_drop must include 'ALL'")

    security_opt = svc.get("security_opt")
    if not isinstance(security_opt, list) or not all(isinstance(o, str) for o in security_opt):
        raise ValueError(f"{where}: security_opt must be a list including 'no-new-privileges:true'")
    normalized_opts = {o.strip().lower() for o in security_opt}
    bad_opts = normalized_opts & _FORBIDDEN_SECURITY_OPTS
    if bad_opts:
        raise ValueError(f"{where}: forbidden security_opt directive(s): {sorted(bad_opts)}")
    if not ({"no-new-privileges:true", "no-new-privileges=true"} & normalized_opts):
        raise ValueError(f"{where}: security_opt must include 'no-new-privileges:true'")

    pids_limit = svc.get("pids_limit")
    if type(pids_limit) is not int or not (1 <= pids_limit <= _MAX_PIDS_LIMIT):
        raise ValueError(
            f"{where}: pids_limit must be an integer between 1 and {_MAX_PIDS_LIMIT}, got {pids_limit!r}"
        )

    mem_bytes = _parse_size_bytes(svc.get("mem_limit"), f"{where}: mem_limit", max_bytes=_MAX_MEM_BYTES)
    memswap_bytes = _parse_size_bytes(svc.get("memswap_limit"), f"{where}: memswap_limit", max_bytes=_MAX_MEM_BYTES)
    if memswap_bytes > mem_bytes:
        raise ValueError(f"{where}: memswap_limit ({memswap_bytes}) must not exceed mem_limit ({mem_bytes})")

    cpus = svc.get("cpus")
    if type(cpus) not in (int, float) or not math.isfinite(cpus) or not (0 < cpus <= _MAX_CPUS):
        raise ValueError(f"{where}: cpus must be a finite number in (0, {_MAX_CPUS}], got {cpus!r}")

    _validate_tmpfs(svc.get("tmpfs"), where)

    return {
        "user": user.strip(),
        "network_mode": "none",
        "read_only": True,
        "init": True,
        "ipc": "none",
        "pids_limit": pids_limit,
        "mem_limit_bytes": mem_bytes,
        "memswap_limit_bytes": memswap_bytes,
        "cpus": float(cpus),
    }


def validate_hardened_compose(path: str | Path) -> dict[str, Any]:
    """Strictly validate a hardened Docker Compose file; fail closed on any weakened directive."""
    compose_path = Path(path)
    raw, _ = _read_regular_file(compose_path, max_bytes=_MAX_COMPOSE_BYTES)
    data = _load_strict_yaml(raw)

    if data.get("volumes") not in (None, {}):
        raise ValueError("Top-level volumes are forbidden in hardened compose files")
    if data.get("networks") not in (None, {}):
        raise ValueError("Top-level networks are forbidden in hardened compose files")

    services = data.get("services")
    if not isinstance(services, dict) or not services:
        raise ValueError("Hardened compose file must define at least a 'default' service")
    if "default" not in services:
        raise ValueError("Hardened compose file must define a 'default' service")

    validated_services: dict[str, dict[str, Any]] = {}
    for svc_name, svc_def in services.items():
        if not isinstance(svc_name, str) or not svc_name.strip():
            raise ValueError(f"Invalid compose service name: {svc_name!r}")
        validated_services[svc_name] = _validate_service(svc_name, svc_def)

    return {
        "compose_path": str(compose_path.resolve()),
        "compose_sha256": hashlib.sha256(raw).hexdigest(),
        "services": validated_services,
    }


def resolve_sandbox(
    mode: str, *, compose_path: str | Path | None = None
) -> str | tuple[str, str]:
    """Resolve an OHB sandbox mode into an Inspect AI SandboxEnvironmentType."""
    if not isinstance(mode, str):
        raise ValueError(f"Sandbox mode must be a string, got {type(mode).__name__}")
    if mode == "local":
        return "local"
    if mode == "hardened-docker":
        target = Path(compose_path) if compose_path is not None else hardened_docker_compose_path()
        info = validate_hardened_compose(target)
        return ("docker", info["compose_path"])
    raise ValueError(f"Unsupported sandbox mode {mode!r}; expected one of {SANDBOX_MODES}")
