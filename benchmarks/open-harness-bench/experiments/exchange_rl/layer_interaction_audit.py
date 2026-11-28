"""Cross two harness switches, then replay routing with experts unavailable."""
import argparse
from collections import Counter
import json
from pathlib import Path

import yaml

from context_carry_audit import CASES as REVOCATION_CASES, SEEDS
from model_skill_ablation import load_config, mlx_worker
from trial_plan import compile_trials
from upgrade_repair import run_panel, summarize, verify_panel

HERE = Path(__file__).resolve().parent
DEFAULT = "upgrade_filtered_carry"
SPECIALISTS = ("upgrade_filtered_fresh", "deployed_filtered_fresh")


def outcome(rows):
    stats = summarize(rows)
    return {**stats, "fixture_blocks": sum(event["kind"] == "blocked"
                                           for row in rows for event in row.get("fixture_events", []))}


def select_expert(observation, disabled, capacity, count):
    available = [name for name in SPECIALISTS if name not in disabled
                 and (capacity is None or count[name] < capacity)]
    return available[0] if observation[0] == "revoked" and available else DEFAULT


def dispatch(cases, arms, disabled=(), capacity=None):
    """Select one saved episode per case using public approval state."""
    slots = [(case["name"], seed) for case in cases for seed in SEEDS]
    lookup = {name: {(row["case"], row["seed"]): row for row in rows}
              for name, rows in arms.items()}
    chosen, count = [], Counter()
    for slot in slots:
        state = lookup[DEFAULT][slot]["steps"][0]["observation_before"]
        expert = select_expert(state, disabled, capacity, count)
        count[expert] += 1
        chosen.append(lookup[expert][slot])
    revoked = [row for row in chosen if row["steps"][0]["observation_before"][0] == "revoked"]
    return {"disabled": list(disabled), "specialist_capacity": capacity,
            "all_cases": outcome(chosen), "revoked_cases": outcome(revoked),
            "expert_episodes": dict(count)}


def run():
    spec = yaml.safe_load((HERE / "upgrade_repair_handoff.yaml").read_text())
    cases = spec["held_out"] + REVOCATION_CASES
    plan = yaml.safe_load((HERE / "layer_trial_plan.yaml").read_text())
    trials = compile_trials(plan)
    config = load_config()
    config["prompts"]["system"] += spec["runtime"]["system_suffix"]
    config["prompts"]["tools"].update(spec["runtime"]["tool_descriptions"])
    config["budget"]["max_calls"] = 8
    max_calls = config["budget"]["max_calls"]
    arms = {}
    for model in ("deployed", "upgrade"):
        worker = mlx_worker(spec[model]["model"], config["budget"])
        try:
            for trial in trials:
                settings = trial["settings"]
                treatment = {**spec[model], **settings}
                filtering = "filtered" if settings["action_filter"] else "raw"
                history = "carry" if settings["carry_prefix_history"] else "fresh"
                name = f"{model}_{filtering}_{history}"
                rows = run_panel(worker, config, treatment, cases, SEEDS)
                verify_panel(rows, cases, SEEDS, max_calls)
                arms[name] = rows
        finally:
            worker.close()
    starts = lambda rows: [row["steps"][0]["observation_before"] for row in rows]
    if any(starts(rows) != starts(arms[DEFAULT]) for rows in arms.values()):
        raise ValueError("Treatments changed the starting state")
    reports = {}
    for name, rows in arms.items():
        by_state = {"revoked": [], "other": []}
        for row in rows:
            status = row["steps"][0]["observation_before"][0]
            by_state["revoked" if status == "revoked" else "other"].append(row)
        reports[name] = {group: outcome(group_rows) for group, group_rows in by_state.items()}
    scenarios = {
        "both_available": ((), None),
        "primary_unavailable": ((SPECIALISTS[0],), None),
        "reserve_unavailable": ((SPECIALISTS[1],), None),
        "both_unavailable": (SPECIALISTS, None),
        "both_available_capacity_six": ((), 6),
        "primary_unavailable_reserve_capacity_six": ((SPECIALISTS[0],), 6),
    }
    interaction = {}
    for model in ("deployed", "upgrade"):
        def revoked_rate(setting):
            result = reports[f"{model}_{setting}"]["revoked"]
            return 100 * result["verified"] / result["episodes"]

        interaction[model] = (
            revoked_rate("filtered_fresh") - revoked_rate("filtered_carry")
            - revoked_rate("raw_fresh") + revoked_rate("raw_carry"))
    return {
        "scope": "model rollouts on synthetic cases, then offline router replay",
        "cases": cases, "seeds": SEEDS, "budget": config["budget"],
        "models": {key: spec[key]["model"] for key in ("deployed", "upgrade")},
        "trials": trials,
        "factorial": reports,
        "revocation_interaction_percentage_points": interaction,
        "route": {"default": DEFAULT, "specialists_in_order": SPECIALISTS, "eligibility": "approval revoked"},
        "routing_replays": {name: dispatch(cases, arms, disabled, capacity)
                            for name, (disabled, capacity) in scenarios.items()},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.write_text(json.dumps(run(), indent=2) + "\n")


if __name__ == "__main__":
    main()
