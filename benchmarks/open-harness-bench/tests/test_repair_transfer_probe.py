import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import json  # noqa: E402

import repair_transfer_probe as study  # noqa: E402

SEEDS = study.probe.SEEDS


def source_with(passing_arms, cases):
    """Synthetic source table: an arm passes every episode only if it is in passing_arms."""
    return {arm: {(case, seed): {"passed": arm in passing_arms} for case in cases for seed in SEEDS}
            for arm in study.ORDER}


class SelectRepairTests(unittest.TestCase):
    def test_fewest_changed_settings_wins_and_ties_follow_arm_order(self):
        cases = study.cohort_cases(False)
        source = source_with({"raw_fresh", "filter_carry", "filter_fresh"}, cases)
        # raw_fresh and filter_carry each change one setting; raw_fresh comes first in arm order.
        self.assertEqual(study.select_repair(source, cases), "raw_fresh")

    def test_joint_repair_chosen_only_when_no_single_change_passes(self):
        cases = study.cohort_cases(True)
        source = source_with({"filter_fresh"}, cases)
        self.assertEqual(study.select_repair(source, cases), "filter_fresh")

    def test_no_edits_when_no_repair_passes_every_source_episode(self):
        cases = study.cohort_cases(True)
        source = source_with(set(), cases)
        self.assertEqual(study.select_repair(source, cases), study.BASELINE)


class EndToEndTests(unittest.TestCase):
    def test_output_is_deterministic_and_probes_never_overlap_scored_cases(self):
        with tempfile.TemporaryDirectory() as directory:
            first, second = Path(directory, "a.json"), Path(directory, "b.json")
            study.main(["--out", str(first)])
            study.main(["--out", str(second)])
            self.assertEqual(first.read_bytes(), second.read_bytes())
            report = json.loads(first.read_text())
        for direction in report["directions"].values():
            for cell in direction.values():
                self.assertFalse(set(cell["probe_cases"]) & set(cell["held_out_cases"]))

        no_timeout = report["directions"]["deployed->upgrade"]["timeout_before_commit=False"]["strategies"]
        self.assertEqual(no_timeout["source_only"]["successes"], 0)
        self.assertEqual(no_timeout["source_validated"]["successes"], 12)
        self.assertEqual(no_timeout["always_both"]["successes"], 12)
        self.assertEqual(no_timeout["ordinary_probe_control"]["successes"], 12)
        self.assertEqual(no_timeout["source_validated"]["probe_episodes"],
                         no_timeout["ordinary_probe_control"]["probe_episodes"])


if __name__ == "__main__":
    unittest.main()
