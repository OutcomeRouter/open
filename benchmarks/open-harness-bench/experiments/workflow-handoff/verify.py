"""Verify recorded workflow decisions without loading the model."""
import argparse
from collections import Counter
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from statistics import median
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from tools.compare import task_weighted

ARMS = ("self_review", "handoff")


def decision(text):
    try:
        value = json.loads(text)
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
    if report["cases_sha256"] != sha256(case_file.read_bytes()).hexdigest():
        raise ValueError("The scored task fixtures differ from the run")
    cases = {case["id"]: case for case in json.loads(case_file.read_text())}
    required = set(product(cases, report["seeds"], ARMS))
    records = {}
    for row in report["attempts"]:
        key = (row["task"], row["seed"], row["arm"])
        if key not in required or key in records:
            raise ValueError(f"Unexpected or duplicate attempt: {key}")
        if row["calls_started"] > report["limits"]["calls"] or len(row["calls"]) > row["calls_started"]:
            raise ValueError(f"Call budget exceeded for {key}")
        if row["status"] == "completed" and len(row["calls"]) != report["limits"]["calls"]:
            raise ValueError(f"Completed attempt did not use the declared calls: {key}")
        for call in row["calls"]:
            if call["status"] == "completed" and (
                call["input_tokens"] > report["limits"]["input_tokens_per_call"]
                or call["output_tokens"] > report["limits"]["output_tokens_per_call"]
            ):
                raise ValueError(f"Token budget exceeded for {key}")
        records[key] = row
    if set(records) != required:
        raise ValueError("Missing attempts in paired run")
    return cases, records


def verify(report, case_file, expected_file):
    cases, records = read_attempts(report, case_file)
    expected = json.loads(expected_file.read_text())
    if set(cases) != set(expected) or any(decision(json.dumps(value)) is None for value in expected.values()):
        raise ValueError("Invalid reference set")
    for key, row in records.items():
        verdict, final = grade(row, expected[row["task"]])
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
            "cases_sha256": report["cases_sha256"], "expected_sha256": sha256(expected_file.read_bytes()).hexdigest(),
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
    args = parser.parse_args()
    report = verify(json.loads(args.run.read_text()), HERE / "cases.json", HERE / "expected.json")
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({key: report[key] for key in ("arms", "pairs")}, indent=2))


if __name__ == "__main__":
    main()
