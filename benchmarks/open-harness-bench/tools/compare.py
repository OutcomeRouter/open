"""Compare two complete Open Harness Bench Inspect logs, pairing by task and epoch."""
import argparse
import hashlib
import json
import math
import random
from collections import Counter
from inspect_ai.log import read_eval_log
from inspect_ai.scorer import CORRECT, INCORRECT

BOOTSTRAP = {"seed": 0, "draws": 10000, "resampling_unit": "task"}
_HEX64_CHARS = frozenset("0123456789abcdef")


def _is_hex64(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX64_CHARS for ch in value)


def attempts(log):
    if log.status != "success" or not log.samples:
        raise ValueError("Each arm needs a completed log with scored samples.")
    records = {}
    for sample in log.samples:
        if type(sample.epoch) is not int or sample.epoch < 1:
            raise ValueError(f"Invalid epoch {sample.epoch!r} for {sample.id}")
        scores = list((sample.scores or {}).values())
        if sample.error or len(scores) != 1 or not isinstance(scores[0].metadata, dict):
            raise ValueError(f"Missing verdict for {sample.id}, epoch {sample.epoch}")
        verdict = scores[0].metadata.get("verdict")
        meta = sample.metadata
        required = ("fixture_sha256", "runner_sha256", "inspect_version", "sandbox", "tier",
                    "timeout_minutes", "command_sha256", "agent", "worker_layers")
        if not isinstance(meta, dict) or verdict not in {"pass", "fail"} or any(field not in meta for field in required):
            raise ValueError(f"Incomplete benchmark metadata for {sample.id}; rerun with the current runner")
        for field in ("fixture_sha256", "runner_sha256", "inspect_version", "sandbox", "tier", "command_sha256", "agent"):
            if not isinstance(meta[field], str) or not meta[field].strip():
                raise ValueError(f"Invalid {field} metadata for {sample.id}")
        if meta["sandbox"] == "hardened-docker" and not _is_hex64(meta.get("sandbox_compose_sha256")):
            raise ValueError(f"Invalid sandbox_compose_sha256 metadata for {sample.id}")
        timeout_min = meta["timeout_minutes"]
        if type(timeout_min) not in (int, float) or not math.isfinite(timeout_min) or timeout_min <= 0:
            raise ValueError(f"Invalid timeout_minutes metadata for {sample.id}")
        if (not isinstance(meta["worker_layers"], dict)
                or any(not isinstance(k, str) or not isinstance(v, str) for k, v in meta["worker_layers"].items())):
            raise ValueError(f"Invalid worker_layers metadata for {sample.id}")
        # A verdict is only a claim until it agrees with the independent score
        # and the complete ordered check plan committed by the task runner.
        score = scores[0]
        if score.value != (CORRECT if verdict == "pass" else INCORRECT):
            raise ValueError(f"Score/verdict disagreement for {sample.id}")
        plan, checks = meta.get("check_plan"), score.metadata.get("checks")
        if (not isinstance(plan, list) or not plan or any(not isinstance(r, list) or len(r) != 3
                or not isinstance(r[0], str) or not isinstance(r[1], str) or type(r[2]) is not bool for r in plan)
                or not isinstance(checks, list) or any(not isinstance(r, dict) or type(r.get("passed")) is not bool for r in checks)):
            raise ValueError(f"Missing or invalid check receipt for {sample.id}; rerun with current runner")
        observed = [[r.get("name"), r.get("level"), r.get("withheld")] for r in checks]
        if observed != plan[:len(checks)] or len(checks) > len(plan) or any(type(r.get("withheld")) is not bool for r in checks):
            raise ValueError(f"Check receipt does not match the ordered plan for {sample.id}")
        if verdict == "pass":
            valid = (
                meta.get("agent_status") not in {"timeout", "agent_error"}
                and len(checks) == len(plan)
                and all(r["passed"] for r in checks)
            )
        elif score.metadata.get("reason") == "agent_timeout":
            valid = not checks and meta.get("agent_status") == "timeout"
        elif score.metadata.get("reason") == "agent_error":
            valid = not checks and meta.get("agent_status") == "agent_error"
        elif score.metadata.get("reason") == "delivery_failed":
            valid = len(checks) == len(plan) and all(r["passed"] for r in checks)
        else:
            valid = bool(checks) and not checks[-1]["passed"] and all(r["passed"] for r in checks[:-1])
        if not valid:
            raise ValueError(f"Check receipt does not support verdict for {sample.id}")
        key = (str(sample.id), sample.epoch)
        if key in records:
            raise ValueError(f"Duplicate attempt {key}")
        records[key] = (verdict, meta)
    # Inspect's success status alone is not proof all declared attempts are
    # present: identically truncated arms could otherwise compare cleanly.
    declared = getattr(log, "eval", None)
    results = getattr(log, "results", None)
    if declared is None or results is None:
        raise ValueError("Missing declared Inspect eval or results metadata")
    config = getattr(declared, "config", None)
    dataset = getattr(declared, "dataset", None)
    if config is None or dataset is None:
        raise ValueError("Incomplete declared Inspect eval metadata")
    epochs = getattr(config, "epochs", None)
    if type(epochs) is not int or epochs < 1:
        raise ValueError(f"Invalid declared Inspect epochs: {epochs!r}")
    declared_samples = getattr(dataset, "samples", None)
    if type(declared_samples) is not int or declared_samples < 1:
        raise ValueError(f"Invalid declared Inspect dataset samples: {declared_samples!r}")
    ids = {str(value) for value in (dataset.sample_ids or [])}
    expected = declared_samples * epochs
    if (type(results.total_samples) is not int
            or type(results.completed_samples) is not int
            or (results.logged_samples is not None and type(results.logged_samples) is not int)
            or results.total_samples != expected
            or results.completed_samples != expected
            or len(records) != expected
            or (results.logged_samples is not None and results.logged_samples != expected)):
        raise ValueError("Missing or extra declared Inspect attempts")
    observed_ids = {task for task, _ in records}
    if len(observed_ids) != declared_samples or (ids and ids != observed_ids):
        raise ValueError("Declared Inspect task IDs differ from scored attempts")
    if any((task, epoch) not in records for task in observed_ids for epoch in range(1, epochs + 1)):
        raise ValueError("Missing or extra declared Inspect epochs")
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
    groups = {}
    manifests = set()
    expected_ids = set()
    qualifications = set()
    for key in sorted(left):
        (before, a), (after, b) = left[key], right[key]
        for field in ("fixture_sha256", "runner_sha256", "inspect_version", "sandbox", "tier", "timeout_minutes", "check_plan"):
            if a[field] != b[field]:
                raise ValueError(f"Unmatched {field} for {key}")
        for field in ("group_sha256", "corpus_split", "manifest_sha256", "expected_ids_sha256", "qualification_sha256", "sandbox_compose_sha256"):
            if a.get(field) != b.get(field):
                raise ValueError(f"Unmatched {field} for {key}")
        if ("group_sha256" in a
                or any(a.get(f) is not None for f in ("corpus_split", "manifest_sha256", "expected_ids_sha256", "qualification_sha256"))):
            group_sha = a.get("group_sha256")
            if not isinstance(group_sha, str) or not group_sha.strip():
                raise ValueError(f"Group metadata requires non-empty group_sha256 for {key}")
            if not all(isinstance(a.get(f), str) and a.get(f).strip() for f in ("corpus_split", "manifest_sha256", "expected_ids_sha256")):
                raise ValueError(f"Group metadata lacks frozen manifest or split for {key}")
            if a["corpus_split"] not in {"dev", "validation", "test"}:
                raise ValueError(f"Invalid corpus_split {a['corpus_split']!r} for {key}")
            if not _is_hex64(a["expected_ids_sha256"]):
                raise ValueError(f"Invalid expected_ids_sha256 for {key}")
            qual_sha = a.get("qualification_sha256")
            if qual_sha is not None and not _is_hex64(qual_sha):
                raise ValueError(f"Invalid qualification_sha256 for {key}")
            manifests.add(a["manifest_sha256"])
            expected_ids.add(a["expected_ids_sha256"])
            qualifications.add(qual_sha)
            if key[0] in groups and groups[key[0]] != (group_sha, a["corpus_split"]):
                raise ValueError(f"Group assignment changed across epochs for {key[0]}")
            groups[key[0]] = (group_sha, a["corpus_split"])
        for values, row in zip(arms, (a, b)):
            values.add(json.dumps({k: row[k] for k in ("agent", "command_sha256", "worker_layers")}, sort_keys=True, allow_nan=False))
        outcomes[(before, after)] += 1
        pairs_by_task.setdefault(key[0], []).append((before == "pass", after == "pass"))
        if before != after:
            changes.append({"task": key[0], "epoch": key[1], "left": before, "right": after})
    if any(len(values) != 1 for values in arms):
        raise ValueError("Worker configuration changed within an arm.")
    fixtures = {}
    for (task, _), (_, meta) in [*left.items(), *right.items()]:
        fixtures.setdefault(task, set()).add((meta["fixture_sha256"], json.dumps(meta["check_plan"], sort_keys=True, allow_nan=False)))
    for task, digests in fixtures.items():
        if len(digests) != 1:
            raise ValueError(f"Fixture changed across epochs for {task}")
    extra = {}
    if groups:
        if set(groups) != set(pairs_by_task) or len({v[1] for v in groups.values()}) != 1:
            raise ValueError("Mixed split or missing group assignments")
        observed_ids = hashlib.sha256(json.dumps(sorted(pairs_by_task), allow_nan=False).encode()).hexdigest()
        if len(manifests) != 1 or len(qualifications) != 1 or expected_ids != {observed_ids}:
            raise ValueError("Frozen manifest differs or split has missing/extra tasks")
        epoch_sets = {tuple(sorted(epoch for name, epoch in left if name == task))
                      for task in pairs_by_task}
        if len(epoch_sets) != 1 or next(iter(epoch_sets)) != tuple(range(1, len(next(iter(epoch_sets))) + 1)):
            raise ValueError("Split has missing or extra epochs")
        # Average per task first (so uneven epoch counts do not inflate a task),
        # then average each group equally and bootstrap groups, not task aliases.
        group_vectors = {}
        for task, pairs in pairs_by_task.items():
            group_vectors.setdefault(groups[task][0], []).append(
                (sum(x for x, _ in pairs) / len(pairs), sum(y for _, y in pairs) / len(pairs))
            )
        group_report = task_weighted(group_vectors)
        group_report["bootstrap"]["resampling_unit"] = "group"
        extra = {"distinct_groups": len(group_vectors), "corpus_split": next(iter(groups.values()))[1],
                 "group_weighted": group_report, "qualification_sha256": next(iter(qualifications))}
    return {
        **extra,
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
        print(json.dumps(compare(read_eval_log(args.left), read_eval_log(args.right)), indent=2, allow_nan=False))
    except ValueError as exc:
        parser.exit(2, f"{exc}\n")
