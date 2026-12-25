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
import sys
import tomllib
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orbench.provenance import fingerprint, task_identity
from orbench.core import load_spec


def group_identity(spec):
    prompt = " ".join(spec.task.split()).encode()
    parts = [("task", prompt)]
    # The solution skeleton includes signatures and requirements in docstrings.
    # Visible test files are deliberately excluded: new examples do not make a
    # duplicated specification an independent task.
    for path in sorted(spec.workdir.rglob("*.py")):
        rel = path.relative_to(spec.workdir)
        if path.name.startswith("test_") or "__pycache__" in rel.parts:
            continue
        normalized = ast.dump(ast.parse(path.read_text()), include_attributes=False)
        parts.append((rel.as_posix(), normalized.encode()))
    return fingerprint(parts)


def manifest(corpus: Path, seed: int = 0) -> dict:
    tasks = []
    groups = defaultdict(list)
    fixtures = defaultdict(list)
    for path in sorted(corpus.glob("*/*/spec.toml")):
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
    text = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if args.check and args.check.read_text() != text:
        parser.exit(1, "corpus manifest has drifted; regenerate and review split/fixtures\n")
    if args.out:
        args.out.write_text(text)
    elif not args.check:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
