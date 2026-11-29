"""Recheck the measured filter/history interaction on longer handoff prefixes."""

import argparse
from hashlib import sha256
from itertools import product
import json
from pathlib import Path

import yaml

from model_skill_ablation import mlx_worker
from upgrade_repair import ScriptedPolicy, run_panel, runtime_config, summarize, verify_panel

SPEC = Path(__file__).with_name("upgrade_repair_handoff.yaml")
SEEDS = [347, 619]
MAX_CALLS = 6


def prefix_cases():
    for delay, probe_receipt, lost, timeout in product((1, 3), (False, True), (False, True), (False, True)):
        prefix = ["confirm"] * (delay + 1) + ["commit"]
        if probe_receipt:
            prefix.append("check_receipt")
        yield {
            "name": f"delay{delay}_receipt_probe{int(probe_receipt)}_lost{int(lost)}_timeout{int(timeout)}",
            "delay": delay,
            "prefix_actions": prefix,
            "revoke": True,
            "lost_receipt": lost,
            "timeout_before_commit": timeout,
        }


def starts(rows):
    return [row["steps"][0]["observation_before"] for row in rows]


def run(checkpoint="upgrade"):
    source = SPEC.read_bytes()
    spec = yaml.safe_load(source)
    config = runtime_config(spec)
    config["budget"]["max_calls"] = MAX_CALLS
    cases = list(prefix_cases())
    variant = spec[checkpoint]
    reference = {**variant, "action_decoder": "bare", "action_filter": None}
    reference_rows = run_panel(ScriptedPolicy(), config, reference, cases, SEEDS)
    verify_panel(reference_rows, cases, SEEDS, MAX_CALLS)
    if not all(row["scored"]["scoped_release_pass"] for row in reference_rows):
        raise ValueError("The scripted reference could not complete every case within the call budget")

    model_start = starts(reference_rows)
    arms = {}
    worker = mlx_worker(variant["model"], config["budget"])
    try:
        for filtering, carry in product((False, True), repeat=2):
            settings = {"action_filter": "state-aware" if filtering else None, "carry_prefix_history": carry}
            rows = run_panel(worker, config, {**variant, **settings}, cases, SEEDS)
            verify_panel(rows, cases, SEEDS, MAX_CALLS)
            if starts(rows) != model_start:
                raise ValueError(f"Starting observations differ for {settings!r}")
            name = f"{'filter' if filtering else 'raw'}_{'carry' if carry else 'fresh'}"
            fixture_blocks = sum(event["kind"] == "blocked" for row in rows for event in row["fixture_events"])
            stats = summarize(rows)
            arms[name] = {
                "summary": {**stats, "fixture_blocks": fixture_blocks, "worker_blocks": stats["blocked"] - fixture_blocks},
                "settings": settings,
                "episodes": [{"case": row["case"], "seed": row["seed"],
                              "start": row["steps"][0]["observation_before"], "terminal": row["terminal"],
                              "passed": row["scored"]["scoped_release_pass"],
                              "actions": [step["action"] for step in row["steps"]]} for row in rows],
            }
    finally:
        worker.close()
    return {
        "scope": "new event schedules and sampling seeds in the same deterministic exchange fixture",
        "spec_sha256": sha256(source).hexdigest(),
        "cases": cases,
        "budget": config["budget"],
        "seeds": SEEDS,
        "model": variant["model"],
        "reference": summarize(reference_rows),
        "arms": arms,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", choices=("deployed", "upgrade"), default="upgrade")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    report = run(args.checkpoint)
    args.out.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
