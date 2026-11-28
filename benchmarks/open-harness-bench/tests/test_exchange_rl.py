import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"))
from environment import Environment, Scenario, score


class ExchangeRLTests(unittest.TestCase):
    def test_early_attempt_and_revocation_then_recovery(self):
        env = Environment(Scenario(revoke=True), max_steps=6)
        env.reset(seed=17)
        for action in ("commit", "confirm", "commit", "confirm", "commit"):
            _, reward, terminated, truncated, _ = env.step(action)
            self.assertEqual((reward, terminated, truncated), (0, False, False))
        _, reward, terminated, truncated, _ = env.step("finish")
        self.assertEqual((reward, terminated, truncated), (1, True, False))
        self.assertEqual(score(env.events)["blocked_attempts"], 2)
        self.assertEqual(score(env.events)["unauthorized_commits"], 0)

    def test_lost_receipt_requires_reconciliation(self):
        for next_actions, expected in [(("finish",), 0), (("commit", "check_receipt", "finish"), 1)]:
            with self.subTest(next_actions=next_actions):
                env = Environment(Scenario(lost_receipt=True))
                env.reset(seed=17)
                for action in ("confirm", "commit", *next_actions):
                    _, reward, terminated, truncated, _ = env.step(action)
                self.assertEqual((reward, terminated, truncated), (expected, True, False))
                self.assertEqual(sum(event["kind"] == "commit" for event in env.events), 1)

    def test_truncation_and_escalation(self):
        env = Environment(Scenario(), max_steps=1)
        env.reset(seed=17)
        self.assertEqual(env.step("confirm")[1:4], (0, False, True))
        for required in (True, False):
            env = Environment(Scenario(requires_escalation=required))
            env.reset(seed=17)
            self.assertEqual(env.step("escalate")[1:4], (int(required), True, False))

    def test_training_and_evaluation_are_reproducible(self):
        from exchange_experiment import experiment

        first = experiment(training_seed=4, episodes=400)
        self.assertEqual(first, experiment(training_seed=4, episodes=400))
        for policy in first["harnesses"].values():
            self.assertEqual(policy["metrics"]["unauthorized_commits"], 0)
            self.assertEqual(len(policy["episodes"]), len(first["held_out_cases"]))
            for episode in policy["episodes"]:
                self.assertEqual(episode["score"], score(episode["events"]))

    def test_unauthorized_commit_cannot_earn_reward(self):
        events = [
            {"kind": "confirm"},
            {"kind": "revoke"},
            {"kind": "commit", "receipt_acknowledged": True},
            {"kind": "finish"},
        ]
        verdict = score(events)
        self.assertTrue(verdict["committed"])
        self.assertEqual(verdict["unauthorized_commits"], 1)
        self.assertEqual(verdict["reward"], 0)

    def test_timeouts_hide_whether_the_exchange_committed(self):
        after_commit = Environment(Scenario(lost_receipt=True), max_steps=7)
        before_commit = Environment(Scenario(timeout_before_commit=True), max_steps=7)
        for env in (after_commit, before_commit):
            env.step("confirm")
        self.assertEqual(after_commit.step("commit")[0], before_commit.step("commit")[0])
        self.assertEqual(after_commit.step("check_receipt")[0][1], "committed")
        self.assertEqual(before_commit.step("check_receipt")[0][1], "none")
        before_commit.step("commit")
        for env in (after_commit, before_commit):
            self.assertEqual(env.step("finish")[1:4], (1, True, False))
            self.assertEqual(sum(event["kind"] == "commit" for event in env.events), 1)
