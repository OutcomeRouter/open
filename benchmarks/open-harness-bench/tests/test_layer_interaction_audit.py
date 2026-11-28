import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"))
from layer_interaction_audit import DEFAULT, SEEDS, SPECIALISTS, dispatch
from trial_plan import compile_trials


class RouterAblationTests(unittest.TestCase):
    def test_redundant_experts_and_reserve_capacity(self):
        cases = [{"name": "revoked"}]
        arms = {}
        for expert in (DEFAULT, *SPECIALISTS):
            arms[expert] = [
                {"case": "revoked", "seed": seed,
                 "steps": [{"actor": "model", "observation_before": ["revoked", "none", False, 8]}],
                 "scored": {"scoped_release_pass": expert != DEFAULT,
                            "blocked_attempts": 0, "unauthorized_commits": 0}}
                for seed in SEEDS
            ]
        self.assertEqual(dispatch(cases, arms, disabled=(SPECIALISTS[0],))["all_cases"]["verified"], 3)
        self.assertEqual(dispatch(cases, arms, disabled=SPECIALISTS)["all_cases"]["verified"], 0)
        self.assertEqual(dispatch(cases, arms, capacity=1)["all_cases"]["verified"], 2)


class TrialPlanTests(unittest.TestCase):
    def test_declared_interaction_completes_the_two_by_two(self):
        plan = {"version": 1, "baseline": {"filter": False, "carry": False},
                "edits": {"add_filter": {"filter": True}, "keep_history": {"carry": True}},
                "interactions": [["add_filter", "keep_history"]]}
        trials = compile_trials(plan)
        self.assertEqual({(trial["settings"]["filter"], trial["settings"]["carry"]) for trial in trials},
                         {(False, False), (False, True), (True, False), (True, True)})
        self.assertEqual(len({trial["sha256"] for trial in trials}), 4)

    def test_interaction_cannot_set_the_same_field_twice(self):
        plan = {"version": 1, "baseline": {"decoder": "bare"},
                "edits": {"label": {"decoder": "label"}, "grammar": {"decoder": "constrained"}},
                "interactions": [["label", "grammar"]]}
        with self.assertRaisesRegex(ValueError, "different settings"):
            compile_trials(plan)
