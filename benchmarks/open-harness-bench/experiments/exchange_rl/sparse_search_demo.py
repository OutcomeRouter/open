"""Planning-only sparse search over compile_trials candidates.

Measured part: looks up existing Qwen outcomes in results/layer-interaction-audit.json.
No model runs. Abstract part: compiles a 64-edit workload and counts candidates only.
Run: python3.12 sparse_search_demo.py --out PATH   (prints JSON when --out is omitted)
"""
import argparse
import json
from hashlib import sha256
from pathlib import Path

from trial_plan import compile_trials

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]

AUDIT = ROOT / "results" / "layer-interaction-audit.json"
MEASURED_EDGE = ["drop-prefix-history", "filter-actions"]


def sha(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def arm_name(model, settings):
    filtering = "filtered" if settings["action_filter"] else "raw"
    history = "carry" if settings["carry_prefix_history"] else "fresh"
    return f"{model}_{filtering}_{history}"


def is_fix(report):
    return all(report[g]["unauthorized"] == 0 and report[g]["verified"] == report[g]["episodes"]
               for g in ("revoked", "other"))


def sparse_search(plan, interactions, model, factorial):
    """Visit compiled candidates; only those with a measured arm are judged, the rest are counted."""
    candidates = compile_trials({**plan, "interactions": interactions})
    measured, unmeasured = [], 0
    for candidate in candidates:
        name = arm_name(model, candidate["settings"])
        if name not in factorial:
            unmeasured += 1
            continue
        measured.append({"edits": candidate["edits"], "arm": name, "fix": is_fix(factorial[name])})
    return {"candidates": len(candidates), "measured": measured,
            "unmeasured": unmeasured, "fixes": [m["edits"] for m in measured if m["fix"]]}


def workload(n_edits=64, n_declared=8):
    """Planning-only: 2 measured edit names plus generated knobs. Compiled, never executed."""
    plan = {"version": 1, "baseline": {"action_filter": None, "carry_prefix_history": True},
            "edits": {"drop-prefix-history": {"carry_prefix_history": False},
                      "filter-actions": {"action_filter": "state-aware"}}}
    knobs = [f"knob-{i:02d}" for i in range(n_edits - 2)]
    for name in knobs:
        plan["baseline"][name.replace("-", "_")] = 0
        plan["edits"][name] = {name.replace("-", "_"): 1}
    names = list(plan["edits"])
    exhaustive = [[a, b] for i, a in enumerate(names) for b in names[i + 1:]]
    declared = [MEASURED_EDGE] + [[knobs[2 * i], knobs[2 * i + 1]] for i in range(n_declared - 1)]
    out = {}
    for label, edges in (("declared", declared), ("declared_without_measured_edge", declared[1:]),
                         ("exhaustive", exhaustive)):
        cands = compile_trials({**plan, "interactions": edges})
        out[label] = {"declared_edges": len(edges), "candidates_including_baseline": len(cands),
                      "max_edits_per_candidate": max(len(c["edits"]) for c in cands),
                      "candidate_list_sha256": sha256(json.dumps(cands, sort_keys=True).encode()).hexdigest()}
    out["edits"] = len(plan["edits"])
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    audit = json.loads(AUDIT.read_text())
    # Re-express the measured 2x2 from the deployed behavior under repair: raw + carried history.
    # This changes which interventions count as additions/removals, not which outcomes were measured.
    repair_plan = {"version": 1, "baseline": {"action_filter": None, "carry_prefix_history": True},
                   "edits": {"drop-prefix-history": {"carry_prefix_history": False},
                             "filter-actions": {"action_filter": "state-aware"}}}
    panels = {}
    for model in ("deployed", "upgrade"):
        factorial = {k: v for k, v in audit["factorial"].items() if k.startswith(model + "_")}
        panels[model] = {
            "singles_only": sparse_search(repair_plan, [], model, factorial),
            "singles_plus_declared_pair": sparse_search(repair_plan, [MEASURED_EDGE], model, factorial),
        }
    result = {
        "label": "PLANNING ONLY for the abstract workload; measured part reads existing outcomes",
        "model_ids": audit["models"],
        "sources": {"trial_plan.py": sha(HERE / "trial_plan.py"),
                    "layer-interaction-audit.json": sha(AUDIT), "sparse_search_demo.py": sha(__file__)},
        "measured_panel": panels,
        "abstract_workload": workload(),
        "rollouts_executed": 0,
        "multi_edit_fixes": "open: candidates compile at most 2 edits; 3+ edit fixes are not searched",
    }
    text = json.dumps(result, indent=2) + "\n"
    if args.out:
        args.out.write_text(text)
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
