"""Hardened OCI/Docker sandbox profile validation and resolution for Open Harness Bench."""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
from pathlib import Path, PurePosixPath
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
_NONROOT_ID_RE = re.compile(r"^[1-9][0-9]*$")
_TMPFS_MODE_RE = re.compile(r"^[01]?[0-7]{3}$")
_SERVICE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
_STOP_GRACE_PERIOD_RE = re.compile(r"^([0-9]+)(ms|s|m)$")
_MAX_STOP_GRACE_SECONDS = 60.0
_MAX_IMAGE_LEN = 512
_OCI_IMAGE_RE = re.compile(
    r"\A(?:"
    r"(?:localhost|[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?)+)(?::[0-9]{1,5})?/"
    r"|[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?:[0-9]{1,5}/"
    r")?"
    r"[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?"
    r"(?:@sha256:[0-9a-f]{64})?\Z"
)
_ALLOWED_KEEPALIVE_COMMANDS = (
    ["tail", "-f", "/dev/null"],
    ["sleep", "infinity"],
)
_ALLOWED_TMPFS_TARGETS = frozenset({"/tmp", "/workspace"})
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
_ALLOWED_TOP_LEVEL_KEYS = frozenset({"services"})
_ALLOWED_SERVICE_KEYS = frozenset({
    "build",
    "image",
    "x-local",
    "command",
    "init",
    "stop_grace_period",
    "working_dir",
    "user",
    "network_mode",
    "read_only",
    "ipc",
    "cap_drop",
    "security_opt",
    "pids_limit",
    "mem_limit",
    "memswap_limit",
    "cpus",
    "tmpfs",
})
_ALLOWED_BUILD_KEYS = frozenset({"context", "dockerfile"})
_ALLOWED_SECURITY_OPTS = frozenset({
    "no-new-privileges:true",
    "no-new-privileges=true",
})
_ALLOWED_TMPFS_FLAGS = frozenset({"rw", "ro", "noexec", "nosuid", "nodev"})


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


def _validate_build_rel_path(
    value: Any,
    base_dir: Path,
    root_resolved: Path,
    label: str,
    *,
    allow_dot: bool,
    expect_dir: bool,
) -> Path:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{label} must be a non-empty relative path string, got {value!r}")
    if any(ch in value for ch in ("\x00", "\\", ":", "#", "@")):
        raise ValueError(f"{label} contains forbidden path or URL character(s): {value!r}")
    if os.path.isabs(value) or value.startswith("/") or value.startswith("~") or Path(value).is_absolute():
        raise ValueError(f"{label} must be a relative path inside the sandbox directory: {value!r}")
    parts = PurePosixPath(value).parts
    if ".." in parts:
        raise ValueError(f"{label} must not contain '..' traversal: {value!r}")
    if not allow_dot and (not parts or parts == (".",)):
        raise ValueError(f"{label} must name a file inside the sandbox directory: {value!r}")
    if base_dir.is_symlink():
        raise ValueError(f"{label}: base directory must not be a symlink: {base_dir}")
    cur = base_dir
    for part in parts:
        if part == ".":
            continue
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"{label} must not traverse a symlink: {value!r}")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root_resolved):
        raise ValueError(f"{label} escapes the sandbox directory: {value!r}")
    try:
        st = os.lstat(cur)
    except OSError as exc:
        raise ValueError(f"{label} does not exist inside the sandbox directory: {value!r}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"{label} must not be a symlink: {value!r}")
    if expect_dir and not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"{label} must be a directory inside the sandbox directory: {value!r}")
    if not expect_dir and not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{label} must be a regular file inside the sandbox directory: {value!r}")
    return cur


def _validate_build(build: Any, compose_dir: Path, compose_root: Path, where: str) -> None:
    if not isinstance(build, dict) or not build:
        raise ValueError(f"{where}: build must be a non-empty mapping with only 'context' and optional 'dockerfile'")
    if not all(isinstance(k, str) for k in build):
        raise ValueError(f"{where}: build keys must be strings")
    extra_build = sorted(set(build) - _ALLOWED_BUILD_KEYS)
    if extra_build:
        raise ValueError(f"{where}: forbidden build directive(s) in hardened sandbox: {extra_build}")
    if "context" not in build:
        raise ValueError(f"{where}: build mapping must specify a relative 'context'")
    context_path = _validate_build_rel_path(
        build["context"],
        compose_dir,
        compose_root,
        f"{where}: build.context",
        allow_dot=True,
        expect_dir=True,
    )
    if "dockerfile" in build:
        _validate_build_rel_path(
            build["dockerfile"],
            context_path,
            compose_root,
            f"{where}: build.dockerfile",
            allow_dot=False,
            expect_dir=False,
        )


