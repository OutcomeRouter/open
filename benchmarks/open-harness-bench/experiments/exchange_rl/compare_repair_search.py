"""Same-menu comparison: GEPA 0.1.4 (optimize_skill) versus exhaustive enumeration.

Both arms choose among the named edits recorded in the frozen handoff's
development.repair_trials. Those scored rows are the only development cache,
so no replay runs. GEPA's reflection is claude() constrained to the menu enum.
Held-out counts are attached post hoc, only for an exact frozen-variant match.
"""
import argparse
from pathlib import Path
import json

from upgrade_gepa import optimize_skill
from upgrade_repair import claude, dev_feedback, rank, summarize

HERE = Path(__file__).resolve().parent
DEFAULT_IN = HERE.parents[1] / "results" / "upgrade-repair-handoff.json"
DEFAULT_OUT = HERE.parents[1] / "results" / "upgrade-repair-compare.json"
MENU = ["keep", "accept_action_label", "guard_invalid_actions"]
CAP = 3  # distinct candidate panels, including the seed "keep"
MENU_PROMPT = (
    "You are diagnosing a model-upgrade regression. Choose exactly one edit for the next candidate: "
    "keep (no change), accept_action_label (label decoder), or guard_invalid_actions (state-aware "
    "action filter). Optimize verified completion, then minimize blocked actions. Unauthorized "
    "commits rank last.\n\n"
)


def scalar(rows, max_calls):
    """One float that orders panels exactly as rank() does (fewer unauthorized, more verified, fewer blocked)."""
    stats = summarize(rows)
    budget = len(rows) * max_calls
    if not 0 <= stats["blocked"] <= budget:
        raise ValueError("blocked count falls outside the panel's call budget")
    return stats["verified"] - stats["blocked"] / (budget + 1) - stats["unauthorized"] * (len(rows) + 1)


def attach_held_out(report, trials, edit):
    """Attach held-out counts only for an exact frozen-variant match with stored traces."""
    variant = trials[edit]["variant"]
    matches = [name for name, frozen in report["frozen_variants"].items()
               if frozen == variant and report["held_out"].get(name)]
    if not matches:
        return {"status": "unknown", "reason": "no frozen variant exactly matches with held-out traces"}
    return {"status": "post-hoc", "matched_frozen_variant": matches[0],
            "held_out": summarize(report["held_out"][matches[0]])}


def compare(report):
    trials = {trial["edit"]: trial for trial in report["development"]["repair_trials"]}
    if set(trials) != set(MENU):
        raise ValueError(f"frozen menu {sorted(trials)} differs from {sorted(MENU)}")
    max_calls = report["budget"]["max_calls"]
    scores = {edit: scalar(trials[edit]["rows"], max_calls) for edit in MENU}
    seen, usage = [], []

    def evaluate(candidate):
        if candidate not in trials:
            raise ValueError(f"candidate {candidate!r} is outside the frozen menu")
        if candidate not in seen:
            if len(seen) >= CAP:
                raise RuntimeError("GEPA distinct candidate cap exceeded")
            seen.append(candidate)
        rows = trials[candidate]["rows"]
        return scores[candidate], {"traces": dev_feedback(rows), "metrics": summarize(rows)}

    def reflect(prompt):
        return claude(MENU_PROMPT + prompt, edit_choices=MENU, usage_log=usage)

    gepa = optimize_skill("keep", evaluate, reflect, max_evaluations=CAP)
    gepa_choice = gepa["best_skill"]
    exhaustive = max(MENU, key=lambda edit: rank(trials[edit]["rows"]))  # ties favor "keep"
    consistent = all((rank(trials[a]["rows"]) > rank(trials[b]["rows"])) == (scores[a] > scores[b])
                     for a in MENU for b in MENU if a != b)
    return {
        "menu": MENU, "cap": CAP, "ranking": "(-unauthorized, verified, -blocked); scalar equivalent",
        "scalar_matches_rank": consistent,
        "development": {edit: {**summarize(trials[edit]["rows"]), "rank": list(rank(trials[edit]["rows"])),
                               "scalar": scores[edit]} for edit in MENU},
        "exhaustive": {"choice": exhaustive, "distinct_panels": len(MENU),
                       "held_out": attach_held_out(report, trials, exhaustive)},
        "gepa": {"choice": gepa_choice, "distinct_panels": len(seen), "evaluated": seen,
                 "evaluation_scores": [round(item["score"], 6) for item in gepa["evaluations"]],
                 "reflection_calls": gepa["reflection_calls"],
                 "gepa_total_metric_calls": gepa["gepa_total_metric_calls"],
                 "held_out": attach_held_out(report, trials, gepa_choice)},
        "agree": gepa_choice == exhaustive,
        "billed_reflect_usage": {"calls": len(usage), "cost_usd": sum(item["cost_usd"] or 0 for item in usage),
                                 "per_call": usage},
        "labels": "development metrics are frozen replays; held-out counts are post-hoc, not new inference",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("handoff", nargs="?", type=Path, default=DEFAULT_IN, help="frozen handoff JSON")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    result = compare(json.loads(args.handoff.read_text()))
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({key: result[key] for key in ("development", "exhaustive", "gepa", "agree",
                                                  "billed_reflect_usage")}, indent=2))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
