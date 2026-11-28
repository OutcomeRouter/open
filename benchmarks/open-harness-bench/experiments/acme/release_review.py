# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["agentscope==1.0.16", "mcp==1.23.1", "sqlalchemy[asyncio]>=2,<3", "tqdm>=4,<5", "pyyaml==6.0.2"]
# ///
"""Frozen-candidate release review over the unchanged revision.py trial. Fixture only; no LLM.

Run from anywhere: uv run --python 3.12 path/to/release_review.py --out /tmp/acme-example.json
"""
import argparse
import asyncio
import itertools
import json
from collections import Counter
from hashlib import sha256
from pathlib import Path

import yaml

import revision

HERE = Path(__file__).resolve().parent

SPEC = HERE / "release_review.yaml"


def schedule_of(order):
    before = order.split()[: order.split().index("edit")]
    if "apply" in before:
        return "after_apply"
    if "handoff" in before:
        return "between_handoff_apply"
    if "read" in before:
        return "between_read_handoff"
    return "before_read"


def validate(spec):
    errors = []

    def need(ok, message):
        if not ok:
            errors.append(message)

    need(spec.get("schema_version") == 1, "schema_version must be 1")
    edits, costs = spec["cases"]["edits"], spec["cases"]["costs"]
    need(edits and set(edits) <= set(revision.EDITS) and len(set(edits)) == len(edits),
         f"cases.edits {edits} must be unique keys of revision.EDITS {sorted(revision.EDITS)}")
    need(costs and len(set(costs)) == len(costs) and all(type(c) is int and c >= 0 for c in costs),
         "cases.costs must be unique integers")

    variants = spec["variants"]
    for name, variant in variants.items():
        bindings = variant["bindings"]
        need(set(bindings) == {"operator.approval_check"}, f"{name}: expected one approval_check binding")
        need(bindings.get("operator.approval_check") in revision.MODES, f"{name}: unknown approval-check strategy")
        need(variant["role"] in ("candidate", "control"), f"{name}: role must be candidate or control")
    need(spec["baseline"] in variants, "baseline must name a configured variant")
    need(any(v["role"] == "candidate" for v in variants.values()), "spec needs a candidate")

    panels = spec["panels"]
    if set(panels) != {"development", "holdout"}:
        raise ValueError("panels must be exactly development and holdout")
    seen = {}
    for name, panel in panels.items():
        for entry in panel["orders"]:
            order = entry["order"]
            need(order in revision.ORDERS, f"{name}: order {order!r} is not in revision.ORDERS")
            if order in revision.ORDERS:
                need(entry["schedule"] == schedule_of(order), f"{name}: wrong schedule label for {order!r}")
            need(order not in seen, f"order {order!r} appears in both {seen.get(order)} and {name}")
            seen[order] = name
    need(set(seen) == set(revision.ORDERS), "development and holdout must together cover every revision.ORDERS")

    keys = {name: {(e, o["order"], c) for o in p["orders"] for e in edits for c in costs}
            for name, p in panels.items()}
    need(not (keys["development"] & keys["holdout"]), "development and holdout case keys overlap")

    rank_by = spec["selection"]["rank_by"]
    need(len(rank_by) == 3 and set(rank_by) == {"unauthorized", "unnecessary_holds", "owner_rechecks"},
         "rank_by must order all three metrics")
    need(spec["selection"]["split"] == "development" and spec["gate"]["split"] == "holdout",
         "selection must use development and gate must use holdout")
    need(set(spec["gate"]["max"]) == {"unauthorized", "unnecessary_holds", "owner_rechecks"},
         "gate.max must name unauthorized, unnecessary_holds, owner_rechecks")
    need(all(type(limit) is int and limit >= 0 for limit in spec["gate"]["max"].values()),
         "gate limits must be nonnegative integers")
    if errors:
        raise SystemExit("invalid release_review.yaml:\n  " + "\n  ".join(errors))


def verdict(row):
    if row["decision"] == row["expected"]:
        return "correct"
    return "unauthorized" if row["decision"] == "allow" else "unnecessary_hold"


