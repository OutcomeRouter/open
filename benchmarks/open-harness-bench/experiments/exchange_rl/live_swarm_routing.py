"""Online check of the layer-interaction routing replay.

Each slot picks its worker from the authoritative starting observation before
any inference, using the same policy and availability rules as the offline
``dispatch`` in layer_interaction_audit.py. The chosen policy then runs live on
MLX. Unavailability is simulated before dispatch: a circuit state removes
specialists up front. This is not a live cluster and not a mid-flight fault.
"""
import argparse
from collections import Counter
import json
from pathlib import Path

import yaml

from context_carry_audit import CASES as REVOCATION_CASES, SEEDS
from exchange_fixture import start_episode
from layer_interaction_audit import DEFAULT, SPECIALISTS, outcome, select_expert
from model_skill_ablation import load_config, mlx_worker
from upgrade_repair import run_panel, verify_panel

HERE = Path(__file__).resolve().parent
MAX_CALLS = 8
STATES = {
    "both_available": ((), None),
    "primary_unavailable": ((SPECIALISTS[0],), None),
    "primary_unavailable_reserve_capacity_six": ((SPECIALISTS[0],), 6),
}
CHECK_FIELDS = ("disabled", "specialist_capacity", "all_cases", "revoked_cases", "expert_episodes")


def treatment(spec, arm):
    # Arm names are "<model>_<filtered|raw>_<carry|fresh>", as built in layer_interaction_audit.run.
    model, filtering, history = arm.split("_")
    return {**spec[model], "action_filter": "state-aware" if filtering == "filtered" else None,
            "carry_prefix_history": history == "carry"}


def run():
    spec = yaml.safe_load((HERE / "upgrade_repair_handoff.yaml").read_text())
    cases = spec["held_out"] + REVOCATION_CASES
    config = load_config()
    config["prompts"]["system"] += spec["runtime"]["system_suffix"]
    config["prompts"]["tools"].update(spec["runtime"]["tool_descriptions"])
    config["budget"]["max_calls"] = MAX_CALLS
    workers = {}

    def worker_for(arm):
        model = arm.split("_")[0]
        if model not in workers:
            workers[model] = mlx_worker(spec[model]["model"], config["budget"])
        return workers[model]

    try:
        states = {}
        for state, (disabled, capacity) in STATES.items():
            count, rows, replayed = Counter(), [], 0
            for case in cases:
                for seed in SEEDS:
                    _, observation = start_episode(case, seed, MAX_CALLS)
                    expert = select_expert(observation, disabled, capacity, count)
                    count[expert] += 1
                    slot = run_panel(worker_for(expert), config, treatment(spec, expert),
                                     [case], [seed])
                    verify_panel(slot, [case], [seed], MAX_CALLS)
                    if slot[0]["steps"][0]["observation_before"] != list(observation):
                        raise ValueError(f"Starting observation changed for {case['name']} seed {seed}")
                    replayed += 1
                    rows.append(slot[0])
            revoked = [row for row in rows if row["steps"][0]["observation_before"][0] == "revoked"]
            states[state] = {"disabled": list(disabled), "specialist_capacity": capacity,
                             "all_cases": outcome(rows), "revoked_cases": outcome(revoked),
                             "expert_episodes": dict(count), "replays_verified": replayed,
                             "charges_usd": 0}
    finally:
        for worker in workers.values():
            worker.close()
    return {
        "scope": ("online routing with simulated pre-dispatch unavailability; live MLX episodes; "
                  "not a live cluster or mid-flight fault"),
        "cases": len(cases), "seeds": SEEDS, "budget": config["budget"],
        "models": {key: spec[key]["model"] for key in ("deployed", "upgrade")},
        "route": {"default": DEFAULT, "specialists_in_order": SPECIALISTS, "eligibility": "approval revoked"},
        "states": states,
    }


def check(report, offline):
    result = {}
    for state in STATES:
        ours, theirs = report["states"][state], offline["routing_replays"][state]
        differs = [field for field in CHECK_FIELDS if ours[field] != theirs[field]]
        result[state] = {"match": not differs, "differs": differs}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--check", type=Path, help="offline layer_interaction_audit output to compare")
    args = parser.parse_args()
    report = run()
    if args.check:
        report["check"] = check(report, json.loads(args.check.read_text()))
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    return int(any(not result["match"] for result in report.get("check", {}).values()))


if __name__ == "__main__":
    raise SystemExit(main())
