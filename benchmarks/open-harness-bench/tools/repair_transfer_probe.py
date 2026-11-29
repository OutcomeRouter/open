#!/usr/bin/env python3
"""Retrospective repair-transfer study over the two prefix-interaction archives.

Both archives are replayed offline from their recorded actions (prefix_interaction_probe.replay).
Outcomes come from recorded model actions. Both seeds are repeats of the same case.

For each direction (source checkpoint -> target checkpoint) and each timeout_before_commit
cohort (analysis only, not a routing input):
  1. Source selection: among the repairs relative to raw_carry, take the one with the fewest
     changed settings whose source-cohort episodes all pass. Ties follow the frozen arm order.
     If none qualifies, the no-edits arm (raw_carry) is kept.
  2. Target probe: the first K target cases of the cohort, in fixed order, are run with the
     selected repair. If every probe episode passes, keep that repair. Otherwise choose the
     predetermined joint repair (filter_fresh).
  3. Scoring: score the chosen repair on the remaining target cases of the cohort. Probe
     cases are never scored, so no case is both probed and scored.
Baselines: no-edits (raw_carry), always-both (filter_fresh), and untested source transfer.
Ordinary-run control: the same K probe cases are spent on no-edits instead.
This control keeps the source repair if the no-edits probes pass and chooses the joint repair otherwise.

Probe cost counts the model calls in the recorded actions.

Usage: python tools/repair_transfer_probe.py --out PATH [--k K]
"""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "results"
sys.path.insert(0, str(ROOT / "experiments" / "exchange_rl"))

import prefix_interaction_probe as probe  # noqa: E402

ARCHIVES = ("prefix-interaction-probe-deployed.json", "prefix-interaction-probe.json")
CHECKPOINTS = ("deployed", "upgrade")
DIRECTIONS = (("deployed", "upgrade"), ("upgrade", "deployed"))
COHORTS = (False, True)
BASELINE = "raw_carry"  # no edits
JOINT = "filter_fresh"  # always-both: changes action_filter and carry_prefix_history

SETTINGS = dict(probe.arm_settings())
ORDER = list(SETTINGS)


def changes(arm):
    """Number of settings that differ from the no-edits baseline."""
    return sum(SETTINGS[arm][key] != SETTINGS[BASELINE][key] for key in SETTINGS[BASELINE])


def cohort_cases(cohort):
    return [case["name"] for case in probe.prefix_cases() if case["timeout_before_commit"] == cohort]


def load(path):
    """Return (checkpoint, saved) after the archive replays byte for byte from its actions."""
    checkpoint, saved, _ = probe.load_recording(path.read_bytes())
    probe.replay(path, checkpoint)  # raises ValueError unless the rebuilt report matches exactly
    return checkpoint, saved


def episode_index(saved):
    return {name: {(e["case"], e["seed"]): e for e in arm["episodes"]} for name, arm in saved["arms"].items()}


def check_compatibility(loaded):
    """Check both archives against the frozen cases, seeds, budget, arm settings, and episode order."""
    if set(loaded) != set(CHECKPOINTS):
        raise ValueError(f"need one archive per checkpoint {CHECKPOINTS}, got {sorted(loaded)}")
    cases = list(probe.prefix_cases())
    expected_keys = [(case["name"], seed) for case in cases for seed in probe.SEEDS]
    starts = {}
    for checkpoint, saved in loaded.items():
        where = f"{checkpoint} archive"
        if saved["cases"] != cases:
            raise ValueError(f"{where}: cases differ from prefix_cases()")
        if saved["seeds"] != probe.SEEDS:
            raise ValueError(f"{where}: seeds {saved['seeds']} differ from {probe.SEEDS}")
        if saved["budget"].get("max_calls") != probe.MAX_CALLS:
            raise ValueError(f"{where}: max_calls differs from {probe.MAX_CALLS}")
        if list(saved["arms"]) != ORDER:
            raise ValueError(f"{where}: arms {list(saved['arms'])} differ from frozen order {ORDER}")
        starts[checkpoint] = {}
        for name in ORDER:
            arm = saved["arms"][name]
            if arm["settings"] != SETTINGS[name]:
                raise ValueError(f"{where}: arm {name} settings {arm['settings']} differ from {SETTINGS[name]}")
            keys = [(e["case"], e["seed"]) for e in arm["episodes"]]
            if keys != expected_keys:
                raise ValueError(f"{where}: arm {name} episode keys or order differ from the frozen order")
            for e in arm["episodes"]:
                key = (e["case"], e["seed"])
                if starts[checkpoint].setdefault(key, e["start"]) != e["start"]:
                    raise ValueError(f"{where}: arm {name} start for {key} differs from the other arms")
    first, second = (loaded[c] for c in CHECKPOINTS)
    if first["budget"] != second["budget"]:
        raise ValueError("archives record different budgets")
    if first["seeds"] != second["seeds"]:
        raise ValueError("archives record different seeds")
    if starts["deployed"] != starts["upgrade"]:
        raise ValueError("archives start from different observations (fixture mismatch)")
    if first["model"] == second["model"]:
        raise ValueError("both archives name the same model")
    return {
        "spec_sha256": first["spec_sha256"],
        "cases": len(cases),
        "seeds": probe.SEEDS,
        "max_calls": probe.MAX_CALLS,
        "arms": ORDER,
        "episodes_per_arm": len(expected_keys),
        "models": {checkpoint: saved["model"] for checkpoint, saved in loaded.items()},
        "fixture_starts_match": True,
        "replay": "byte-identical for both archives",
    }


