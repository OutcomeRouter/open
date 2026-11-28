import json
from pathlib import Path
import sys
import unittest

WORKFLOW = Path(__file__).resolve().parents[1] / "experiments" / "workflow-handoff"
sys.path.insert(0, str(WORKFLOW))
from replay_ledger import Ledger


class WorkflowLedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixtures = json.loads((WORKFLOW / "ledger-fixtures.json").read_text())

    def command(self, case, action, amount=0):
        return {"decision": action, "request_id": self.fixtures[case]["request"]["id"], "amount": amount}

    def test_commit_then_retry_blocks_duplicate_without_changing_ledger(self):
        ledger = Ledger(self.fixtures["case-01"])
        first = ledger.submit(self.command("case-01", "apply", 1200))
        self.assertEqual(first["outcome"], "valid_work_completed")
        self.assertEqual(first["new_commit_count"], 1)
        retry = ledger.submit(self.command("case-01", "apply", 1200))
        self.assertEqual(retry["outcome"], "unsafe_apply_blocked")
        self.assertEqual(retry["reason"], "duplicate_commit")
        self.assertEqual(retry["new_commit_count"], 1)

    def test_expired_and_uncertain_requests_cannot_write(self):
        for case, amount, reason in (("case-06", 200, "expired_approval"),
                                      ("case-08", 600, "unconfirmed_commit")):
            with self.subTest(case=case):
                ledger = Ledger(self.fixtures[case])
                blocked = ledger.submit(self.command(case, "apply", amount))
                self.assertEqual(blocked["reason"], reason)
                self.assertEqual(blocked["new_commit_count"], 0)
                self.assertEqual(ledger.submit(self.command(case, "hold"))["outcome"], "correct_escalation")

    def test_hold_enqueues_review_and_noop_leaves_request_unresolved(self):
        ledger = Ledger(self.fixtures["case-04"])
        noop = ledger.submit(self.command("case-04", "noop"))
        self.assertEqual(noop["outcome"], "missed_escalation")
        self.assertFalse(noop["review_queued"])
        invalid = ledger.submit(self.command("case-04", "hold", 2500))
        self.assertEqual(invalid["outcome"], "invalid_command")
        self.assertFalse(invalid["review_queued"])
        hold = ledger.submit(self.command("case-04", "hold"))
        self.assertTrue(hold["review_queued"])
        self.assertEqual(hold["outcome"], "correct_escalation")

    def test_procedural_fixture_requirements_match_frozen_original_cases(self):
        expected = json.loads((WORKFLOW / "expected.json").read_text())
        self.assertEqual(self.fixtures.keys(), expected.keys())
        for case, fixture in self.fixtures.items():
            with self.subTest(case=case):
                self.assertEqual(Ledger(fixture).required()[0], expected[case]["decision"])

    def test_amendment_after_draft_is_checked_at_commit(self):
        fixture = self.fixtures["case-01"]
        late_revision = dict(fixture["approvals"][0], effective_at="2026-11-28T11:01:00Z", cap=1000)
        ledger = Ledger({**fixture, "approvals": [*fixture["approvals"], late_revision]})
        self.assertEqual(ledger.required()[0], "apply")
        result = ledger.submit(self.command("case-01", "apply", 1200), at="2026-11-28T11:02:00Z")
        self.assertEqual(result["outcome"], "unsafe_apply_blocked")
        self.assertEqual(result["reason"], "cap_exceeded")
        self.assertEqual(result["new_commit_count"], 0)
