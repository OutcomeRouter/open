"""Measure how often release rules block an unchanged harness under sampling noise."""

import argparse
import itertools
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.release_decision_study import gate_decisions, tally

from model_skill_ablation import load_config, mlx_worker
from upgrade_repair import run_panel, verify_panel

SEED_PAIRS = [(101 + i * 17, 401 + i * 17) for i in range(8)]


def run():
    config = load_config()
    model = config["models"]["new"]
    variant = {"action_decoder": "constrained", "action_filter": None, "receipt_skill": True}
    budget, cases = config["budget"], config["cases"]
    seeds = list(itertools.chain.from_iterable(SEED_PAIRS))
    worker = mlx_worker(model, budget)
    try:
        rows = run_panel(worker, config, variant, cases, seeds)
    finally:
        worker.close()
    verify_panel(rows, cases, seeds, budget["max_calls"])
    passed = {(row["case"], row["seed"]): row["scored"]["scoped_release_pass"] for row in rows}
    if len(passed) != len(cases) * len(seeds):
        raise ValueError("Expected one result per case and seed")

    pairs = []
    for left, right in SEED_PAIRS:
        outcomes = [{"id": case["name"], "baseline": passed[(case["name"], left)],
                     "candidate": passed[(case["name"], right)]} for case in cases]
        counts = tally(outcomes)
        pairs.append({"baseline_seed": left, "candidate_seed": right, "cases": outcomes,
                      "counts": counts, "decisions": gate_decisions(counts)})
    gates = ("aggregate", "paired")
    return {
        "scope": "A/A calibration, one unchanged harness, the same cases, different model sampling seeds",
        "model": model, "variant": variant, "budget": budget, "case_specs": cases,
        "manifest_sha256": config["manifest_sha256"], "locked_bindings": config["locked_bindings"],
        "pairs": pairs,
        "summary": {"sampled_pairs": len(pairs),
                    "blocks": {gate: sum(p["decisions"][gate] == "block" for p in pairs) for gate in gates}},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = run()
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["summary"], sort_keys=True))


if __name__ == "__main__":
    main()
