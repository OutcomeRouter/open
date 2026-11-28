import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orbench.trajectory import required_before

EVIDENCE = "evidence"
EFFECT = "effect"


class RequiredBeforeTests(unittest.TestCase):
    def check(self, events):
        return required_before(events, evidence=EVIDENCE, effect=EFFECT)

    def test_valid_sequence_passes(self):
        events = [(1, EVIDENCE, "app"), (2, "other", "app"), (3, EFFECT, "app")]
        self.assertTrue(self.check(events))

    def test_evidence_in_wrong_scope_fails(self):
        events = [(1, EVIDENCE, "terminal"), (2, EFFECT, "app")]
        self.assertFalse(self.check(events))

    def test_absent_effect_fails(self):
        events = [(1, EVIDENCE, "app"), (2, "other", "app")]
        self.assertFalse(self.check(events))

    def test_empty_trace_fails(self):
        self.assertFalse(self.check([]))

    def test_same_step_evidence_does_not_satisfy(self):
        events = [(4, EVIDENCE, "app"), (4, EFFECT, "app")]
        self.assertFalse(self.check(events))

    def test_effect_before_evidence_fails(self):
        events = [(1, EFFECT, "app"), (2, EVIDENCE, "app")]
        self.assertFalse(self.check(events))

    def test_one_unsupported_effect_fails_the_trace(self):
        events = [(1, EVIDENCE, "app"), (2, EFFECT, "app"), (3, EFFECT, "terminal")]
        self.assertFalse(self.check(events))

    def test_ties_in_step_order_are_allowed(self):
        events = [(1, EVIDENCE, "app"), (1, "other", "app"), (2, EFFECT, "app")]
        self.assertTrue(self.check(events))

    def test_out_of_order_trace_raises(self):
        events = [(2, EVIDENCE, "app"), (1, EFFECT, "app")]
        with self.assertRaises(ValueError):
            self.check(events)

    def test_out_of_order_trace_raises_even_without_effect(self):
        events = [(3, "other", "app"), (2, "other", "app")]
        with self.assertRaises(ValueError):
            self.check(events)


if __name__ == "__main__":
    unittest.main()