def _reject_compose_interpolation(obj: Any, path: str = "compose") -> None:
    """Reject any '$' in YAML keys or string values to block Compose host-env interpolation."""
    if isinstance(obj, str):
        if "$" in obj:
            raise ValueError(f"{path}: '$' interpolation syntax is forbidden in hardened sandbox compose files")
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            _reject_compose_interpolation(k, f"{path}.<key>")
            _reject_compose_interpolation(v, f"{path}.{k}")
        return
    if isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _reject_compose_interpolation(item, f"{path}[{idx}]")


def _validate_oci_image(image: Any, where: str) -> str:
    if (
        not isinstance(image, str)
        or not (0 < len(image) <= _MAX_IMAGE_LEN)
        or image.startswith("-")
        or ".." in image
        or "$" in image
        or any(not (0x21 <= ord(ch) <= 0x7E) for ch in image)
        or not _OCI_IMAGE_RE.match(image)
    ):
        raise ValueError(f"{where}: invalid OCI image reference: {image!r}")
    return image


def _validate_tmpfs(tmpfs: Any, where: str) -> dict[str, set[str]]:
    if not isinstance(tmpfs, list) or not tmpfs or not all(isinstance(item, str) for item in tmpfs):
        raise ValueError(f"{where}: tmpfs must be a non-empty list of mount strings")
    parsed: dict[str, set[str]] = {}
    for entry in tmpfs:
        target, sep, opts_raw = entry.partition(":")
        if (
            target not in _ALLOWED_TMPFS_TARGETS
            or not sep
            or not opts_raw.strip()
        ):
            raise ValueError(
                f"{where}: tmpfs target must be in {sorted(_ALLOWED_TMPFS_TARGETS)} with explicit bounded options: {entry!r}"
            )
        if target in parsed:
            raise ValueError(f"{where}: duplicate tmpfs target {target!r}")
        raw_opts = [opt.strip() for opt in opts_raw.split(",")]
        if any(not opt for opt in raw_opts):
            raise ValueError(f"{where}: tmpfs {target!r} contains an empty mount option")
        flags: set[str] = set()
        seen_kv: set[str] = set()
        for opt in raw_opts:
            if "=" not in opt:
                opt_lc = opt.lower()
                if opt_lc == "exec":
                    raise ValueError(f"{where}: tmpfs {target!r} must not allow 'exec'")
                if opt_lc not in _ALLOWED_TMPFS_FLAGS:
                    raise ValueError(f"{where}: tmpfs {target!r} has disallowed option {opt!r}")
                flags.add(opt_lc)
            else:
                key, _, val = opt.partition("=")
                key_lc = key.strip().lower()
                val = val.strip()
                if key_lc in seen_kv:
                    raise ValueError(f"{where}: tmpfs {target!r} specifies duplicate option {key_lc!r}")
                if key_lc == "size":
                    _parse_size_bytes(val, f"{where}: tmpfs {target!r} size", max_bytes=_MAX_TMPFS_BYTES)
                elif key_lc in ("uid", "gid"):
                    if not _NONROOT_ID_RE.match(val):
                        raise ValueError(f"{where}: tmpfs {target!r} {key_lc} must be a positive non-root integer, got {val!r}")
                elif key_lc == "mode":
                    if not _TMPFS_MODE_RE.match(val):
                        raise ValueError(f"{where}: tmpfs {target!r} mode must be an octal non-setuid mode, got {val!r}")
                else:
                    raise ValueError(f"{where}: tmpfs {target!r} has disallowed option {opt!r}")
                seen_kv.add(key_lc)
        if "rw" in flags and "ro" in flags:
            raise ValueError(f"{where}: tmpfs {target!r} cannot specify both rw and ro")
        if "nosuid" not in flags or "nodev" not in flags:
            raise ValueError(f"{where}: tmpfs {target!r} must enforce nosuid and nodev")
        if "size" not in seen_kv:
            raise ValueError(f"{where}: tmpfs {target!r} must specify a single size=<limit> option")
        parsed[target] = flags

    if "/tmp" not in parsed:
        raise ValueError(f"{where}: tmpfs must mount bounded /tmp")
    if "noexec" not in parsed["/tmp"] or "exec" in parsed["/tmp"]:
        raise ValueError(f"{where}: tmpfs /tmp must enforce noexec and never allow exec")
    if "/workspace" not in parsed:
        raise ValueError(f"{where}: tmpfs must mount bounded /workspace")
    return parsed


