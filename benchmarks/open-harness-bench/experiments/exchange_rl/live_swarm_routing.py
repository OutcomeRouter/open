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
from routing_match import comparable_identity, diff_paths, evidence_errors, identity_slots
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
# Compared in addition to CHECK_FIELDS: scenario config, per-case dispatch and the shared run identity.
EVIDENCE_FIELDS = ("scenario", "dispatch")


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
        "identity": comparable_identity(cases=cases, seeds=SEEDS, config=config, spec=spec, swarm=SWARM),
        "states": states,
    }


def check(report, offline):
    """Field-level comparison of each live scenario with its offline replay.

    A scenario passes only when the identity, scenario config, per-case dispatch and totals all
    match and the offline report carries that evidence. Missing evidence is reported, never skipped.
    """
    result = {}
    replays = offline.get("routing_replays") or {}
    identity_problems, slots = [], {}
    for label, source in (("live", report), ("offline", offline)):
        try:
            slots[label] = identity_slots(source.get("identity"))
        except ValueError as error:
            identity_problems.append(f"{label} report: {error}")
    identity_diff = (diff_paths(report["identity"], offline["identity"], "identity")
                     if not identity_problems else [])
    for state in STATES:
        if state not in replays:  # archived offline reports predate some scenarios: listed, not passed or failed
            result[state] = {"match": None, "differs": [], "details": [], "problems": [],
                             "unchecked": "absent from offline report"}
            continue
        ours, theirs = report.get("states", {}).get(state), replays[state]
        if not isinstance(ours, dict) or not isinstance(theirs, dict):
            result[state] = {"match": False, "differs": [], "details": [],
                             "problems": ["live or offline report lacks valid scenario results"]}
            continue
        problems = list(identity_problems)
        for label, evidence in (("live", ours), ("offline", theirs)):
            problems.extend(f"{label}: {error}" for error in evidence_errors(evidence, slots.get(label)))
        groups = {field: diff_paths(ours.get(field), theirs.get(field), field) for field in CHECK_FIELDS}
        groups.update({field: diff_paths(ours.get(field), theirs.get(field), field) for field in EVIDENCE_FIELDS
                       if field in theirs})
        groups["identity"] = identity_diff
        details = [line for found in groups.values() for line in found]
        result[state] = {"match": not problems and not details,
                         "differs": [name for name, found in groups.items() if found],
                         "details": details, "problems": problems}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--check", type=Path, help="require every scenario to match an offline layer_interaction_audit output")
    parser.add_argument("--live-report", type=Path, help="compare a saved live report without starting model workers")
    args = parser.parse_args()
    if args.live_report and not args.check:
        parser.error("--live-report requires --check")
    report = json.loads(args.live_report.read_text()) if args.live_report else run()
    if args.check:
        report["check"] = check(report, json.loads(args.check.read_text()))
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    return int(any(result["match"] is not True for result in report.get("check", {}).values()))


if __name__ == "__main__":
    raise SystemExit(main())
