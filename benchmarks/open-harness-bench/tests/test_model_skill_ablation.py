import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"))
from model_skill_ablation import arms, build_messages, load_config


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
