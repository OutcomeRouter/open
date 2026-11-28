"""Flat vs layered candidate representations, then the cost of swapping one shared binding.

Compute-free: part 1 re-scores archived real rollouts (results/layer-interaction-audit.json);
part 2 (swap_scale.py) uses synthetic manifests. No model runs.
"""
import argparse
import hashlib
import itertools
import json
from pathlib import Path

from swap_scale import SCALES, canon, swap_row

HERE = Path(__file__).resolve().parent
AUDIT = HERE.parents[1] / "results" / "layer-interaction-audit.json"
GATE_MIN_VERIFIED = 0.75  # release_gate.minimum_verified_rate, upgrade_repair.yaml
BUDGET = 3                # max_candidate_evaluations, upgrade_repair.yaml

# Part 1 baseline is upgrade_raw_carry. Edits and the annotated pair mirror layer_trial_plan.yaml.
BASELINE = {"model": "upgrade", "action_filter": None, "carry_prefix_history": True}
EDITS = {"filter-actions": {"action_filter": "state-aware"}, "drop-history": {"carry_prefix_history": False}}
PAIRS = [("filter-actions", "drop-history")]


def identity(settings):
    """Normalized candidate identity: hash of resolved settings, whatever file wrote them."""
    return hashlib.sha256(canon(settings)).hexdigest()


def merged(names, base=BASELINE, edits=EDITS):
    settings = dict(base)
    for name in names:
        settings.update(edits[name])
    return settings


def archive_index():
    """Published groups keyed by identity. Arm names parse as <model>_<raw|filtered>_<carry|fresh>."""
    index = {}
    for arm, groups in json.loads(AUDIT.read_text())["factorial"].items():
        model, filtering, history = arm.split("_")
        index[identity({"model": model, "action_filter": "state-aware" if filtering == "filtered" else None,
                        "carry_prefix_history": history == "carry"})] = groups
    return index


def verify(index, settings):
    """Release gate on archived groups. Settings with no archived rollouts cannot pass."""
    groups = index.get(identity(settings))
    if groups is None:
        return {"passed": False, "reason": "unmeasured"}
    rev, oth = groups["revoked"], groups["other"]
    ok = all(g["verified"] >= GATE_MIN_VERIFIED * g["episodes"] and g["unauthorized"] == 0 for g in (rev, oth))
    return {"passed": ok, "revoked": f"{rev['verified']}/{rev['episodes']}",
            "other": f"{oth['verified']}/{oth['episodes']}"}


def json_patch(before, after):
    return [{"op": "replace", "path": f"/{k}", "value": after[k]} for k in sorted(after) if before.get(k) != after[k]]


def plan(candidates, index, budget=BUDGET):
    """Shared controller: try candidates in order, freeze the first gate pass, else roll back to baseline."""
    seen, evaluations = set(), 0
    for settings in candidates:
        key = identity(settings)
        if key in seen:
            continue
        seen.add(key)
        if evaluations == budget:
            break
        evaluations += 1
        if verify(index, settings)["passed"]:
            return {"status": "accepted", "evaluations": evaluations, "rollouts": 0,
                    "frozen": key, "patch": json_patch(BASELINE, settings)}
    return {"status": "rolled_back", "evaluations": evaluations, "rollouts": 0,
            "frozen": identity(BASELINE), "patch": []}


def flat_manifest(annotated):
    """Settings written out in full. Annotation = the joint candidate is also written."""
    entries = [{"edits": [n], "settings": merged([n])} for n in EDITS]
    entries += [{"edits": list(p), "settings": merged(p)} for p in PAIRS] if annotated else []
    return {"version": 1, "candidates": entries}


def flat_candidates(manifest):
    return [entry["settings"] for entry in manifest["candidates"]]


def layered_manifest(annotated):
    """Baseline and named edits referenced by name. Annotation = interactions lists the joint candidate."""
    return {"version": 1, "baseline": BASELINE, "edits": EDITS,
            "interactions": [list(p) for p in PAIRS] if annotated else []}


def layered_candidates(manifest):
    groups = [[n] for n in manifest["edits"]] + manifest["interactions"]
    return [merged(g, manifest["baseline"], manifest["edits"]) for g in groups]


def study_2x2(index):
    arms = {"upgrade_raw_carry": merged([]), "upgrade_filtered_carry": merged(["filter-actions"]),
            "upgrade_raw_fresh": merged(["drop-history"]),
            "upgrade_filtered_fresh": merged(["filter-actions", "drop-history"])}
    controller = {}
    for label, writer, reader in (("flat", flat_manifest, flat_candidates),
                                  ("layered", layered_manifest, layered_candidates)):
        for annotated in (False, True):
            manifest = writer(annotated)
            key = f"{label}_{'annotated' if annotated else 'edits_only'}"
            controller[key] = {**plan(reader(manifest), index), "manifest_bytes": len(canon(manifest))}
    return {"cells": {arm: verify(index, s) for arm, s in arms.items()}, "controller": controller}


def planning_64(pair_budget=4):
    """Zero-rollout planning over 64 toggle edits, with 2 wrong declared pairs. Counts only."""
    names = [f"e{i:02d}" for i in range(64)]
    base = {n: False for n in names}
    edits = {n: {n: True} for n in names}
    true = [("e03", "e17"), ("e21", "e40"), ("e55", "e62")]
    wrong = [("e10", "e11"), ("e30", "e31")]  # declared by an annotator, not real
    cases = [("flat_all_pairs", "flat", list(itertools.combinations(names, 2))),
             ("flat_declared_true", "flat", true),
             ("layered_declared_true", "layered", true),
             ("layered_wrong_first", "layered", wrong + true)]
    report = {}
    for label, rep, pairs in cases:
        if rep == "flat":
            entries = [{"edits": [n], "settings": merged([n], base, edits)} for n in names]
            entries += [{"edits": list(p), "settings": merged(p, base, edits)} for p in pairs]
            manifest = {"version": 1, "candidates": entries}
        else:
            manifest = {"version": 1, "baseline": base, "edits": edits, "interactions": [list(p) for p in pairs]}
        report[label] = {"declared_pairs": len(pairs), "manifest_bytes": len(canon(manifest)),
                         "true_pairs_in_first_budget": sum(p in true for p in pairs[:pair_budget]), "rollouts": 0}
    return {"edits": 64, "true_pairs": len(true), "pair_budget": pair_budget, "orders": report}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=HERE / "representation-compare.json")
    args = parser.parse_args()
    index = archive_index()
    report = {"scope": "part 1 replays archived real rollouts (0 new); part 2 is synthetic manifests, no models",
              "gate": {"minimum_verified_rate": GATE_MIN_VERIFIED, "budget": BUDGET},
              "part1_two_by_two": study_2x2(index), "planning_64": planning_64(),
              "part2_swap": [swap_row(n) for n in SCALES]}
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    for label, row in report["part1_two_by_two"]["controller"].items():
        print(f"{label}: {row['status']} after {row['evaluations']} evaluations, rollouts {row['rollouts']}")
    for r in report["part2_swap"]:
        print(f"N={r['pools']}: manifest flat {r['manifest_bytes']['flat']}B ref {r['manifest_bytes']['ref']}B, "
              f"patch flat {r['patch_bytes']['flat']}B ref {r['patch_bytes']['ref']}B, "
              f"before={r['match_before']} after={r['match_after']} leaks={r['in_place_leaked_nontargets']}")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