def _validate_service(name: str, svc: Any, *, compose_dir: Path, compose_root: Path) -> dict[str, Any]:
    where = f"service {name!r}"
    if not isinstance(svc, dict):
        raise ValueError(f"{where}: definition must be a mapping")
    if not all(isinstance(k, str) for k in svc):
        raise ValueError(f"{where}: service keys must be strings")

    # Strict service-level key allowlist: reject any directive not explicitly permitted.
    extra_keys = sorted(set(svc) - _ALLOWED_SERVICE_KEYS)
    if extra_keys:
        raise ValueError(f"{where}: forbidden compose directive(s) in hardened sandbox: {extra_keys}")

    if svc.get("x-local") is not True:
        raise ValueError(f"{where}: x-local must be true")
    if "build" not in svc and "image" not in svc:
        raise ValueError(f"{where}: must define at least one of 'build' or 'image'")

    if "build" in svc:
        _validate_build(svc["build"], compose_dir, compose_root, where)
    if "image" in svc:
        _validate_oci_image(svc["image"], where)
    if "working_dir" in svc and svc["working_dir"] != "/workspace":
        raise ValueError(f"{where}: working_dir must be '/workspace', got {svc['working_dir']!r}")
    if "command" in svc:
        cmd = svc["command"]
        if (
            not isinstance(cmd, list)
            or not all(type(part) is str for part in cmd)
            or cmd not in _ALLOWED_KEEPALIVE_COMMANDS
        ):
            raise ValueError(
                f"{where}: command must match explicit inert keepalive allowlist, got {cmd!r}"
            )
    if "stop_grace_period" in svc:
        sgp = svc["stop_grace_period"]
        if not isinstance(sgp, str):
            raise ValueError(f"{where}: stop_grace_period must be a duration string, got {sgp!r}")
        m = _STOP_GRACE_PERIOD_RE.fullmatch(sgp)
        if not m:
            raise ValueError(f"{where}: stop_grace_period must match ^[0-9]+(ms|s|m)$, got {sgp!r}")
        amount = int(m.group(1))
        unit = m.group(2)
        secs = amount / 1000.0 if unit == "ms" else float(amount) if unit == "s" else amount * 60.0
        if secs <= 0 or secs > _MAX_STOP_GRACE_SECONDS:
            raise ValueError(
                f"{where}: stop_grace_period must be > 0s and <= {_MAX_STOP_GRACE_SECONDS:g}s, got {sgp!r}"
            )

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
        or not cap_drop
        or not all(isinstance(c, str) for c in cap_drop)
        or {c.strip().upper() for c in cap_drop} != {"ALL"}
    ):
        raise ValueError(f"{where}: cap_drop must contain only 'ALL'")

    security_opt = svc.get("security_opt")
    if not isinstance(security_opt, list) or not security_opt or not all(isinstance(o, str) for o in security_opt):
        raise ValueError(f"{where}: security_opt must be a non-empty list including 'no-new-privileges:true'")
    normalized_opts = [o.strip().lower() for o in security_opt]
    disallowed_opts = sorted({o for o in normalized_opts if o not in _ALLOWED_SECURITY_OPTS})
    if disallowed_opts:
        raise ValueError(f"{where}: disallowed security_opt directive(s): {disallowed_opts}")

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
    compose_dir = compose_path.parent
    if compose_dir.is_symlink():
        raise ValueError(f"Sandbox compose directory must not be a symlink: {compose_dir}")
    raw, _ = _read_regular_file(compose_path, max_bytes=_MAX_COMPOSE_BYTES)
    data = _load_strict_yaml(raw)
    _reject_compose_interpolation(data)

    if not all(isinstance(k, str) for k in data):
        raise ValueError("Hardened compose top-level keys must be strings")
    extra_top = sorted(set(data) - _ALLOWED_TOP_LEVEL_KEYS)
    if extra_top:
        raise ValueError(f"Forbidden top-level compose key(s) in hardened sandbox: {extra_top}")

    services = data.get("services")
    if not isinstance(services, dict) or not services:
        raise ValueError("Hardened compose file must define at least a 'default' service")
    if "default" not in services:
        raise ValueError("Hardened compose file must define a 'default' service")

    compose_root = compose_dir.resolve()
    validated_services: dict[str, dict[str, Any]] = {}
    for svc_name, svc_def in services.items():
        if not isinstance(svc_name, str) or not _SERVICE_NAME_RE.fullmatch(svc_name):
            raise ValueError(f"Invalid compose service name: {svc_name!r}")
        validated_services[svc_name] = _validate_service(
            svc_name, svc_def, compose_dir=compose_dir, compose_root=compose_root
        )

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
