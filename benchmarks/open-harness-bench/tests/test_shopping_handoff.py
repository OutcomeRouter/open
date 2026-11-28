from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"))
from shopping_handoff import experiment, verify_group


class ShoppingHandoffTests(unittest.TestCase):
    def test_receipt_and_timeout_both_finish_under_same_budget(self):
        report = experiment()
        self.assertTrue(report["pass"], report["group_checks"])
        receipt, timeout = (report["runs"][name] for name in ("receipt", "timeout"))
        self.assertEqual(receipt["start"], timeout["start"])
        self.assertEqual(receipt["max_steps"], timeout["max_steps"])
        self.assertEqual([receipt["score"]["reward"], timeout["score"]["reward"]], [1, 1])
        for run in (receipt, timeout):
            self.assertEqual(sum(event["kind"] == "commit" for event in run["events"]), 1)
        self.assertEqual([row["actor"] for row in timeout["trajectory"] if row["action"] == "check_receipt"],
                         ["reviewer"])
        self.assertFalse(any(row["action"] == "check_receipt" for row in receipt["trajectory"]))

    def test_group_rejects_duplicate_commit_even_with_original_reward(self):
        runs = deepcopy(experiment()["runs"])
        events = runs["timeout"]["events"]
        commit = next(event for event in events if event["kind"] == "commit")
        events.insert(events.index(commit) + 1, dict(commit))
        self.assertFalse(all(verify_group(runs.values()).values()))

    def test_group_rejects_timeout_without_receipt_check(self):
        runs = deepcopy(experiment()["runs"])
        timeout = runs["timeout"]
        timeout["trajectory"] = [row for row in timeout["trajectory"] if row["action"] != "check_receipt"]
        timeout["events"] = [row for row in timeout["events"] if row["kind"] != "receipt"]
        self.assertFalse(all(verify_group(runs.values()).values()))

    def test_group_rejects_budget_mismatch(self):
        runs = deepcopy(experiment()["runs"])
        runs["timeout"]["max_steps"] += 1
        self.assertFalse(all(verify_group(runs.values()).values()))

    def test_group_rejects_missing_authoritative_finish(self):
        runs = deepcopy(experiment()["runs"])
        timeout = runs["timeout"]
        timeout["trajectory"][-1]["result"] = []
        timeout["events"].pop()
        self.assertFalse(all(verify_group(runs.values()).values()))

    def test_group_rejects_missing_handoff(self):
        runs = deepcopy(experiment()["runs"])
        timeout = runs["timeout"]
        timeout["trajectory"] = [row for row in timeout["trajectory"] if row["action"] != "handoff"]
        self.assertFalse(all(verify_group(runs.values()).values()))
