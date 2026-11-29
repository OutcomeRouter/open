"""Online check of the layer-interaction routing replay.

Each slot picks its worker from the authoritative starting observation before
any inference, using the same policy and availability rules as the offline
``dispatch`` in layer_interaction_audit.py. The chosen policy then runs live on
MLX. Unavailability is simulated before dispatch: a circuit state removes
specialists up front. This is not a live cluster and not a mid-flight fault.
"""
import argparse
import json
from pathlib import Path

import yaml

from context_carry_audit import CASES as REVOCATION_CASES, SEEDS
from exchange_fixture import start_episode
from layer_interaction_audit import (DEFAULT, SPECIALISTS, SWARM, assign, check_handoff, down, make_scenario,
                                     state_report, undispatched)
from model_skill_ablation import load_config, mlx_worker
from upgrade_repair import run_panel, verify_panel

HERE = Path(__file__).resolve().parent
MAX_CALLS = 8
STATES = {
    "both_available": make_scenario(),
    "primary_unavailable": make_scenario(down(SPECIALISTS[0])),
    "primary_unavailable_reserve_capacity_six": make_scenario(down(SPECIALISTS[0]), capacity=6),
    "default_down": make_scenario(down(DEFAULT)),
    "all_pools_down": make_scenario(down(DEFAULT, *SPECIALISTS)),
}
CHECK_FIELDS = ("disabled", "specialist_capacity", "all_cases", "revoked_cases", "expert_episodes", "no_dispatch")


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
            slots = [(case, seed, list(start_episode(case, seed, MAX_CALLS)[1])) for case in cases for seed in SEEDS]
            experts = assign([observation for _, _, observation in slots], SWARM, scenario)
            records, replayed = [], 0
            for (case, seed, observation), expert in zip(slots, experts):
                if expert is None:  # no pool can serve this slot: no model call, recorded as failed
                    records.append(undispatched(case["name"], seed, observation))
                    continue
                slot = run_panel(worker_for(expert), config,
                                 treatment(spec, SWARM.pools[expert]["worker"]), [case], [seed])
                verify_panel(slot, [case], [seed], MAX_CALLS)
                if slot[0]["steps"][0]["observation_before"] != observation:
                    raise ValueError(f"Starting observation changed for {case['name']} seed {seed}")
                replayed += 1
                records.append(slot[0])
            states[state] = {**state_report(records, experts, scenario, SWARM),
                             "replays_verified": replayed, "charges_usd": 0}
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
    replays = offline["routing_replays"]
    for state in STATES:
        if state not in replays:  # archived offline reports predate some scenarios: listed, not passed or failed
            result[state] = {"match": None, "differs": [], "unchecked": "absent from offline report"}
            continue
        ours, theirs = report["states"][state], replays[state]
        differs = [field for field in CHECK_FIELDS if ours.get(field) != theirs.get(field)]
        result[state] = {"match": not differs, "differs": differs}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--check", type=Path, help="require every scenario to match an offline layer_interaction_audit output")
    args = parser.parse_args()
    report = run()
    if args.check:
        report["check"] = check(report, json.loads(args.check.read_text()))
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    return int(any(result["match"] is not True for result in report.get("check", {}).values()))


if __name__ == "__main__":
    raise SystemExit(main())
