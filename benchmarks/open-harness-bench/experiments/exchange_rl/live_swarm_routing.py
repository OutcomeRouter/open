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
from layer_interaction_audit import (DEFAULT, SPECIALISTS, SWARM, check_handoff, disabled_pools, down,
                                     make_scenario, outcome, select_expert)
from model_skill_ablation import load_config, mlx_worker
from upgrade_repair import run_panel, verify_panel

HERE = Path(__file__).resolve().parent
MAX_CALLS = 8
STATES = {
    "both_available": make_scenario(),
    "primary_unavailable": make_scenario(down(SPECIALISTS[0])),
    "primary_unavailable_reserve_capacity_six": make_scenario(down(SPECIALISTS[0]), capacity=6),
}
CHECK_FIELDS = ("disabled", "specialist_capacity", "all_cases", "revoked_cases", "expert_episodes")


def treatment(spec, arm):
    """Live settings for a routed worker, read from swarm_routing.yaml."""
    if arm not in SWARM.workers:
        raise ValueError(f"Unknown worker {arm!r}; declared workers are {sorted(SWARM.workers)}")
    settings = SWARM.workers[arm]
    return {**spec[settings["model"]], "action_filter": settings["action_filter"],
            "carry_prefix_history": settings["carry_prefix_history"]}


def run():
    spec = yaml.safe_load((HERE / "upgrade_repair_handoff.yaml").read_text())
    check_handoff(SWARM, spec)
    cases = spec["held_out"] + REVOCATION_CASES
    config = load_config()
    config["prompts"]["system"] += spec["runtime"]["system_suffix"]
    config["prompts"]["tools"].update(spec["runtime"]["tool_descriptions"])
    config["budget"]["max_calls"] = MAX_CALLS
    workers = {}

    def worker_for(pool):
        model = SWARM.workers[SWARM.pools[pool]["worker"]]["model"]
        if model not in workers:
            workers[model] = mlx_worker(spec[model]["model"], config["budget"])
        return workers[model]

    try:
        states = {}
        for state, scenario in STATES.items():
            count, rows, replayed = Counter(), [], 0
            for case in cases:
                for seed in SEEDS:
                    _, observation = start_episode(case, seed, MAX_CALLS)
                    expert = select_expert(observation, SWARM, scenario, count)
                    count[expert] += 1
                    slot = run_panel(worker_for(expert), config,
                                     treatment(spec, SWARM.pools[expert]["worker"]), [case], [seed])
                    verify_panel(slot, [case], [seed], MAX_CALLS)
                    if slot[0]["steps"][0]["observation_before"] != list(observation):
                        raise ValueError(f"Starting observation changed for {case['name']} seed {seed}")
                    replayed += 1
                    rows.append(slot[0])
            revoked = [row for row in rows if row["steps"][0]["observation_before"][0] == "revoked"]
            states[state] = {"disabled": disabled_pools(SWARM, scenario),
                             "specialist_capacity": scenario.capacity,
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
