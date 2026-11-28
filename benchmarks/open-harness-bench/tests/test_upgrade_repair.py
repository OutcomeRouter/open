import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"))
from upgrade_repair import release_decision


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
