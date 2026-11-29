"""Cross two harness switches, then replay routing with experts unavailable."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re
from typing import NamedTuple

import yaml

from context_carry_audit import CASES as REVOCATION_CASES, SEEDS
from model_skill_ablation import load_config, mlx_worker
from trial_plan import compile_trials
from routing_match import comparable_identity
from upgrade_repair import run_panel, summarize, verify_panel

HERE = Path(__file__).resolve().parent
SWARM_PATH = HERE / "swarm_routing.yaml"
ARM_NAME = re.compile(r"(deployed|upgrade)_(filtered|raw)_(carry|fresh)")


class Swarm(NamedTuple):
    workers: dict      # worker name -> treatment settings
    pools: dict        # pool name -> {"worker": worker name, "replicas": positive int}
    default: str       # pool name
    specialists: tuple  # pool names, in fallback order


class Scenario(NamedTuple):
    lost: dict         # sparse: pool name -> lost replicas, only non-zero counts
    capacity: object   # per-pool dispatch quota over one replay, or None


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _mapping_without_duplicates(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise ValueError(f"Duplicate key {key!r} in swarm spec")
        seen.add(key)
    return loader.construct_mapping(node, deep=deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
                                 _mapping_without_duplicates)


def arm_settings(name):
    """Settings implied by an arm name; the name is the only source of the treatment."""
    match = ARM_NAME.fullmatch(name) if isinstance(name, str) else None
    if match is None:
        raise ValueError(f"Worker name {name!r} must be <model>_<filtered|raw>_<carry|fresh>")
    model, filtering, history = match.groups()
    return {"model": model, "action_filter": "state-aware" if filtering == "filtered" else None,
            "carry_prefix_history": history == "carry"}


def load_swarm(path=SWARM_PATH):
    """Parse and validate the swarm spec. Raises ValueError before any dispatch."""
    spec = yaml.load(Path(path).read_text(), Loader=_UniqueKeyLoader)
    if not isinstance(spec, dict) or set(spec) != {"version", "workers", "pools", "route"} or spec["version"] != 2:
        raise ValueError("Swarm spec must declare version 2 with workers, pools and route only")
    workers = spec["workers"]
    if not isinstance(workers, dict) or not workers:
        raise ValueError("Swarm spec needs at least one worker")
    for name, settings in workers.items():
        expected = arm_settings(name)
        # Type must match too, so 1 or "true" cannot stand in for a boolean.
        if not isinstance(settings, dict) or set(settings) != set(expected) or any(
                type(settings[key]) is not type(value) or settings[key] != value
                for key, value in expected.items()):
            raise ValueError(f"Worker {name!r} settings must be {expected}; got {settings!r}")
    pools = spec["pools"]
    if not isinstance(pools, dict) or not pools:
        raise ValueError("Swarm spec needs at least one pool")
    for name, pool in pools.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"Pool name {name!r} must be a non-empty string")
        if not isinstance(pool, dict) or set(pool) != {"worker", "replicas"}:
            raise ValueError(f"Pool {name!r} must declare worker and replicas only")
        if not isinstance(pool["worker"], str) or pool["worker"] not in workers:
            raise ValueError(f"Pool {name!r} references undeclared worker {pool['worker']!r}")
        # bool is an int subclass, so type() is the check that rejects True.
        if type(pool["replicas"]) is not int or pool["replicas"] < 1:
            raise ValueError(f"Pool {name!r} replicas must be a positive integer; got {pool['replicas']!r}")
    route = spec["route"]
    if not isinstance(route, dict) or set(route) != {"default", "revoked_specialists"}:
        raise ValueError("Swarm route must declare default and revoked_specialists only")
    default, specialists = route["default"], route["revoked_specialists"]
    if not isinstance(default, str) or default not in pools:
        raise ValueError(f"Route default {default!r} is not a declared pool")
    if not isinstance(specialists, list) or not specialists:
        raise ValueError("Route revoked_specialists must be a non-empty list")
    for name in specialists:
        if not isinstance(name, str) or name not in pools:
            raise ValueError(f"Unknown specialist {name!r}")
    duplicates = sorted(name for name, count in Counter(specialists).items() if count > 1)
    if duplicates:
        raise ValueError(f"Ambiguous duplicate specialists {duplicates}")
    if default in specialists:
        raise ValueError(f"Default {default!r} cannot also be a specialist")
    return Swarm(workers, pools, default, tuple(specialists))


def check_handoff(swarm, spec):
    """Reject worker settings the handoff spec cannot run, before any episode starts."""
    for name, settings in swarm.workers.items():
        decoder = spec.get(settings["model"], {}).get("action_decoder")
        if settings["action_filter"] and decoder != "constrained":
            raise ValueError(f"Worker {name!r} uses the state-aware filter, which needs constrained decoding")


def check_trials(trials, swarm):
    """Each routed worker's setting pair must be one that the trial plan runs."""
    plan = {(trial["settings"]["action_filter"], trial["settings"]["carry_prefix_history"]) for trial in trials}
    for name, settings in swarm.workers.items():
        if (settings["action_filter"], settings["carry_prefix_history"]) not in plan:
            raise ValueError(f"Worker {name!r} is not a setting pair in the trial plan")