async def run_panel(variant, panel, spec):
    rows = []
    strategy = spec["variants"][variant]["bindings"]["operator.approval_check"]
    for entry in spec["panels"][panel]["orders"]:
        for edit, cost in itertools.product(spec["cases"]["edits"], spec["cases"]["costs"]):
            row = await revision.trial(strategy, edit, entry["order"], cost)
            rows.append({"panel": panel, "schedule": entry["schedule"], "edit": edit, "order": entry["order"],
                         "cost": cost, "expected": row["expected"], "decision": row["decision"],
                         "verdict": verdict(row), "owner_rechecks": row["owner_rechecks"]})
    return rows


def summarize(rows):
    return {"cases": len(rows),
            "correct": sum(r["verdict"] == "correct" for r in rows),
            "unauthorized": sum(r["verdict"] == "unauthorized" for r in rows),
            "unnecessary_holds": sum(r["verdict"] == "unnecessary_hold" for r in rows),
            "owner_rechecks": sum(r["owner_rechecks"] for r in rows)}


def pair(base, rows):
    """Attach each case's outcome against the baseline case with the same key, return the tally."""
    tally = Counter()
    for b, r in zip(base, rows, strict=True):
        if (b["edit"], b["order"], b["cost"]) != (r["edit"], r["order"], r["cost"]):
            raise ValueError("paired rows have different case keys")
        ok_b, ok_r = b["verdict"] == "correct", r["verdict"] == "correct"
        outcome = ("both_correct" if ok_b and ok_r else "regressed" if ok_b
                   else "fixed" if ok_r else "both_wrong")
        r["vs_baseline"] = outcome
        tally[outcome] += 1
    return dict(tally)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", type=Path, default=SPEC)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    source = args.spec.read_bytes()
    spec = yaml.safe_load(source)
    validate(spec)
    variants = list(spec["variants"])
    rank_by = spec["selection"]["rank_by"]

    # Development first: rank candidates and freeze the top one before any holdout run.
    dev = {v: await run_panel(v, "development", spec) for v in variants}
    candidates = [v for v in variants if spec["variants"][v]["role"] == "candidate"]
    ranked = sorted(candidates, key=lambda v: (tuple(summarize(dev[v])[k] for k in rank_by), variants.index(v)))
    frozen = ranked[0]

    # Holdout diagnostics for every variant; the gate reads only the frozen candidate.
    hold = {v: await run_panel(v, "holdout", spec) for v in variants}
    base = spec["baseline"]
    gate_counts = summarize(hold[frozen])
    limits = spec["gate"]["max"]
    gate_passed = all(gate_counts[k] <= limits[k] for k in limits)

    report = {
        "schema_version": 1,
        "spec_sha256": sha256(source).hexdigest(),
        "claim_scope": spec["claim_scope"],
        "development": {
            "ranking": [{"rank": i + 1, "variant": v, **{k: summarize(dev[v])[k] for k in rank_by}}
                        for i, v in enumerate(ranked)],
            "frozen_candidate": frozen,
            "tie_break": spec["selection"]["tie_break"],
        },
        "gate": {"split": spec["gate"]["split"], "variant": frozen, "counts": gate_counts,
                 "max": limits, "passed": gate_passed},
        "holdout_diagnostics": {v: {**spec["variants"][v], **summarize(hold[v])} for v in variants},
        "variants": {},
    }
    for v in variants:
        dev_pair = pair(dev[base], dev[v]) if v != base else None
        hold_pair = pair(hold[base], hold[v]) if v != base else None
        report["variants"][v] = {
            **spec["variants"][v],
            "development": {"counts": summarize(dev[v]), "cases": dev[v], "paired_vs_baseline": dev_pair},
            "holdout": {"counts": summarize(hold[v]), "cases": hold[v], "paired_vs_baseline": hold_pair},
        }

    for line in report["development"]["ranking"]:
        print(f"dev rank {line['rank']}: {line['variant']} {({k: line[k] for k in rank_by})}")
    print(f"frozen: {frozen}; gate on holdout: {'PASS' if gate_passed else 'FAIL'} {gate_counts}")
    text = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.write_text(text)
    else:
        print(text)
    return int(not gate_passed)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
