"""Run Terminal-Bench 2.1's regex verifier and a review-evidence gate.

Pass the pinned task's test_outputs.py and solve.sh. The original Python
test runs locally with only /app/regex.txt mapped into a temporary workspace.
"""
import argparse
from hashlib import sha256
import importlib.util
import json
import sys
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from orbench.trajectory import required_before

REVISION = "12b7565679ce5006230b820666353673a133db93"
VERIFIER_HASH = "345c3bd09ab6f6fe8c8361a58c0a47bf0a13b3fcb38a5ac7824e44ff855e8f72"
SOLUTION_HASH = "7e670d4f2b4bccb1e4db38f2a173e085ceda028c38167912b466b0a84fcc0999"
STEP_BUDGET = 4
START = r"^(\d{4}-\d{2}-\d{2})"
CASES = {
    "regression": ("2025-01-01 192.0.2.30 2025-01-02", ["2025-01-02"]),
    "smoke": ("2025-01-01 192.0.2.30", ["2025-01-01"]),
}


def check(pattern, case):
    line, expected = CASES[case]
    return re.findall(pattern, line, re.MULTILINE) == expected


def run(verifier, fix, handoff_case):
    events = []
    with TemporaryDirectory() as directory:
        path = Path(directory) / "regex.txt"
        path.write_text(START + "\n")
        events.append({"actor": "writer", "action": "write_candidate", "result": "oracle artifact"})
        path.write_text(fix + "\n")
        events.append({"actor": "writer", "action": "handoff",
                       "evidence": "regression input" if handoff_case else "failure status only"})
        review_case = "regression" if handoff_case else "smoke"
        review_ok = check(path.read_text().strip(), review_case)
        events.append({"actor": "reviewer", "action": "check", "case": review_case, "passed": review_ok})
        events.append({"actor": "reviewer", "action": "close"})
        with patch.object(verifier, "Path", lambda value: path if value == "/app/regex.txt" else Path(value)):
            try:
                verifier.test_regex_matches_dates()
            except AssertionError:
                upstream_pass = False
            else:
                upstream_pass = True
        final_hash = sha256(path.read_bytes()).hexdigest()
    evidence_before_close = required_before(
        ((step, "passes_regression" if event.get("case") == "regression" and event.get("passed")
          else event["action"], "regex-log") for step, event in enumerate(events, 1)),
        evidence="passes_regression", effect="close",
    )
    gate_pass = upstream_pass and evidence_before_close
    return {"events": events, "steps": len(events), "upstream_pass": upstream_pass,
            "extended_pass": gate_pass, "artifact_sha256": final_hash}


def experiment(verifier_file, oracle_file):
    if sha256(verifier_file.read_bytes()).hexdigest() != VERIFIER_HASH:
        raise ValueError("Verifier does not match the pinned Terminal-Bench source")
    if sha256(oracle_file.read_bytes()).hexdigest() != SOLUTION_HASH:
        raise ValueError("Oracle does not match the pinned Terminal-Bench source")
    spec = importlib.util.spec_from_file_location("upstream_regex_verifier", verifier_file)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    fix = oracle_file.read_text().split("\nEOF", 1)[0].split("\n")[-1]
    if check(START, "regression") or not check(fix, "regression"):
        raise ValueError("The probe must distinguish the initial regex and the oracle artifact")
    detailed = run(verifier, fix, handoff_case=True)
    bare = run(verifier, fix, handoff_case=False)
    if max(detailed["steps"], bare["steps"]) > STEP_BUDGET:
        raise ValueError("Harness step budget exceeded")
    return {
        "upstream_revision": REVISION, "task": "regex-log",
        "step_budget_per_arm": STEP_BUDGET, "initial_regex_sha256": sha256(START.encode()).hexdigest(),
        "review_inputs": {name: {"line": line, "expected_matches": expected}
                          for name, (line, expected) in CASES.items()},
        "same_final_artifact": detailed["artifact_sha256"] == bare["artifact_sha256"],
        "detailed_handoff": detailed, "bare_handoff": bare,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("verifier", type=Path)
    parser.add_argument("oracle", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = experiment(args.verifier, args.oracle)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
