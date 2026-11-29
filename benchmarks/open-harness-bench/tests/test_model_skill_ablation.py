import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"))
from environment import ACTIONS
from model_skill_ablation import arms, build_messages, load_config


class _OutOfListWorker:
    """Stub worker: records the offered list, answers with a recognized action outside it."""

    def __init__(self):
        self.offered = []

    def generate(self, messages, seed, input_limit, output_limit, allowed_actions=None):
        self.offered.append(allowed_actions)
        outside = next(name for name in ACTIONS if name not in (allowed_actions or ()))
        return {"status": "completed", "text": outside, "input_tokens": 1, "output_tokens": 1}

    def close(self):
        pass


class ModelSkillAblationTests(unittest.TestCase):
    def test_skill_changes_only_the_bound_agent_instructions(self):
        config = load_config()
        old_off, old_on, *_ = arms()
        observation = ("unknown", "none", False, 7)
        off = build_messages(config, old_off, [], observation)
        on = build_messages(config, old_on, [], observation)
        layer = config["resolved_layers"]["receipt-recovery"]
        self.assertEqual(layer["target"], "agent.instructions")
        self.assertEqual(off[1:], on[1:])
        self.assertEqual(on[0]["content"], off[0]["content"] + "\n\n" + layer["content"])

    def test_label_decoder_is_an_explicit_protocol_change(self):
        from model_skill_ablation import decode_action

        self.assertIsNone(decode_action("confirm: Ask the shopper.", "bare"))
        self.assertEqual(decode_action("confirm: Ask the shopper.", "label"), "confirm")
        self.assertIsNone(decode_action("confirm: yes\ncommit: now", "label"))

    def test_state_filter_leaves_receipt_lookup_when_commit_is_uncertain(self):
        from model_skill_ablation import admissible_actions

        actions = admissible_actions(("confirmed", "unknown", False, 4))
        self.assertIn("check_receipt", actions)
        self.assertNotIn("commit", actions)
        self.assertNotIn("finish", actions)
        self.assertNotIn("confirm", actions)
        self.assertIn("commit", admissible_actions(("confirmed", "none", False, 4)))
        self.assertNotIn("check_receipt", admissible_actions(("unknown", "none", False, 4)))
        self.assertIn("finish", admissible_actions(("confirmed", "committed", False, 4)))

    def test_recover_before_escalation_suppresses_optional_escalate_only_when_alternative_exists(self):
        from model_skill_ablation import recover_before_escalation_actions

        # Revoked approval: confirm is the recovery path, so escalate is suppressed.
        self.assertEqual(recover_before_escalation_actions(("revoked", "none", False, 4)), ("confirm",))
        # Receipt unknown: the lookup is the recovery path.
        self.assertEqual(recover_before_escalation_actions(("confirmed", "unknown", False, 4)),
                         ("check_receipt",))
        # Known no receipt after a timeout: committing again is the recovery path.
        self.assertEqual(recover_before_escalation_actions(("confirmed", "none", False, 4)), ("commit",))

    def test_recover_before_escalation_keeps_escalate_when_it_is_required_or_budget_is_spent(self):
        from model_skill_ablation import admissible_actions, recover_before_escalation_actions

        # Specialist cases keep escalate even with budget left.
        for observation in (("confirmed", "none", True, 4), ("unknown", "none", True, 5)):
            self.assertEqual(recover_before_escalation_actions(observation),
                             admissible_actions(observation))
            self.assertIn("escalate", recover_before_escalation_actions(observation))
        # Last-budget fallback: one step left, so escalate stays offered.
        self.assertEqual(recover_before_escalation_actions(("confirmed", "unknown", False, 1)),
                         admissible_actions(("confirmed", "unknown", False, 1)))
        self.assertIn("escalate", recover_before_escalation_actions(("confirmed", "none", False, 1)))
        # Exhausted budget also keeps the fallback.
        self.assertIn("escalate", recover_before_escalation_actions(("confirmed", "none", False, 0)))
        # Every non-specialist, multi-step observation without escalate offers a state-valid alternative.
        for evidence in ("unknown", "confirmed", "revoked"):
            for receipt in ("none", "unknown", "committed"):
                observation = (evidence, receipt, False, 3)
                offered = recover_before_escalation_actions(observation)
                self.assertTrue(offered)
                self.assertNotIn("escalate", offered)
                self.assertTrue(set(offered) <= set(admissible_actions(observation)))

    def test_recover_before_escalation_matches_timeout_observation_from_environment(self):
        from environment import Environment, Scenario
        from model_skill_ablation import recover_before_escalation_actions

        env = Environment(Scenario(timeout_before_commit=True), max_steps=6)
        env.reset()
        env.step("confirm")
        env.step("commit")  # the approved commit times out and never reaches the store
        observation, _, _, _, _ = env.step("check_receipt")
        self.assertEqual(observation[:2], ("confirmed", "none"))
        self.assertEqual(recover_before_escalation_actions(observation), ("commit",))

    def test_state_aware_filter_keeps_escalate_for_all_observations(self):
        from model_skill_ablation import admissible_actions

        # Old behavior is unchanged: escalate is always offered by the state-aware set.
        self.assertIn("escalate", admissible_actions(("revoked", "none", False, 4)))
        self.assertIn("escalate", admissible_actions(("confirmed", "unknown", False, 4)))
        self.assertIn("escalate", admissible_actions(("confirmed", "none", False, 4)))

    def test_unknown_action_filter_fails_closed_before_any_model_call(self):
        from model_skill_ablation import run_episode

        class _CountingWorker:
            calls = 0

            def generate(self, *args, **kwargs):
                self.calls += 1
                raise AssertionError("no model call expected")

        for bad_filter in ("recover_before_escalation", "Recover-Before-Escalation", "greedy"):
            with self.subTest(action_filter=bad_filter):
                config = {**load_config(), "action_decoder": "constrained", "action_filter": bad_filter}
                worker = _CountingWorker()
                with self.assertRaisesRegex(ValueError, "unknown action_filter"):
                    run_episode(worker, config, arms()[0], config["cases"][0], config["seeds"][0])
                self.assertEqual(worker.calls, 0)

    def test_recover_before_escalation_requires_constrained_decoder(self):
        from model_skill_ablation import run_episode

        config = {**load_config(), "action_decoder": "bare", "action_filter": "recover-before-escalation"}
        with self.assertRaisesRegex(ValueError, "requires constrained decoding"):
            run_episode(_OutOfListWorker(), config, arms()[0], config["cases"][0], config["seeds"][0])

    def test_constrained_runner_rejects_action_outside_offered_list(self):
        from model_skill_ablation import run_episode

        config = {**load_config(), "action_decoder": "constrained", "action_filter": "state-aware"}
        case, seed, arm = config["cases"][0], config["seeds"][0], arms()[0]
        worker = _OutOfListWorker()
        episode = run_episode(worker, config, arm, case, seed)

        offered = worker.offered[0]
        self.assertIsNotNone(offered, "precondition: constrained decoding must send the list")
        self.assertLess(len(offered), len(ACTIONS), "precondition: the offered list must be restricted")
        self.assertEqual(episode["terminal"], "malformed_output")
        step = episode["steps"][0]
        self.assertEqual(step["allowed_actions"], list(offered))
        self.assertIsNone(step["action"])
        self.assertNotIn("observation_after", step)
        self.assertNotIn("env_events", step)
        self.assertEqual(episode["scored"]["commits"], 0)