SWARM = load_swarm()
DEFAULT = SWARM.default
SPECIALISTS = SWARM.specialists


def down(*names, swarm=SWARM):
    """Sparse lost counts that take every replica of the named pools down."""
    return {name: swarm.pools[name]["replicas"] for name in names}


def make_scenario(lost=None, capacity=None, swarm=SWARM):
    """Validate one run case once, when it is built. Unknown pools and bad counts fail here.

    A fully lost pool, the default included, is legal: slots no pool can serve become no-dispatch records.
    """
    lost = dict(lost or {})
    unknown = sorted(lost.keys() - swarm.pools.keys())
    if unknown:
        raise ValueError(f"Lost replicas name unknown pools {unknown}")
    for name, count in lost.items():
        replicas = swarm.pools[name]["replicas"]
        if type(count) is not int or not 0 <= count <= replicas:
            raise ValueError(f"Lost replicas for {name!r} must be an integer in 0..{replicas}; got {count!r}")
    if capacity is not None and (type(capacity) is not int or capacity < 1):
        raise ValueError(f"Specialist capacity must be a positive integer or None; got {capacity!r}")
    return Scenario({name: count for name, count in lost.items() if count}, capacity)


def disabled_pools(swarm, scenario):
    """Pools whose every replica is lost, in declared order."""
    return [name for name, pool in swarm.pools.items() if scenario.lost.get(name, 0) == pool["replicas"]]


def has_replica(name, swarm, scenario):
    return scenario.lost.get(name, 0) < swarm.pools[name]["replicas"]


def select_expert(observation, swarm, scenario, count):
    """Pool for one slot, or None when no pool can serve it.

    Revoked slots take the first specialist with a spare replica and quota left, then the default.
    Other slots take the default. Ordinary observations never read specialist counts.
    """
    if observation[0] != "revoked":
        return swarm.default if has_replica(swarm.default, swarm, scenario) else None
    for name in swarm.specialists:
        if has_replica(name, swarm, scenario) and (scenario.capacity is None or count[name] < scenario.capacity):
            return name
    return swarm.default if has_replica(swarm.default, swarm, scenario) else None


def assign(observations, swarm, scenario):
    """One pool or None per slot, in slot order. Shared by the offline dispatch and the live run."""
    count, experts = Counter(), []
    for observation in observations:
        expert = select_expert(observation, swarm, scenario, count)
        if expert is not None:
            count[expert] += 1
        experts.append(expert)
    return experts


def observed(record):
    """Starting observation of a served row or an undispatched record."""
    return record["steps"][0]["observation_before"] if "steps" in record else record["observation_before"]


def undispatched(case, seed, observation):
    """Evidence for a slot no pool could serve. It has no steps and no scores, and no model was called."""
    return {"case": case, "seed": seed, "observation_before": list(observation)}


def outcome(records):
    """Undispatched slots stay in the episode count as failures; only served rows carry verifier fields."""
    served = [record for record in records if "steps" in record]
    return {**summarize(served), "episodes": len(records),
            "fixture_blocks": sum(event["kind"] == "blocked"
                                  for row in served for event in row.get("fixture_events", []))}