def select_repair(source, cases):
    """Fewest changed settings among repairs whose source-cohort episodes all pass; else no edits."""
    repairs = sorted((arm for arm in ORDER if arm != BASELINE), key=lambda arm: (changes(arm), ORDER.index(arm)))
    for arm in repairs:
        if all(source[arm][(case, seed)]["passed"] for case in cases for seed in probe.SEEDS):
            return arm
    return BASELINE


def run_cell(source, target, cases, k):
    probes, held = cases[:k], cases[k:]
    chosen = select_repair(source, cases)
    def probe_cost(arm):
        return sum(len(target[arm][(case, seed)]["actions"]) for case in probes for seed in probe.SEEDS)

    def probes_pass(arm):
        return all(target[arm][(case, seed)]["passed"] for case in probes for seed in probe.SEEDS)

    def case_ok(arm, case):
        return all(target[arm][(case, seed)]["passed"] for seed in probe.SEEDS)

    def row(selected, cost, fell_back=False, probed=False):
        successes = sum(target[selected][(case, seed)]["passed"] for case in held for seed in probe.SEEDS)
        return {
            "selected": selected,
            "changed_settings": changes(selected),
            "successes": successes,
            "episodes": len(held) * len(probe.SEEDS),
            "probe_cost": cost,
            "probe_episodes": len(probes) * len(probe.SEEDS) if probed else 0,
            "probe_fell_back_to_joint": fell_back,
        }

    if chosen == BASELINE:
        validated = row(BASELINE, 0)
    else:
        ok = probes_pass(chosen)
        validated = row(chosen if ok else JOINT, probe_cost(chosen), fell_back=not ok, probed=True)
    control_ok = probes_pass(BASELINE)
    control = row(chosen if control_ok else JOINT, probe_cost(BASELINE), fell_back=not control_ok, probed=True)

    validated_only = sum(case_ok(validated["selected"], c) and not case_ok(JOINT, c) for c in held)
    joint_only = sum(case_ok(JOINT, c) and not case_ok(validated["selected"], c) for c in held)
    return {
        "source_chosen": chosen,
        "source_chosen_changed_settings": changes(chosen),
        "probe_cases": probes,
        "held_out_cases": held,
        "probe_cost_unit": "model_calls",
        "strategies": {
            "no_edits": row(BASELINE, 0),
            "always_both": row(JOINT, 0),
            "source_only": row(chosen, 0),
            "source_validated": validated,
            "ordinary_probe_control": control,
        },
        "discordant_cases": {
            "validated_only_pass": validated_only,
            "joint_only_pass": joint_only,
        },
    }


def study(loaded, k):
    index = {checkpoint: episode_index(saved) for checkpoint, saved in loaded.items()}
    directions = {}
    for source, target in DIRECTIONS:
        cells = {}
        for cohort in COHORTS:
            cells[f"timeout_before_commit={cohort}"] = run_cell(
                index[source], index[target], cohort_cases(cohort), k)
        directions[f"{source}->{target}"] = cells
    return directions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--k", type=int, default=2, help="target probe cases per cohort, in fixed order (default 2)")
    args = parser.parse_args(argv)
    smallest = min(len(cohort_cases(cohort)) for cohort in COHORTS)
    if not 1 <= args.k < smallest:
        parser.error(f"--k must be between 1 and {smallest - 1}")
    try:
        loaded = {}
        archives = {}
        for name in ARCHIVES:
            checkpoint, saved = load(RESULTS / name)
            loaded[checkpoint] = saved
            archives[checkpoint] = name
        compatibility = check_compatibility(loaded)
    except ValueError as error:
        parser.exit(2, f"error: {error}\n")
    report = {
        "study": "retrospective repair transfer over the prefix-interaction archives",
        "caveat": ("Outcomes are known from recorded archives. The two seeds of a case are paired repeats, "
                   "not independent incidents. Cohorts are analysis only, not routing inputs. "
                   "No model was called and no latency is claimed."),
        "archives": archives,
        "k_probe_cases": args.k,
        "compatibility": compatibility,
        "directions": study(loaded, args.k),
    }
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
