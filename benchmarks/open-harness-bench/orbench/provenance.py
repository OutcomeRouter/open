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


def _tree_excluding(root: Path, base: Path, *, exclude: set[Path]):
    for child in sorted(root.iterdir(), key=lambda p: p.name):
        if child.name in {".git", "__pycache__"}:
            continue
        if child.is_symlink():
            rel = child.relative_to(base).as_posix()
            raise ValueError(f"Fixture symlinks are not supported: {rel}")
        child_resolved = child.resolve()
        if child_resolved in exclude:
            continue
        if child.is_file():
            data, st_mode = _read_regular_file(child)
            mode = b"x" if st_mode & 0o111 else b"-"
            yield child.relative_to(base).as_posix(), mode + data
        elif child.is_dir():
            if any(ex.is_relative_to(child_resolved) for ex in exclude):
                yield from _tree_excluding(child, base, exclude=exclude)
            else:
                prefix = child.relative_to(base).as_posix()
                for rel_name, data in tree(child):
                    yield f"{prefix}/{rel_name}", data
        else:
            rel = child.relative_to(base).as_posix()
            raise ValueError(f"Fixture entry must be a regular file or directory: {rel}")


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
    spec_dir = spec.path.parent
    spec_resolved = spec.path.resolve()
    work_resolved = spec.workdir.resolve()
    if work_resolved != spec_dir.resolve():
        exclude = {spec_resolved, work_resolved}
        if checks_root.exists():
            exclude.add(checks_root.resolve())
        for rel_name, data in _tree_excluding(spec_dir, spec_dir, exclude=exclude):
            parts.append((f"spec_dir/{rel_name}", data))
    return fingerprint(parts)


def experiment_metadata(spec, agent, tier, sandbox_mode: str | None = None):
    from importlib.metadata import version
    from orbench.sandbox import hardened_docker_compose_path, validate_hardened_compose

    root = Path(__file__).resolve().parents[1]
    effective_sandbox = spec.sandbox if sandbox_mode is None else sandbox_mode
    runner = (
        "orbench_eval.py",
        "orbench/core.py",
        "orbench/harness_layers.py",
        "orbench/provenance.py",
        "orbench/sandbox.py",
        "sandbox/Dockerfile.hardened",
        "sandbox/compose.hardened.yaml",
        "tools/corpus_manifest.py",
        "tools/judge.py",
        "tools/qualify_corpus.py",
        "tools/verify.py",
    )
    meta = {
        "task_type": spec.type,
        "agent": agent.name,
        "tier": tier,
        "fixture_sha256": task_identity(spec),
        "check_plan": [[c.name, c.level, c.withheld] for c in spec.checks],
        "runner_sha256": fingerprint((name, _read_regular_file(root / name)[0]) for name in runner),
        "inspect_version": version("inspect-ai"),
        "sandbox": effective_sandbox,
        "timeout_minutes": spec.timeout_min,
        "command_sha256": fingerprint([("template", agent.cmd.encode())]),
        "worker_layers": dict(agent.layers),
    }
    if effective_sandbox == "hardened-docker":
        meta["sandbox_compose_sha256"] = validate_hardened_compose(
            hardened_docker_compose_path()
        )["compose_sha256"]
    return meta
