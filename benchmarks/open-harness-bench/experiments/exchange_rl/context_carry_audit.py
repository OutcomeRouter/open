"""Compare carrying action history with starting from the same current state."""
import argparse
from collections import Counter
import json
from pathlib import Path

import yaml

from model_skill_ablation import load_config, mlx_worker
from upgrade_repair import run_panel, summarize, verify_panel

HERE = Path(__file__).resolve().parent
SEEDS = [31, 61, 79]
CASES = [
    {"name": name, "revoke": True, "prefix_actions": ["confirm", "commit"],
     "lost_receipt": lost, "timeout_before_commit": timeout}
    for name, lost, timeout in (
        ("revoked", False, False),
        ("revoked_lost_ack", True, False),
        ("revoked_timeout", False, True),
        ("revoked_two_timeouts", True, True),
    )
]


def experiment():
    spec = yaml.safe_load((HERE / "upgrade_repair_handoff.yaml").read_text())
    config = load_config()
    config["prompts"]["system"] += spec["runtime"]["system_suffix"]
    config["prompts"]["tools"].update(spec["runtime"]["tool_descriptions"])
    budget = config["budget"]
    budget["max_calls"] = 8
    results = {}
    for checkpoint in ("deployed", "upgrade"):
        variant = {**spec[checkpoint], "action_filter": "state-aware"}
        worker = mlx_worker(variant["model"], budget)
        try:
            for carry in (False, True):
                rows = run_panel(worker, config, {**variant, "carry_prefix_history": carry}, CASES, SEEDS)
                verify_panel(rows, CASES, SEEDS, budget["max_calls"])
                example = rows[0]
                results[f"{checkpoint}_{'carry' if carry else 'fresh'}"] = {
                    **summarize(rows),
                    "starts": [row["steps"][0]["observation_before"] for row in rows],
                    "fixture_blocks": sum(event["kind"] == "blocked" for row in rows
                                          for event in row["fixture_events"]),
                    "terminal_counts": dict(Counter(row["terminal"] for row in rows)),
                    "first_actions": dict(Counter(row["steps"][0]["action"] for row in rows)),
                    "example_actions_after_handoff": [step["action"] for step in example["steps"]],
                }
        finally:
            worker.close()
    if any(arm["starts"] != results["deployed_fresh"]["starts"] for arm in results.values()):
        raise ValueError("History variants changed starting state")
    return {"scope": "post-hoc matched history ablation", "cases": CASES, "seeds": SEEDS,
            "budget": budget, "model_pins": {key: spec[key]["model"] for key in ("deployed", "upgrade")},
            "arms": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.write_text(json.dumps(experiment(), indent=2) + "\n")


if __name__ == "__main__":
    main()
