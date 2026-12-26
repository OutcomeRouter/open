#!/usr/bin/env python3
"""Revalidate public imported canonical answers and synthetic references.

Uses *explicit* local public Arrow dataset snapshots (no downloads), or a
local evaluator-supplied reference bundle. The report contains digests,
statuses and task IDs only; source code and checker output never enter it.
Only run trusted task/check/reference code: subprocesses are bounded but
not a security sandbox. A reference passing a public oracle establishes
fixture consistency, not privacy, oracle completeness or model capability.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orbench.core import load_spec, expand
from orbench.provenance import _read_regular_file, task_identity
from tools.audit_corpus import synthetic_params, find_specs
from tools.gen_tasks import make

_MAX_ARROW_BYTES = 256 * 1024 * 1024
_CHECK_FSIZE_BLOCKS = 4096  # 4 MiB in bash 1024-byte blocks
_HEX64_CHARS = frozenset("0123456789abcdef")


def _is_hex64(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX64_CHARS for ch in value)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reject_json_constant(token: str):
    raise ValueError(f"non-standard JSON constant: {token}")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _strict_json_loads(data: bytes | str):
    return json.loads(
        data,
        parse_constant=_reject_json_constant,
        object_pairs_hook=_reject_duplicate_keys,
    )


def _read_regular_bytes(path: Path, max_bytes: int = _MAX_ARROW_BYTES) -> bytes:
    if path.is_symlink():
        raise ValueError(f"reference path cannot be a symlink: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"reference path cannot be a symlink: {path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"reference path must be a regular file: {path}")
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"reference file exceeds {max_bytes} bytes: {path}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def reference_sources(paths):
    """Read explicitly provided public Arrow files once, keyed by upstream IDs."""
    import pyarrow as pa
    refs = {}
    sources = {}
    for collection, path in sorted(paths.items()):
        if path.is_symlink():
            raise ValueError(f"reference Arrow path cannot be a symlink: {path}")
        raw = _read_regular_bytes(path)
        rows = pa.ipc.open_stream(pa.py_buffer(raw)).read_all().to_pylist()
        sources[collection] = {
            "source": {"humaneval": "openai/openai_humaneval",
                       "mbpp": "google-research-datasets/mbpp/full/test",
                       "class_eval": "FudanSELab/ClassEval"}[collection],
            "license": {"humaneval": "MIT", "mbpp": "CC-BY-4.0", "class_eval": "MIT"}[collection],
            "cache_revision_hint": next((part for part in path.parts if re.fullmatch(r"[0-9a-f]{40}", part)), None),
            "arrow_sha256": digest(raw), "rows": len(rows),
        }
        for row in rows:
            source_id = str(row["task_id"])
            if collection == "humaneval":
                code = row["prompt"] + row["canonical_solution"]
            elif collection == "mbpp":
                source_id = "MBPP/" + source_id
                code = row["code"]
            else:
                code = row["solution_code"]
            key = collection, source_id
            if key in refs:
                raise ValueError("duplicate canonical source ID: " + source_id)
            refs[key] = code
    return refs, sources


def _kill_process_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        if sig == signal.SIGTERM:
            try:
                proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
    if proc.poll() is None:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def run_checks(spec, code=None, timeout=30):
    """Isolate each check's working copy; record only status, never output."""
    results = []
    for check in spec.checks:
        with tempfile.TemporaryDirectory(prefix="ohb-qualify-") as td:
            dst = Path(td) / "spec"
            shutil.copytree(spec.path.parent, dst)
            work = dst / spec.workdir.relative_to(spec.path.parent)
            if code is not None:
                (work / "solution.py").write_text(code)
            env = {"PATH": str(Path(sys.executable).parent) + os.pathsep + "/usr/bin:/bin",
                   "HOME": td, "TMPDIR": td, "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
            failure = None
            cmd = f"ulimit -f {_CHECK_FSIZE_BLOCKS}\n{expand(check.cmd, spec, str(dst))}"
            try:
                # Capture only a bounded tail *for classification*. Never
                # retain or serialize raw stderr/tracebacks or answer text.
                with tempfile.TemporaryFile() as errors:
                    proc = subprocess.Popen(
                        ["bash", "-c", cmd],
                        cwd=work,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=errors,
                        start_new_session=True,
                    )
                    try:
                        proc.wait(timeout=min(timeout, check.timeout_s))
                        status = "pass" if proc.returncode == 0 else "reject"
                        if status == "reject":
                            errors.seek(max(0, errors.tell() - 2048))
                            tail = errors.read().decode("utf-8", "replace")
                            known = ("AssertionError", "TypeError", "IndexError", "KeyError", "ValueError",
                                     "NameError", "AttributeError", "SyntaxError", "IndentationError",
                                     "ImportError", "ModuleNotFoundError", "NotImplementedError",
                                     "ZeroDivisionError", "RecursionError", "OverflowError")
                            matches = re.findall(r"^(" + "|".join(known) + r")(?::|$)", tail, re.M)
                            failure = matches[-1] if matches else "nonzero-check-exit"
                    except subprocess.TimeoutExpired:
                        _kill_process_group(proc)
                        status, failure = "error", "timeout"
                    finally:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                        if proc.poll() is None:
                            try:
                                proc.wait(timeout=2)
                            except subprocess.TimeoutExpired:
                                pass
            except OSError:
                status, failure = "error", "execution-error"
            results.append({"name": check.name, "withheld": check.withheld, "status": status,
                            "failure_class": failure})
    return results


def qualify(path, refs, timeout=30, external=None, corpus=None):
    if path.is_symlink() or path.parent.is_symlink() or any(p.is_symlink() for p in path.parent.rglob("*")):
        raise ValueError("qualification task directory cannot contain symlinks")
    spec = load_spec(str(path))
    if not spec.workdir.is_relative_to(spec.path.parent):
        raise ValueError("qualification workdir must stay inside task folder")
    fixture = task_identity(spec)
    if corpus is not None:
        rel = path.parent.relative_to(corpus)
        taskid = rel.as_posix()
        collection = rel.parts[0] if rel.parts else path.parent.parent.name
    else:
        taskid = path.parent.parent.name + "/" + path.parent.name
        collection = path.parent.parent.name
    source = path.read_text().splitlines()[0]
    source_id = source.removeprefix("# Imported from Inspect evals: ")
    params = synthetic_params(path)
    reference = None
    origin = None
    external_row = (external or {}).get(taskid)
    if external_row is not None:
        if not _is_hex64(external_row["fixture_sha256"]) or external_row["fixture_sha256"] != fixture:
            raise ValueError("external reference fixture digest mismatch: " + taskid)
        reference = external_row["solution_py"]
        origin = "evaluator-supplied-local-reference"
    elif params:
        family, difficulty, index, seed = params
        _, reference = make(family, index, difficulty, seed)
        origin = "regenerated-public-synthetic-reference"
    elif (collection, source_id) in refs:
        reference = refs[(collection, source_id)]
        origin = "canonical-public-dataset-reference"
    stub = run_checks(spec, timeout=timeout)
    ref = run_checks(spec, reference, timeout) if reference is not None else None
    has_hidden = any(r["withheld"] for r in stub)
    stub_rejected = any(r["withheld"] and r["status"] == "reject" for r in stub)
    execution_error = any(r["status"] == "error" for r in stub + (ref or []))
    if execution_error or not has_hidden or not stub_rejected:
        status = "unqualified"
    elif reference is None:
        status = "stub-only"
    elif not all(r["status"] == "pass" for r in ref):
        status = "unqualified"
    else:
        status = "reference-validated"
    if task_identity(spec) != fixture:
        raise ValueError("source fixture drift during qualification")
    return {
        "task_id": taskid, "fixture_sha256": fixture, "source_id": source_id if not params else None,
        "status": status, "reference_origin": origin,
        "reference_sha256": digest(reference.encode()) if reference is not None else None,
        "stub_checks": stub, "reference_checks": ref,
    }


def report(corpus, refs, sources, workers=4, timeout=30, external=None):
    specs = find_specs(corpus)
    if not specs:
        raise ValueError("no specs in corpus")
    task_ids = {p.parent.relative_to(corpus).as_posix() for p in specs}
    if external and not set(external) <= task_ids:
        raise ValueError("external reference bundle contains unknown task IDs")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(pool.map(lambda p: qualify(p, refs, timeout, external, corpus=corpus), specs))
    from tools.corpus_manifest import manifest
    frozen = manifest(corpus)
    statuses = {row["task_id"]: row["status"] for row in rows}
    by_split = {}
    by_collection = {}
    for field, target in (("split", by_split), ("collection", by_collection)):
        for value in sorted({row[field] for row in frozen["tasks"]}):
            subset = [row for row in frozen["tasks"] if row[field] == value]
            qualified = [row for row in subset if statuses[row["task_id"]] == "reference-validated"]
            target[value] = {
                "tasks": len(subset), "groups": len({row["group_sha256"] for row in subset}),
                "reference_validated": len(qualified),
                "reference_validated_groups": len({row["group_sha256"] for row in qualified}),
                "status_counts": dict(sorted(Counter(statuses[row["task_id"]] for row in subset).items())),
            }
    return {
        "schema_version": 1,
        "by_split": by_split, "by_collection": by_collection,
        "scope": ("external-local-fixture-consistency; no isolation or privacy guarantee"
                  if external is not None else "public-regression-fixture-consistency; not private holdout or secure isolation"),
        "sources": sources,
        "qualification_code_sha256": digest(Path(__file__).read_bytes()),
        "task_count": len(rows),
        "counts": dict(sorted(Counter(row["status"] for row in rows).items())),
        "rows": rows,
    }


def qualified_task_ids(frozen_manifest, qualification):
    """Verify complete, fixture-bound reference evidence before selecting rows.

    This guards against incomplete/corrupted reports, not malicious report authors.
    """
    if not isinstance(frozen_manifest, dict) or not isinstance(qualification, dict):
        raise ValueError("manifest and qualification report must be mappings")
    if type(qualification.get("schema_version")) is not int or qualification.get("schema_version") != 1:
        raise ValueError("qualification report must declare schema_version 1")
    if qualification.get("scope") != "public-regression-fixture-consistency; not private holdout or secure isolation":
        raise ValueError("qualification must describe public regression fixtures")
    code_sha = qualification.get("qualification_code_sha256")
    if not _is_hex64(code_sha) or code_sha != digest(Path(__file__).read_bytes()):
        raise ValueError("qualification tool version has drifted; regenerate report")
    manifest_tasks = frozen_manifest.get("tasks")
    rows = qualification.get("rows")
    if not isinstance(manifest_tasks, list) or not isinstance(rows, list):
        raise ValueError("manifest tasks and qualification rows must be lists")
    expected = {}
    for row in manifest_tasks:
        if not isinstance(row, dict) or not isinstance(row.get("task_id"), str) or not _is_hex64(row.get("fixture_sha256")):
            raise ValueError("invalid task entry in frozen manifest")
        expected[row["task_id"]] = row["fixture_sha256"]
    actual = {}
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("task_id"), str)
                or not _is_hex64(row.get("fixture_sha256")) or not isinstance(row.get("status"), str)):
            raise ValueError("invalid task row in qualification report")
        actual[row["task_id"]] = row["fixture_sha256"]
    task_count = qualification.get("task_count")
    if (type(task_count) is not int or len(rows) != len(actual)
            or expected != actual or task_count != len(expected)):
        raise ValueError("qualification report does not cover the frozen fixture manifest exactly")
    counts = qualification.get("counts")
    if (not isinstance(counts, dict)
            or any(not isinstance(k, str) or type(v) is not int or v < 0 for k, v in counts.items())
            or dict(Counter(row["status"] for row in rows)) != counts):
        raise ValueError("qualification counts differ from task statuses")
    qualified = set()
    for row in rows:
        stub, ref = row.get("stub_checks"), row.get("reference_checks")
        if not isinstance(stub, list) or not stub:
            raise ValueError("invalid stub_checks in qualification report: " + row["task_id"])
        if ref is not None and not isinstance(ref, list):
            raise ValueError("invalid reference_checks in qualification report: " + row["task_id"])
        for check_row in stub + (ref or []):
            if (not isinstance(check_row, dict)
                    or not isinstance(check_row.get("name"), str)
                    or type(check_row.get("withheld")) is not bool
                    or not isinstance(check_row.get("status"), str)):
                raise ValueError("invalid check evidence in qualification report: " + row["task_id"])
        hidden_rejection = any(v["withheld"] and v["status"] == "reject" for v in stub)
        ref_pass = bool(ref) and all(v["status"] == "pass" for v in ref)
        same_checks = bool(ref) and [(v["name"], v["withheld"]) for v in stub] == [(v["name"], v["withheld"]) for v in ref]
        no_errors = all(v["status"] in {"pass", "reject"} for v in stub + (ref or []))
        if row["status"] == "reference-validated":
            if not all((
                hidden_rejection,
                ref_pass,
                same_checks,
                no_errors,
                _is_hex64(row.get("reference_sha256")),
                isinstance(row.get("reference_origin"), str) and bool(row["reference_origin"].strip()),
            )):
                raise ValueError("reference-validated status lacks sufficient evidence: " + row["task_id"])
            qualified.add(row["task_id"])
    return qualified


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, default=Path(__file__).resolve().parent.parent / "tasks")
    for collection in ("humaneval", "mbpp", "class_eval"):
        parser.add_argument("--" + collection.replace("_", "-"), type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=30)
    parser.add_argument("--require-reference", action="store_true")
    parser.add_argument("--reference-bundle", type=Path,
                        help="Local JSON object: task ID -> fixture_sha256 and solution_py; outside repository")

    args = parser.parse_args(argv)
    if not 1 <= args.workers <= 8 or not 1 <= args.timeout <= 120:
        parser.error("workers must be 1–8, timeout 1–120 seconds")
    paths = {name: getattr(args, name) for name in ("humaneval", "mbpp", "class_eval") if getattr(args, name)}
    refs, sources = reference_sources(paths) if paths else ({}, {})
    external = None
    if args.reference_bundle:
        if args.reference_bundle.is_symlink():
            parser.error("reference bundle cannot be a symlink")
        # Do not accidentally persist evaluator-owned inputs or row-level
        # output to the public checkout. Explicit local input, no upload.
        checkout = Path(__file__).resolve().parents[3]
        locations = (args.corpus.resolve(), args.reference_bundle.resolve(), args.out.resolve())
        if any(path.is_relative_to(checkout) for path in locations):
            parser.error("external corpus, bundle and report must be outside the checkout")
        if paths:
            parser.error("do not mix local evaluator references and public dataset snapshots")
        raw_bundle, _ = _read_regular_file(args.reference_bundle)
        external = _strict_json_loads(raw_bundle)
        if not isinstance(external, dict) or not all(
            isinstance(row, dict) and set(row) == {"fixture_sha256", "solution_py"}
            and isinstance(row["solution_py"], str) and isinstance(row["fixture_sha256"], str)
            for row in external.values()
        ):
            parser.error("invalid reference bundle")
    result = report(args.corpus.resolve(), refs, sources, args.workers, args.timeout, external)
    if external is not None:
        # Only the aggregate report is persisted for evaluator-owned inputs.
        result.pop("rows")
        result.pop("by_collection")
    text = json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n"
    if args.out.is_symlink():
        raise ValueError(f"refusing to write output via symlink: {args.out}")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    mode = 0o600 if external is not None else 0o644
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".qualify-", suffix=".tmp", dir=args.out.parent)
    try:
        os.fchmod(tmp_fd, mode)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as output:
            tmp_fd = -1
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        if args.out.is_symlink():
            raise ValueError(f"refusing to write output via symlink: {args.out}")
        if external is not None:
            os.link(tmp_name, args.out)
            os.unlink(tmp_name)
            tmp_name = None
        else:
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

    print(result["counts"])
    return int(bool(result["counts"].get("unqualified")) or
               (args.require_reference and bool(result["counts"].get("stub-only"))))


if __name__ == "__main__":
    raise SystemExit(main())
