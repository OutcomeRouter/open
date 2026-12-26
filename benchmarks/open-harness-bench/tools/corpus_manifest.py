#!/usr/bin/env python3
"""Generate a deterministic public-corpus manifest and grouped development/test split.

This groups exact normalized task descriptions + Python starter ASTs (including
docstrings), ignoring examples. It catches exact duplicated specifications, not
semantic near-duplicates or model-training contamination. Public test groups
remain public; this is a reproducibility aid, not a private holdout.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import sys
import tempfile
import tomllib
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orbench.provenance import _read_regular_file, fingerprint, task_identity
from orbench.core import load_spec


def group_identity(spec):
    if spec.workdir.is_symlink():
        raise ValueError(f"Fixture symlinks are not supported: {spec.workdir.name}")
    prompt = " ".join(spec.task.split()).encode()
    parts = [("task", prompt)]
    # Check symlinks before reading any starter file.
    for path in sorted(spec.workdir.rglob("*")):
        rel = path.relative_to(spec.workdir)
        if "__pycache__" in rel.parts:
            continue
        if path.is_symlink():
            raise ValueError(f"Fixture symlinks are not supported: {rel.as_posix()}")
    # The solution skeleton includes signatures and requirements in docstrings.
    # Visible test files are deliberately excluded: new examples do not make a
    # duplicated specification an independent task.
    for path in sorted(spec.workdir.rglob("*.py")):
        rel = path.relative_to(spec.workdir)
        if path.name.startswith("test_") or "__pycache__" in rel.parts:
            continue
        if path.is_symlink():
            raise ValueError(f"Fixture symlinks are not supported: {rel.as_posix()}")
        raw, _ = _read_regular_file(path)
        normalized = ast.dump(ast.parse(raw.decode("utf-8")), include_attributes=False)
        parts.append((rel.as_posix(), normalized.encode()))
    return fingerprint(parts)


def manifest(corpus: Path, seed: int = 0) -> dict:
    tasks = []
    groups = defaultdict(list)
    fixtures = defaultdict(list)
    for path in sorted(corpus.glob("*/*/spec.toml")):
        if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
            raise ValueError(f"Fixture symlinks are not supported: {path}")
        spec = load_spec(str(path))
        task_id = path.parent.relative_to(corpus).as_posix()
        group = group_identity(spec)
        fixture = task_identity(spec)
        # Hash-based assignment avoids changes to existing assignments when
        # unrelated new tasks arrive. All duplicate specifications stay together.
        n = int(hashlib.sha256(f"{seed}:{group}".encode()).hexdigest()[:16], 16) % 100
        split = "dev" if n < 60 else "validation" if n < 80 else "test"
        tasks.append(dict(task_id=task_id, collection=path.parent.parent.name,
                          group_sha256=group, fixture_sha256=fixture, split=split))
        groups[group].append(task_id)
        fixtures[fixture].append(task_id)
    return {
        "schema_version": 1,
        "python_ast_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        "seed": seed,
        "split_policy": "SHA256(seed:group) modulo 100; dev 60, validation 20, test 20",
        "group_policy": "normalized task text and Python starter AST, excluding test_*.py",
        "limitations": "Public corpus; exact-group separation only, not semantic decontamination or a private holdout.",
        "task_count": len(tasks),
        "group_count": len(groups),
        "split_counts": dict(sorted(Counter(t["split"] for t in tasks).items())),
        "duplicate_groups": [members for members in groups.values() if len(members) > 1],
        "identical_fixtures": [members for members in fixtures.values() if len(members) > 1],
        "tasks": tasks,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=Path(__file__).resolve().parent.parent / "tasks")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--check", type=Path, help="Reject drift from a frozen manifest")
    args = parser.parse_args(argv)
    report = manifest(args.corpus.resolve(), args.seed)
    if not report["task_count"]:
        parser.error("no task specs found")
    text = json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if args.check:
        existing = _read_regular_file(args.check)[0].decode("utf-8")
        if existing != text:
            parser.exit(1, "corpus manifest has drifted; regenerate and review split/fixtures\n")
    if args.out:
        if args.out.is_symlink():
            raise ValueError(f"refusing to write output via symlink: {args.out}")
        args.out.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_name = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=args.out.parent)
        try:
            os.fchmod(tmp_fd, 0o644)
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                tmp_fd = -1
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            if args.out.is_symlink():
                raise ValueError(f"refusing to write output via symlink: {args.out}")
            os.replace(tmp_name, args.out)
            tmp_name = None
        finally:
            if tmp_fd >= 0:
                os.close(tmp_fd)
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
    elif not args.check:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
