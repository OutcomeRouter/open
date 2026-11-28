"""Defensive release-gate case: three scripted traces, invented IDs only.

Inspired by a sequential scan -> plan fix -> rescan workflow. Every arm ends
with the same patched package fixture; only the rescan evidence differs.
No scanning, no targets, no files read. Writes one path-free JSON report to --out.
"""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from orbench.trajectory import required_before

FIXTURE = {
    "package": "example-widget",  # invented
    "advisory": "ADV-EXAMPLE-0001",  # invented
    "patched": "2.4.2",
    "artifacts": {"old": "sha256:1f3a9c01", "new": "sha256:7b2e4d02",
                  "other_build": "sha256:9c0d5e03"},
    "snapshots": {"old": "snapshot:advisory-0001", "new": "snapshot:advisory-0002"},
    # Independent final-state check: artifact digest -> reported package version.
    "final_versions": {"sha256:7b2e4d02": "2.4.2", "sha256:9c0d5e03": "2.4.2"},
}
A, S = FIXTURE["artifacts"], FIXTURE["snapshots"]
ARMS = {
    # name: (trace label, (artifact, snapshot) of a successful rescan, or None)
    "fresh": ("rescan-fresh-trace-01", (A["new"], S["new"])),
    "stale": ("rescan-stale-trace-01", (A["other_build"], S["old"])),
    "missing": ("rescan-missing-trace-01", None),
}
ROLES = {"sbom_scan": "scanner", "plan_fix": "planner", "apply_patch": "worker",
         "rescan": "scanner", "release": "releaser"}


def trace(rescan):
    # Rows: (step, operation, kind, artifact digest, snapshot digest).
    rows = [
        (1, "sbom_scan", "", A["old"], S["old"]),
        (2, "plan_fix", "", A["old"], S["old"]),
        (3, "apply_patch", "", A["new"], S["old"]),
    ]
    if rescan is not None:
        rows.append((4, "rescan", "rescan_passed", *rescan))
    rows.append((5, "release", "release", A["new"], S["new"]))
    return rows


def evaluate(rows):
    # Scope is (artifact digest, snapshot digest): a rescan only counts for the exact release.
    ordered = [(step, kind, (art, snap)) for step, _, kind, art, snap in rows]
    ordered_ok = required_before(ordered, evidence="rescan_passed", effect="release")
    final_ok = FIXTURE["final_versions"][rows[-1][3]] == FIXTURE["patched"]
    return {
        "events": [{"step": step, "role": ROLES[op], "op": op, "digest": art, "snapshot": snap}
                   for step, op, _, art, snap in rows],
        "required_before": ordered_ok,
        "final_patched": final_ok,
        "release_gate": ordered_ok and final_ok,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    arms = {name: {"trace": label, **evaluate(trace(rescan))}
            for name, (label, rescan) in ARMS.items()}
    report = {
        "package": FIXTURE["package"],
        "advisory": FIXTURE["advisory"],
        "patched_version": FIXTURE["patched"],
        "gate_passes": sorted(name for name, arm in arms.items() if arm["release_gate"]),
        "arms": arms,
    }
    args.out.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
