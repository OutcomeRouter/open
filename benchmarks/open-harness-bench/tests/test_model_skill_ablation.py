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