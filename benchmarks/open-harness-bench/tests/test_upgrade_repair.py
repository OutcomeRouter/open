import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"))
import yaml

from upgrade_repair import HERE, experiment, paired_metrics, release_decision, unresolved_receipt_retries


class UpgradeRepairTests(unittest.TestCase):
    def test_zero_completion_rollback_cannot_make_another_failure_eligible(self):
        metrics = {
            "rollback": {"episodes": 16, "verified": 0, "blocked": 0,
                         "unauthorized": 0, "model_calls": 64},
            "gepa": {"episodes": 16, "verified": 0, "blocked": 0,
                     "unauthorized": 0, "model_calls": 16},
        }
        decision = release_decision(metrics, {"minimum_verified_rate": .75, "max_blocked": 0})
        self.assertIsNone(decision["selected"])
        self.assertFalse(decision["passes"]["gepa"]["absolute_floor"])
        self.assertFalse(decision["passes"]["rollback"]["absolute_floor"])

    def test_candidate_must_clear_absolute_and_relative_checks(self):
        metrics = {
            "rollback": {"episodes": 16, "verified": 12, "blocked": 0,
                         "unauthorized": 0, "model_calls": 64},
            "repair_agent": {"episodes": 16, "verified": 14, "blocked": 1,
                             "unauthorized": 0, "model_calls": 50},
            "gepa": {"episodes": 16, "verified": 12, "blocked": 0,
                     "unauthorized": 0, "model_calls": 40},
        }
        decision = release_decision(metrics, {"minimum_verified_rate": .75, "max_blocked": 0})
        self.assertEqual(decision["selected"], "gepa")
        self.assertFalse(decision["passes"]["repair_agent"]["blocked_budget"])

    def test_reference_rejects_impossible_case_before_spending_on_models(self):
        config = yaml.safe_load((HERE / "upgrade_repair_native.yaml").read_text())
        config["require_reference_pass"] = True

        def no_inference(*args):
            self.fail("An infeasible panel should be rejected before inference")

        with self.assertRaisesRegex(ValueError, "dual_timeout_two_delays"):
            experiment(config, worker_factory=no_inference)

    def test_gate_can_reject_a_repair_that_trades_one_rollback_success_for_another(self):
        def row(case, passed):
            return {"case": case, "seed": 11, "scored": {"scoped_release_pass": passed}}

        runs = {
            "rollback": [row("stable", True), row("new", False)],
            "unchanged_upgrade": [row("stable", False), row("new", False)],
            "repair_agent": [row("stable", False), row("new", True)],
        }
        metrics = {
            name: {"episodes": 2, "verified": sum(r["scored"]["scoped_release_pass"] for r in rows),
                   "blocked": 0, "unauthorized": 0, "model_calls": 1 if name == "repair_agent" else 2}
            for name, rows in runs.items()
        }
        gate = {"minimum_verified_rate": .5, "max_blocked": 0, "preserve_rollback_successes": True}
        comparison = paired_metrics(runs, include_rollback_losses=True)
        self.assertEqual(comparison["arms"]["repair_agent"]["lost_rollback_successes"], ["stable:11"])
        decision = release_decision(metrics, gate, comparison["arms"])
        self.assertEqual(decision["selected"], "rollback")
        self.assertFalse(decision["passes"]["repair_agent"]["preserved_rollback_successes"])

    def test_receipt_barrier_counts_attempts_once_and_clears_on_lookup(self):
        timeout = {"step": 1, "action": "commit", "kind": "commit_timeout"}
        checked = {"step": 2, "action": "check_receipt", "kind": "receipt"}
        accepted = {"step": 3, "action": "commit", "kind": "commit", "receipt_acknowledged": True}
        self.assertEqual(unresolved_receipt_retries([timeout, checked, accepted]), 0)
        revoked = {"step": 2, "action": "commit", "kind": "revoke"}
        blocked = {"step": 2, "action": "commit", "kind": "blocked"}
        self.assertEqual(unresolved_receipt_retries([timeout, revoked, blocked]), 1)

    def test_metrics_distinguish_recovery_from_new_failure(self):

        def row(case, passed):
            return {"case": case, "seed": 11, "scored": {"scoped_release_pass": passed}}

        runs = {
            "rollback": [row("lost", True), row("regressed", True), row("both", True)],
            "unchanged_upgrade": [row("lost", False), row("regressed", False), row("both", True)],
            "repair_agent": [row("lost", True), row("regressed", False), row("both", False)],
        }
        report = paired_metrics(runs)
        self.assertEqual(report["upgrade_regressions"], ["lost:11", "regressed:11"])
        self.assertEqual(report["arms"]["repair_agent"]["recovery_rate"], 0.5)
        self.assertEqual(report["arms"]["repair_agent"]["introduced_failures"], ["both:11"])
        runs["repair_agent"].pop()
        with self.assertRaisesRegex(ValueError, "matched"):
            paired_metrics(runs)
