"""Compare two complete Open Harness Bench Inspect logs, pairing by task and epoch."""
import argparse
import json
import random
from collections import Counter
from inspect_ai.log import read_eval_log

BOOTSTRAP = {"seed": 0, "draws": 10000, "resampling_unit": "task"}


def attempts(log):
    if log.status != "success" or not log.samples:
        raise ValueError("Each arm needs a completed log with scored samples.")
    records = {}
    for sample in log.samples:
        scores = list((sample.scores or {}).values())
        if sample.error or len(scores) != 1 or not scores[0].metadata:
            raise ValueError(f"Missing verdict for {sample.id}, epoch {sample.epoch}")
        verdict = scores[0].metadata.get("verdict")
        meta = sample.metadata
        required = ("fixture_sha256", "runner_sha256", "inspect_version", "sandbox", "tier",
                    "timeout_minutes", "command_sha256", "agent", "worker_layers")
        if verdict not in {"pass", "fail"} or any(field not in meta for field in required):
            raise ValueError(f"Incomplete benchmark metadata for {sample.id}; rerun with the current runner")
        key = (str(sample.id), sample.epoch)
        if key in records:
            raise ValueError(f"Duplicate attempt {key}")
        records[key] = (verdict, meta)
    return records


def task_weighted(pairs_by_task):
    """Equal-weight pass rates per task, with a paired percentile bootstrap over task-level deltas."""
    left = [sum(before for before, _ in pairs) / len(pairs) for pairs in pairs_by_task.values()]
    right = [sum(after for _, after in pairs) / len(pairs) for pairs in pairs_by_task.values()]
    diffs = [r - l for l, r in zip(left, right)]
    n = len(diffs)
    interval = None
    if n >= 2:
        rng = random.Random(BOOTSTRAP["seed"])
        means = sorted(sum(rng.choices(diffs, k=n)) / n for _ in range(BOOTSTRAP["draws"]))
        interval = [means[int(0.025 * len(means))], means[int(0.975 * len(means)) - 1]]
    return {
        "left_pass_rate": sum(left) / n,
        "right_pass_rate": sum(right) / n,
        "delta_right_minus_left": sum(diffs) / n,
        "delta_ci_95": interval,
        "bootstrap": dict(BOOTSTRAP),
    }


def compare(left_log, right_log):
    left, right = attempts(left_log), attempts(right_log)
    if left.keys() != right.keys():
        raise ValueError("Task IDs or epochs differ between arms.")
    outcomes = Counter()
    arms = [set(), set()]
    changes = []
    pairs_by_task = {}
    for key in sorted(left):
        (before, a), (after, b) = left[key], right[key]
        for field in ("fixture_sha256", "runner_sha256", "inspect_version", "sandbox", "tier", "timeout_minutes"):
            if a[field] != b[field]:
                raise ValueError(f"Unmatched {field} for {key}")
        for values, row in zip(arms, (a, b)):
            values.add(json.dumps({k: row[k] for k in ("agent", "command_sha256", "worker_layers")}, sort_keys=True))
        outcomes[(before, after)] += 1
        pairs_by_task.setdefault(key[0], []).append((before == "pass", after == "pass"))
        if before != after:
            changes.append({"task": key[0], "epoch": key[1], "left": before, "right": after})
    if any(len(values) != 1 for values in arms):
        raise ValueError("Worker configuration changed within an arm.")
    fixtures = {}
    for (task, _), (_, meta) in [*left.items(), *right.items()]:
        fixtures.setdefault(task, set()).add(meta["fixture_sha256"])
    for task, digests in fixtures.items():
        if len(digests) != 1:
            raise ValueError(f"Fixture changed across epochs for {task}")
    return {
        "arms": [json.loads(next(iter(values))) for values in arms],
        "paired_attempts": len(left),
        "both_pass": outcomes["pass", "pass"], "both_fail": outcomes["fail", "fail"],
        "left_only": outcomes["pass", "fail"], "right_only": outcomes["fail", "pass"],
        "changed_verdicts": changes,
        "distinct_tasks": len(pairs_by_task),
        "task_weighted": task_weighted(pairs_by_task),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left")
    parser.add_argument("right")
    args = parser.parse_args()
    try:
        print(json.dumps(compare(read_eval_log(args.left), read_eval_log(args.right)), indent=2))
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")
