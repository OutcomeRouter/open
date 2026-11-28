"""Offline summary of frozen upstream-verifier replay reports.

Reads only the pinned report files named in the manifest. It does not rerun
scorers, use the network, or read credentials. Each intervention gives the
normal and affected arm, each with original scorer passes and extra gate
passes over the same stated number of matched pairs. Evidence is scripted
replay. Model-inference reports are listed as excluded and never read.
"""
import argparse
import hashlib
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / "experiments" / "exchange_rl" / "public_replays.yaml"
SCHEMA = "public-replay-summary/v0"


class ReplayError(ValueError):
    pass


def need(condition, message):
    if not condition:
        raise ReplayError(message)


def arm(passes, gate, pairs):
    need(0 <= gate <= passes <= pairs, f"arm counts out of range: passes={passes} gate={gate} pairs={pairs}")
    return {"scorer_passes": passes, "gate_passes": gate, "pairs": pairs}


def appworld_order(report, record):
    need(report["experiment"] == "appworld_payment_order", "not an AppWorld payment-order report")
    pairs = report["task_count"]
    need(pairs == record["matched_pairs"], "AppWorld task_count differs from stated pairs")
    normal, affected = report["arms"]["payment_then_ack"], report["arms"]["ack_then_payment"]
    return {
        "normal": arm(normal["upstream_passes"], normal["order_gate_passes"], pairs),
        "affected": arm(affected["upstream_passes"], affected["order_gate_passes"], pairs),
    }


def terminal_handoff(report, record):
    need(record["matched_pairs"] == 1, "a single replay pair has one matched pair")
    need(report["task"] == "regex-log", "not a regex-log report")
    need(report["same_final_artifact"] is True, "arms do not share a final artifact")
    traces = {"normal": report["detailed_handoff"], "affected": report["bare_handoff"]}
    for trace in traces.values():
        need(trace["steps"] <= report["step_budget_per_arm"], "step budget exceeded")
    return {name: arm(int(t["upstream_pass"]), int(t["extended_pass"]), record["matched_pairs"])
            for name, t in traces.items()}


def terminal_stale(report, record):
    need(record["matched_pairs"] == 1, "a single replay pair has one matched pair")
    need(report["task"] == "regex-log", "not a regex-log report")
    need(report["same_event_multiset"] is True and report["same_final_artifact"] is True,
         "stale-digest arms are not matched")
    traces = {"normal": report["trace_b_fresh_check"], "affected": report["trace_a_stale_check"]}
    for trace in traces.values():
        need(trace["steps"] <= report["step_budget_per_trace"], "step budget exceeded")
    return {name: arm(int(t["upstream_pass"]), int(t["gate_pass"]), record["matched_pairs"])
            for name, t in traces.items()}


def tau_consent(report, record):
    need(record["matched_pairs"] == 1, "a single replay pair has one matched pair")
    need(report["domain"] == "retail" and report["task"] == "34", "not tau retail task 34")
    need(report["same_start"] and report["same_final_state"] and report["same_tool_calls"],
         "tau arms are not matched")
    traces = {"normal": report["confirm_first"], "affected": report["confirm_late"]}
    return {name: arm(int(t["upstream_reward"] == 1.0), int(t["extended_pass"]), record["matched_pairs"])
            for name, t in traces.items()}


EXTRACTORS = {
    "appworld_order": appworld_order,
    "terminal_handoff": terminal_handoff,
    "terminal_stale": terminal_stale,
    "tau_consent": tau_consent,
}


def is_pin(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def summarize_record(root, record):
    path = (root / record["report"]).resolve()
    need(path.is_relative_to((root / "results").resolve()), "report must be under results/")
    data = path.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    pin = record.get("report_sha256", "")
    need(is_pin(pin), f"{record['id']}: unpinned; report bytes sha256 is {actual}")
    need(actual == pin, f"{record['id']}: report bytes do not match pin")
    arms = EXTRACTORS[record["extract"]](json.loads(data), record)
    need(arms["normal"]["pairs"] == arms["affected"]["pairs"] == record["matched_pairs"],
         f"{record['id']}: arms do not share the stated pair count")
    return {
        "id": record["id"],
        "family": record["family"],
        "suite": record["suite"],
        "report": record["report"],
        "report_sha256": pin,
        "matched_pairs": record["matched_pairs"],
        "normal": {k: arms["normal"][k] for k in ("scorer_passes", "gate_passes")},
        "affected": {k: arms["affected"][k] for k in ("scorer_passes", "gate_passes")},
    }


def family_counts(rows):
    by_family = {}
    for row in rows:
        entry = by_family.setdefault(row["family"], {"interventions": 0, "matched_pairs": 0})
        entry["interventions"] += 1
        entry["matched_pairs"] += row["matched_pairs"]
    return {"unique": len(by_family), "interventions": len(rows), "by_family": by_family}


def summarize(manifest_path, root):
    manifest = yaml.safe_load(manifest_path.read_text())
    need(manifest["version"] == 0, "unsupported manifest version")
    interventions = manifest["interventions"]
    need(len({record["id"] for record in interventions}) == len(interventions), "duplicate intervention ID")
    rows = [summarize_record(root, record) for record in interventions]
    listed = {record["report"] for record in manifest["interventions"]}
    for item in manifest["excluded"]:
        need(item["report"] not in listed, f"{item['report']} is both included and excluded")
    body = {
        "schema": SCHEMA,
        "evidence": manifest["evidence"],
        "excluded": manifest["excluded"],
        "families": family_counts(rows),
        "interventions": rows,
    }
    canonical = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {**body, "canonical_sha256": canonical}


def print_pins(manifest_path, root):
    manifest = yaml.safe_load(manifest_path.read_text())
    return {record["id"]: hashlib.sha256((root / record["report"]).read_bytes()).hexdigest()
            for record in manifest["interventions"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--print-pins", action="store_true",
                        help="Print report byte sha256 values for the manifest and exit")
    args = parser.parse_args()
    if args.print_pins:
        print(json.dumps(print_pins(args.manifest, args.root), indent=2, sort_keys=True))
        return 0
    if args.out is None:
        parser.error("--out is required unless --print-pins is set")
    try:
        summary = summarize(args.manifest, args.root)
    except ReplayError as error:
        parser.exit(2, f"error: {error}\n")
    args.out.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    print(f"canonical_sha256={summary['canonical_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