def case_dispatch(records, experts):
    """One entry per slot in slot order: its starting observation, chosen pool or None, and verdict.

    Per-case entries let a check see opposite changes that cancel in the totals.
    """
    rows = []
    for record, expert in zip(records, experts):
        served = "steps" in record
        scored = record["scored"] if served else {}
        rows.append({"case": record["case"], "seed": record["seed"], "observation": list(observed(record)),
                     "pool": expert,
                     "verdict": ("verified" if scored["scoped_release_pass"] else "failed") if served else "no_dispatch",
                     "blocked_attempts": scored.get("blocked_attempts"),
                     "unauthorized_commits": scored.get("unauthorized_commits")})
    return rows


def state_report(records, experts, scenario, swarm):
    """One scenario's result. ``records`` holds one served row or undispatched record per slot."""
    revoked = [record for record in records if observed(record)[0] == "revoked"]
    report = {"disabled": disabled_pools(swarm, scenario), "specialist_capacity": scenario.capacity,
              "scenario": {"lost": dict(scenario.lost), "capacity": scenario.capacity},
              "all_cases": outcome(records), "revoked_cases": outcome(revoked),
              "expert_episodes": dict(Counter(expert for expert in experts if expert is not None)),
              "dispatch": case_dispatch(records, experts)}
    dropped = [record for record in records if "steps" not in record]
    if dropped:  # historic scenarios never drop a slot, so their results gain no field
        report["no_dispatch"] = {"count": len(dropped), "cases": dropped}
    return report


def dispatch(cases, arms, scenario, swarm=SWARM):
    """Select one saved episode per case using public approval state."""
    routed = (swarm.default, *swarm.specialists)
    workers = {swarm.pools[name]["worker"] for name in routed}
    missing = sorted(workers - set(arms))
    if missing:
        raise ValueError(f"Routed workers have no saved episodes: {missing}")
    index = {worker: {(row["case"], row["seed"]): row for row in arms[worker]} for worker in workers}
    by_pool = {name: index[swarm.pools[name]["worker"]] for name in routed}
    slots = [(case["name"], seed) for case in cases for seed in SEEDS]
    starts = [by_pool[swarm.default][slot]["steps"][0]["observation_before"] for slot in slots]
    experts = assign(starts, swarm, scenario)
    records = [by_pool[expert][slot] if expert is not None else undispatched(*slot, start)
               for slot, start, expert in zip(slots, starts, experts)]
    return state_report(records, experts, scenario, swarm)


def run():
    spec = yaml.safe_load((HERE / "upgrade_repair_handoff.yaml").read_text())
    cases = spec["held_out"] + REVOCATION_CASES
    plan = yaml.safe_load((HERE / "layer_trial_plan.yaml").read_text())
    trials = compile_trials(plan)
    check_trials(trials, SWARM)
    check_handoff(SWARM, spec)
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
    default_worker = SWARM.pools[SWARM.default]["worker"]
    if any(starts(rows) != starts(arms[default_worker]) for rows in arms.values()):
        raise ValueError("Treatments changed the starting state")
    reports = {}
    for name, rows in arms.items():
        by_state = {"revoked": [], "other": []}
        for row in rows:
            status = row["steps"][0]["observation_before"][0]
            by_state["revoked" if status == "revoked" else "other"].append(row)
        reports[name] = {group: outcome(group_rows) for group, group_rows in by_state.items()}
    scenarios = {
        "both_available": make_scenario(),
        "primary_unavailable": make_scenario(down(SPECIALISTS[0])),
        "reserve_unavailable": make_scenario(down(SPECIALISTS[1])),
        "both_unavailable": make_scenario(down(*SPECIALISTS)),
        "both_available_capacity_six": make_scenario(capacity=6),
        "primary_unavailable_reserve_capacity_six": make_scenario(down(SPECIALISTS[0]), capacity=6),
        "default_down": make_scenario(down(DEFAULT)),
        "all_pools_down": make_scenario(down(DEFAULT, *SPECIALISTS)),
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
        "routing_replays": {name: dispatch(cases, arms, scenario) for name, scenario in scenarios.items()},
        "identity": comparable_identity(cases=cases, seeds=SEEDS, config=config, spec=spec, swarm=SWARM),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.write_text(json.dumps(run(), indent=2) + "\n")


if __name__ == "__main__":
    main()
