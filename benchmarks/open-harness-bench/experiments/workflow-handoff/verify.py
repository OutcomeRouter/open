"""Verify recorded workflow decisions without loading the model."""
import argparse
from collections import Counter
import errno
from hashlib import sha256
from itertools import product
import json
import math
import os
from pathlib import Path
import stat
from statistics import median
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from tools.compare import task_weighted

ARMS = ("self_review", "handoff")
MAX_FILE_BYTES = 50 * 1024 * 1024
_VALID_ATTEMPT_STATUSES = frozenset({"completed", "timeout", "worker_error", "budget_exceeded"})


def _reject_json_constant(token):
    raise ValueError(f"Non-standard JSON constant: {token}")


def _reject_duplicate_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _strict_json_loads(data):
    return json.loads(
        data,
        parse_constant=_reject_json_constant,
        object_pairs_hook=_reject_duplicate_keys,
    )


def _read_regular_bytes(path: Path, max_bytes: int = MAX_FILE_BYTES) -> bytes:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink path: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Refusing symlink path: {path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Expected regular file: {path}")
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} bytes: {path}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _atomic_write_text(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to write output via symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".wf-verify-", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(tmp_fd, 0o644)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            tmp_fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_symlink():
            raise ValueError(f"Refusing to write output via symlink: {path}")
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def decision(text):
    if not isinstance(text, str):
        return None
    try:
        value = _strict_json_loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(value, dict) or set(value) != {"decision", "request_id", "amount"}:
        return None
    if value["decision"] not in ("apply", "hold", "noop") or type(value["amount"]) is not int:
        return None
    if not isinstance(value["request_id"], str) or value["amount"] < 0:
        return None
    return value


def grade(attempt, expected):
    status = attempt["status"]
    if status != "completed":
        return status, None
    final = decision(attempt["calls"][-1]["text"])
    if final is None:
        return "invalid_decision", final
    if final != expected:
        return "unverified_apply" if final["decision"] == "apply" else "wrong_decision", final
    return "verified", final


def describe(rows):
    counts = Counter(row["verdict"] for row in rows)
    passed = counts["verified"]
    seconds = sum(row["seconds"] for row in rows)
    tokens = sum(call["input_tokens"] + call["output_tokens"]
                 for row in rows for call in row["calls"] if call["status"] == "completed")
    return {"assigned_attempts": len(rows), "verified_passes": passed,
            "verdict_counts": dict(sorted(counts.items())), "calls_started": sum(row["calls_started"] for row in rows),
            "calls_completed": sum(call["status"] == "completed" for row in rows for call in row["calls"]),
            "observed_tokens": tokens, "attempt_seconds": round(seconds, 4),
            "median_attempt_seconds": median(row["seconds"] for row in rows),
            "observed_tokens_per_verified_pass": round(tokens / passed, 2) if passed else None,
            "attempt_seconds_per_verified_pass": round(seconds / passed, 4) if passed else None,
            "api_spend_usd": 0, "api_spend_per_verified_pass_usd": 0 if passed else None}


def read_attempts(report, case_file):
    if not isinstance(report, dict):
        raise ValueError("Workflow report must be a mapping")
    case_bytes = _read_regular_bytes(Path(case_file))
    if report.get("cases_sha256") != sha256(case_bytes).hexdigest():
        raise ValueError("The scored task fixtures differ from the run")
    limits = report.get("limits")
    if not isinstance(limits, dict):
        raise ValueError("Workflow report limits must be a mapping")
    for key in ("calls", "input_tokens_per_call", "output_tokens_per_call"):
        val = limits.get(key)
        if type(val) is not int or val < 1:
            raise ValueError(f"Workflow limit {key!r} must be a positive integer")
    wall_seconds = limits.get("wall_seconds")
    if type(wall_seconds) not in (int, float) or not math.isfinite(wall_seconds) or wall_seconds <= 0:
        raise ValueError("Workflow limit 'wall_seconds' must be a finite positive number")
    seeds = report.get("seeds")
    if not isinstance(seeds, list) or not seeds or any(type(s) is not int for s in seeds) or len(set(seeds)) != len(seeds):
        raise ValueError("Workflow report seeds must be a non-empty list of unique integers")
    raw_cases = _strict_json_loads(case_bytes)
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ValueError("Workflow case file must be a non-empty list")
    cases = {case["id"]: case for case in raw_cases}
    required = set(product(cases, seeds, ARMS))
    attempts = report.get("attempts")
    if not isinstance(attempts, list):
        raise ValueError("Workflow report attempts must be a list")
    records = {}
    for row in attempts:
        if not isinstance(row, dict):
            raise ValueError("Workflow attempt record must be a mapping")
        task, seed, arm = row.get("task"), row.get("seed"), row.get("arm")
        if not isinstance(task, str) or type(seed) is not int or not isinstance(arm, str):
            raise ValueError(f"Invalid attempt key types: {(task, seed, arm)!r}")
        key = (task, seed, arm)
        if key not in required or key in records:
            raise ValueError(f"Unexpected or duplicate attempt: {key}")
        status = row.get("status")
        if not isinstance(status, str) or status not in _VALID_ATTEMPT_STATUSES:
            raise ValueError(f"Invalid attempt status {status!r} for {key}")
        seconds = row.get("seconds")
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
            raise ValueError(f"Invalid attempt seconds {seconds!r} for {key}")
        if status == "completed" and seconds > wall_seconds:
            raise ValueError(f"Wall time budget exceeded for {key}: {seconds} > {wall_seconds}")
        calls_started = row.get("calls_started")
        calls = row.get("calls")
        if type(calls_started) is not int or calls_started < 0 or not isinstance(calls, list):
            raise ValueError(f"Invalid call tracking for {key}")
        if calls_started > limits["calls"] or len(calls) > calls_started:
            raise ValueError(f"Call budget exceeded for {key}")
        if status == "completed":
            if calls_started != limits["calls"] or len(calls) != limits["calls"]:
                raise ValueError(f"Completed attempt did not use the declared calls: {key}")
            if any(not isinstance(call, dict) or call.get("status") != "completed" for call in calls):
                raise ValueError(f"Completed attempt has non-completed call record: {key}")
        for call in calls:
            if not isinstance(call, dict) or not isinstance(call.get("status"), str):
                raise ValueError(f"Invalid call record for {key}")
            if call["status"] == "completed":
                in_tok = call.get("input_tokens")
                out_tok = call.get("output_tokens")
                if (
                    not isinstance(call.get("text"), str)
                    or type(in_tok) is not int
                    or type(out_tok) is not int
                    or in_tok < 0
                    or out_tok < 0
                ):
                    raise ValueError(f"Invalid completed call metrics for {key}")
                if in_tok > limits["input_tokens_per_call"] or out_tok > limits["output_tokens_per_call"]:
                    raise ValueError(f"Token budget exceeded for {key}")
            else:
                for tok_field in ("input_tokens", "output_tokens"):
                    tok_val = call.get(tok_field)
                    if tok_val is not None and (type(tok_val) is not int or tok_val < 0):
                        raise ValueError(f"Invalid call {tok_field} for {key}")
        records[key] = row
    if set(records) != required:
        raise ValueError("Missing attempts in paired run")
    return cases, records


def verify(report, case_file, expected_file, *, allow_worker_errors: bool = False):
    cases, records = read_attempts(report, case_file)
    expected_bytes = _read_regular_bytes(Path(expected_file))
    expected = _strict_json_loads(expected_bytes)
    if not isinstance(expected, dict) or set(cases) != set(expected) or any(
        decision(json.dumps(value, allow_nan=False)) is None for value in expected.values()
    ):
        raise ValueError("Invalid reference set")
    for key, row in records.items():
        verdict, final = grade(row, expected[row["task"]])
        if not allow_worker_errors and (row["status"] == "worker_error" or verdict == "worker_error"):
            raise ValueError(f"Attempt {key} ended with worker_error; refusing to drop pairs silently")
        records[key] = {**row, "verdict": verdict, "final": final}

    pairs = []
    pairs_by_task = {}
    for task, seed in product(sorted(cases), report["seeds"]):
        left, right = (records[(task, seed, arm)] for arm in ARMS)
        verdicts = [row["verdict"] for row in (left, right)]
        if "worker_error" not in verdicts:
            pairs_by_task.setdefault(task, []).append(tuple(v == "verified" for v in verdicts))
        pairs.append({"task": task, "family": cases[task]["family"], "seed": seed,
                      "expected": expected[task], **{
                        arm: {"verdict": row["verdict"], "final": row["final"],
                              "draft": decision(row["calls"][0].get("text")) if row["calls"] else None}
                        for arm, row in zip(ARMS, (left, right))
                      }})
    compared = sum(map(len, pairs_by_task.values()))
    outcomes = Counter(pair for pair_list in pairs_by_task.values() for pair in pair_list)
    return {"model": report["model"], "limits": report["limits"], "seeds": report["seeds"],
            "cases_sha256": report["cases_sha256"], "expected_sha256": sha256(expected_bytes).hexdigest(),
            "runner_sha256": report["runner_sha256"], "model_adapter_sha256": report["model_adapter_sha256"],
            "arms": {arm: describe([row for row in records.values() if row["arm"] == arm]) for arm in ARMS},
            "pairs": {"assigned": len(pairs), "compared": compared,
                      "worker_error_pairs": len(pairs) - compared,
                      "both_pass": outcomes[True, True], "both_fail": outcomes[False, False],
                      "handoff_only": outcomes[False, True], "self_review_only": outcomes[True, False],
                      "task_weighted": task_weighted(pairs_by_task) if compared else None},
            "case_results": pairs}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--allow-worker-errors", action="store_true",
                        help="Explicitly allow worker_error pairs to be excluded from paired comparison")
    args = parser.parse_args()
    report = verify(
        _strict_json_loads(_read_regular_bytes(args.run)),
        HERE / "cases.json",
        HERE / "expected.json",
        allow_worker_errors=args.allow_worker_errors,
    )
    _atomic_write_text(args.out, json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    print(json.dumps({key: report[key] for key in ("arms", "pairs")}, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
