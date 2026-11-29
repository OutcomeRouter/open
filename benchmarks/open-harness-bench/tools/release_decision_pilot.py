"""Build a retrospective release-decision pilot from two archived workflows.

The exchange split reserves the two lost-acknowledgement scenarios after successful
submission. The AcmeCorp split is the simulator's recorded development and holdout.
These are already visible outcomes used to exercise the study protocol.
"""

import argparse
from hashlib import sha256
import json
from pathlib import Path

from release_decision_study import canonical_bytes, sha256_hex, validate_study

RESULTS = Path(__file__).resolve().parents[1] / "results"


def index(rows, case_key, verdict):
    indexed = {}
    for row in rows:
        key = case_key(row)
        if key in indexed:
            raise ValueError(f"Duplicate source case {key}")
        indexed[key] = verdict(row)
    return indexed


def incident(name, workflow, baseline, candidate):
    if baseline.keys() != candidate.keys():
        raise ValueError(f"{name} has unmatched case inputs")
    return {
        "id": name, "workflow": workflow,
        "cases": [{"id": key, "baseline": baseline[key], "candidate": candidate[key]} for key in sorted(baseline)],
    }


def exchange_incidents(report):
    def outcomes(name, reserved):
        rows = (row for row in report["episodes"] if row["arm"] == name
                and (row["case"] in {"timeout_after", "delayed_timeout_after"}) == reserved)
        return index(rows, lambda row: f"{row['case']}:{row['seed']}",
                     lambda row: row["scored"]["scoped_release_pass"])

    return [incident("exchange-bind-receipt-skill", "exchange", outcomes("new_off", reserved),
                     outcomes("new_on", reserved)) for reserved in (False, True)]


def acme_incidents(report):
    def outcomes(name, panel):
        rows = report["variants"][name][panel]["cases"]
        return index(rows, lambda row: f"{row['schedule']}:{row['edit']}:{row['cost']}",
                     lambda row: row["verdict"] == "correct")

    return [[
        incident("acme-check-at-handoff", "acmecorp", outcomes("current_rule", panel),
                 outcomes("recheck_at_handoff", panel)),
        incident("acme-check-at-apply", "acmecorp", outcomes("recheck_at_handoff", panel),
                 outcomes("current_rule", panel)),
    ] for panel in ("development", "holdout")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    sources = dict.fromkeys(("model-skill-ablation-constrained.json", "acmecorp-release-review.json"))
    archives = {}
    for name in sources:
        raw = (RESULTS / name).read_bytes()
        sources[name] = sha256(raw).hexdigest()
        archives[name] = json.loads(raw)

    exchange = exchange_incidents(archives["model-skill-ablation-constrained.json"])
    acme = acme_incidents(archives["acmecorp-release-review.json"])
    files = {f"{name}.json": {"schema_version": 1, "incidents": [exchange[i], *acme[i]]}
             for i, name in enumerate(("development", "holdout"))}
    held = validate_study(files["holdout.json"], "holdout")
    files["completion-oracle.json"] = {
        "schema_version": 1, "heldout_canonical_sha256": sha256_hex(canonical_bytes(held)),
        "decisions": {
            row["id"]: ("ship" if sum(c["candidate"] for c in row["cases"]) >=
                        sum(c["baseline"] for c in row["cases"]) else "block")
            for row in held["incidents"]
        },
    }
    files["sources.json"] = {"scope": "retrospective smoke test on previously seen evidence", "sha256": sources}
    for name, data in files.items():
        (args.out / name).write_text(json.dumps(data, indent=2) + "\n")


if __name__ == "__main__":
    main()
