import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"))
from environment import Environment, Scenario, score
from exchange_fixture import start_episode


class ExchangeFixtureTests(unittest.TestCase):
    def test_prior_approval_and_commit_populate_observation(self):
        env, observation = start_episode({"prefix_actions": ["confirm"]}, seed=5, max_actions=6)
        self.assertEqual(observation[0], "confirmed")
        self.assertEqual(observation[3], 6)

        env, observation = start_episode({"prefix_actions": ["confirm", "commit"]}, seed=5, max_actions=6)
        self.assertEqual(observation[0], "confirmed")
        self.assertEqual(observation[1], "committed")
        self.assertEqual(observation[3], 6)

    def test_six_action_budget_still_available_after_prefix(self):
        env, observation = start_episode({"prefix_actions": ["confirm", "check_receipt"]}, seed=5, max_actions=6)
        self.assertEqual(observation[3], 6)
        for _ in range(5):
            _, reward, terminated, truncated, _ = env.step("check_receipt")
            self.assertEqual((reward, terminated, truncated), (0, False, False))
        _, _, terminated, truncated, _ = env.step("check_receipt")
        self.assertEqual((terminated, truncated), (False, True))

    def test_prefix_events_captured_and_scored(self):
        case = {"delay": 1, "prefix_actions": ["confirm", "confirm", "commit"]}
        env, _ = start_episode(case, seed=5, max_actions=6)
        self.assertEqual([event["kind"] for event in env.events],
                         ["confirmation_pending", "confirm", "commit"])
        self.assertTrue(score(env.events)["committed"])

        _, reward, terminated, _, _ = env.step("finish")
        self.assertEqual((reward, terminated), (1, True))
        self.assertEqual([event["kind"] for event in env.events][:3],
                         ["confirmation_pending", "confirm", "commit"])

    def test_rejects_terminal_and_malformed_prefix(self):
        bad_prefixes = [
            ["confirm", "finish"],
            ["escalate"],
            ["confirm", "bogus"],
            ["confirm", None],
            "confirm",
            [["confirm"]],
        ]
        for prefix in bad_prefixes:
            with self.subTest(prefix=prefix):
                with self.assertRaises(ValueError):
                    start_episode({"prefix_actions": prefix}, seed=5, max_actions=6)

    def test_rejects_invalid_max_actions(self):
        for max_actions in (0, -1, True, 2.0):
            with self.subTest(max_actions=max_actions):
                with self.assertRaises(ValueError):
                    start_episode({}, seed=5, max_actions=max_actions)

    def test_empty_prefix_matches_plain_environment(self):
        case = {"delay": 1, "lost_receipt": True}
        candidate = ["confirm", "confirm", "commit", "check_receipt", "finish"]

        plain = Environment(Scenario(delay=1, lost_receipt=True), max_steps=6)
        plain_observation, _ = plain.reset(seed=9)
        for action in candidate:
            step = plain.step(action)

        for prefix_case in (case, {**case, "prefix_actions": []}):
            with self.subTest(case=prefix_case):
                env, observation = start_episode(prefix_case, seed=9, max_actions=6)
                self.assertEqual(observation, plain_observation)
                for action in candidate:
                    result = env.step(action)
                self.assertEqual(result[:4], step[:4])
                self.assertEqual(env.events, plain.events)

    def test_prefix_history_records_truthful_observations(self):
        history = []
        env, observation = start_episode({"revoke": True, "prefix_actions": ["confirm", "commit"]},
                                         seed=5, max_actions=8, prefix_history=history)
        self.assertEqual([entry["action"] for entry in history], ["confirm", "commit"])
        self.assertEqual(history[0]["observation"][3], 9)
        self.assertEqual(history[-1]["observation"][3], 8)
        self.assertEqual(history[-1]["observation"][0], "revoked")
        self.assertEqual(history[-1]["observation"], list(observation))


if __name__ == "__main__":
    unittest.main()
