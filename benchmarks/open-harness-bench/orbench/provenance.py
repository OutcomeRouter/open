"""Content identifiers used to match attempts in a paired comparison."""
import errno
import hashlib
import os
import stat
from pathlib import Path

MAX_FIXTURE_FILE_BYTES = 10 * 1024 * 1024


def _read_regular_file(path: Path, max_bytes: int = MAX_FIXTURE_FILE_BYTES) -> tuple[bytes, int]:
    if path.is_symlink():
        raise ValueError(f"Fixture symlinks are not supported: {path.name}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Fixture symlinks are not supported: {path.name}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Fixture entry must be a regular file: {path.name}")
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Fixture file exceeds {max_bytes} bytes: {path.name}")
        return b"".join(chunks), st.st_mode
    finally:
        os.close(fd)


def fingerprint(parts):
    digest = hashlib.sha256()
    for label, data in parts:
        for value in (label.encode(), data):
            digest.update(len(value).to_bytes(8, "big"))
            digest.update(value)
    return digest.hexdigest()


def tree(root: Path):
    if root.is_symlink():
        raise ValueError(f"Fixture symlinks are not supported: {root.name}")
    if not root.exists():
        return
    if not root.is_dir():
        raise ValueError(f"Fixture root is not a directory: {root.name}")
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if {".git", "__pycache__"}.intersection(rel.parts):
            continue
        if path.is_symlink():
            raise ValueError(f"Fixture symlinks are not supported: {rel.as_posix()}")
        if path.is_file():
            # The executable bit can change shell behavior; full platform-specific
            # ownership and permissions are not part of the portable fixture.
            data, st_mode = _read_regular_file(path)
            mode = b"x" if st_mode & 0o111 else b"-"
            yield rel.as_posix(), mode + data
        elif not path.is_dir():
            raise ValueError(f"Fixture entry must be a regular file or directory: {rel.as_posix()}")


def task_identity(spec):
    spec_bytes, _ = _read_regular_file(spec.path)
    if spec.workdir.is_symlink():
        raise ValueError(f"Fixture symlinks are not supported: {spec.workdir.name}")
    if not spec.workdir.is_dir():
        raise ValueError(f"Fixture workdir is not a directory: {spec.workdir}")
    checks_root = spec.path.parent / "checks"
    if checks_root.is_symlink():
        raise ValueError("Fixture symlinks are not supported: checks")
    parts = [("spec.toml", spec_bytes)]
    for label, root in (("work", spec.workdir), ("checks", checks_root)):
        parts.extend((f"{label}/{name}", data) for name, data in tree(root))
    return fingerprint(parts)


def experiment_metadata(spec, agent, tier):
    from importlib.metadata import version

    root = Path(__file__).resolve().parents[1]
    runner = (
        "orbench_eval.py",
        "orbench/core.py",
        "orbench/provenance.py",
        "tools/corpus_manifest.py",
        "tools/qualify_corpus.py",
    )
    return {
        "task_type": spec.type,
        "agent": agent.name,
        "tier": tier,
        "fixture_sha256": task_identity(spec),
        "check_plan": [[c.name, c.level, c.withheld] for c in spec.checks],
        "runner_sha256": fingerprint((name, _read_regular_file(root / name)[0]) for name in runner),
        "inspect_version": version("inspect-ai"),
        "sandbox": spec.sandbox,
        "timeout_minutes": spec.timeout_min,
        "command_sha256": fingerprint([("template", agent.cmd.encode())]),
        "worker_layers": dict(agent.layers),
    }
