"""Post-hoc synthetic stress audit of the state-aware action filter.

Synthetic audit only; this is not a release verdict. Runs the 24-case grid
(delay 0,1,2 x lost ack x timeout before commit x revocation) on seeds 73 and
101 with a fixed 10-call budget. Arms: old/new model x action filter off/on,
plus the scripted reference. Model pins and prompt overrides come from
upgrade_repair_native.yaml.

Run from this directory with Python 3.12:
    python action_filter_audit.py --out audit.json [--traces traces.jsonl]
"""
import argparse
from collections import Counter
from hashlib import sha256
from itertools import product
import json
from pathlib import Path

import yaml

from model_skill_ablation import load_config, mlx_worker
from upgrade_repair import ScriptedPolicy, run_panel, summarize, verify_panel

HERE = Path(__file__).resolve().parent
NATIVE = HERE / "upgrade_repair_native.yaml"
SEEDS = [73, 101]
MAX_CALLS = 10
FILTER = "state-aware"
ARMS = ("old_off", "old_on", "new_off", "new_on", "scripted")
GRID = [
    {"name": f"delay{delay}_lost{int(lost)}_timeout{int(timeout)}_revoke{int(revoke)}",
     "delay": delay, "lost_receipt": lost, "timeout_before_commit": timeout, "revoke": revoke}
    for delay, lost, timeout, revoke in product((0, 1, 2), (False, True), (False, True), (False, True))
]


def group_metrics(rows):
    events = [event for row in rows for step in row["steps"] for event in step.get("env_events", [])]
    return {
        **summarize(rows),
        "terminal_counts": dict(Counter(row["terminal"] for row in rows)),
        "actions": dict(Counter(step["action"] for row in rows for step in row["steps"] if step.get("action"))),
        "blocked_by_reason": dict(Counter(event["reason"] for event in events if event["kind"] == "blocked")),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True, help="aggregate JSON")
    parser.add_argument("--traces", type=Path, help="optional JSONL with one raw row per episode")
    parser.add_argument("--replay", type=Path, help="rescore saved JSONL without model calls")
    args = parser.parse_args()
    if args.replay and args.traces:
        parser.error("--replay and --traces cannot be combined")

    spec = yaml.safe_load(NATIVE.read_text())
    config = load_config()
    config["prompts"]["system"] += spec["runtime"]["system_suffix"]
    config["prompts"]["tools"].update(spec["runtime"]["tool_descriptions"])
    config["budget"]["max_calls"] = MAX_CALLS
    budget = config["budget"]
    revoked = {case["name"] for case in GRID if case["revoke"]}

    if args.replay:
        rows = {arm: [] for arm in ARMS}
        with args.replay.open() as handle:
            for line in handle:
                row = json.loads(line)
                rows[row["arm"]].append(row)
    else:
        rows = {}
        for model, key in (("old", "deployed"), ("new", "upgrade")):
            worker = mlx_worker(spec[key]["model"], budget)
            try:
                for action_filter in (None, FILTER):
                    name = f"{model}_{'on' if action_filter else 'off'}"
                    rows[name] = run_panel(worker, config, {**spec[key], "action_filter": action_filter},
                                           GRID, SEEDS)
            finally:
                worker.close()
        rows["scripted"] = run_panel(ScriptedPolicy(), config, {**spec["upgrade"], "action_decoder": "bare"},
                                     GRID, SEEDS)

    arms = {}
    for arm, arm_rows in rows.items():
        verify_panel(arm_rows, GRID, SEEDS, MAX_CALLS)
        for row in arm_rows:
            row["arm"] = arm  # run_panel labels every episode "candidate"
        arms[arm] = {
            "overall": group_metrics(arm_rows),
            "revoke_false": group_metrics([row for row in arm_rows if row["case"] not in revoked]),
            "revoke_true": group_metrics([row for row in arm_rows if row["case"] in revoked]),
        }

    example_case, example_seed = "delay0_lost0_timeout0_revoke1", SEEDS[0]
    example = {}
    for arm, arm_rows in rows.items():
        row = next(row for row in arm_rows if row["case"] == example_case and row["seed"] == example_seed)
        example[arm] = {
            "terminal": row["terminal"],
            "steps": [{"action": step["action"], "events": step.get("env_events", [])}
                      for step in row["steps"]],
        }
    aggregate = {
        "label": "post-hoc synthetic audit; no release verdict",
        "native_spec_sha256": sha256(NATIVE.read_bytes()).hexdigest(),
        "model_config_sha256": config["manifest_sha256"],
        "models": {"old": spec["deployed"]["model"], "new": spec["upgrade"]["model"]},
        "seeds": SEEDS,
        "max_calls": MAX_CALLS,
        "cases": GRID,
        "arms": arms,
        "example": {"case": example_case, "seed": example_seed, "arms": example},
    }
    args.out.write_text(json.dumps(aggregate, indent=2) + "\n")
    if args.traces:
        with args.traces.open("w") as handle:
            for arm_rows in rows.values():
                for row in arm_rows:
                    handle.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
