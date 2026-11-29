import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"))

import prefix_interaction_probe as probe
from environment import ACTIONS
from exchange_fixture import start_episode
from model_skill_ablation import admissible_actions

RESULTS = Path(__file__).resolve().parents[1] / "results"
ARCHIVES = ("prefix-interaction-probe.json", "prefix-interaction-probe-deployed.json")


class PrefixInteractionReplayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def archive(self, name=ARCHIVES[0]):
        return json.loads((RESULTS / name).read_text())

    def write(self, report):
        path = self.directory / "tampered.json"
        path.write_text(json.dumps(report, indent=2) + "\n")
        return path

    def test_saved_archives_regenerate_byte_identically(self):
        for name in ARCHIVES:
            with self.subTest(archive=name):
                self.assertEqual(probe.replay(RESULTS / name).encode(), (RESULTS / name).read_bytes())

    def test_tampered_verdict_is_rejected(self):
        report = self.archive()
        episode = report["arms"]["filter_carry"]["episodes"][0]
        episode["passed"] = not episode["passed"]
        with self.assertRaisesRegex(ValueError, "does not match its recorded actions"):
            probe.replay(self.write(report))

    def test_recorded_action_outside_offered_filter_is_rejected(self):
        report = self.archive()
        episode = report["arms"]["filter_fresh"]["episodes"][0]
        case = next(case for case in probe.prefix_cases() if case["name"] == episode["case"])
        _, observation = start_episode(case, episode["seed"], probe.MAX_CALLS)
        offered = admissible_actions(observation)
        episode["actions"][0] = next(action for action in ACTIONS if action not in offered)
        with self.assertRaisesRegex(ValueError, "outside the offered filter"):
            probe.replay(self.write(report))

    def test_omitted_episode_is_rejected(self):
        report = self.archive()
        report["arms"]["raw_fresh"]["episodes"].pop()
        with self.assertRaisesRegex(ValueError, "omitted episodes"):
            probe.replay(self.write(report))


if __name__ == "__main__":
    unittest.main()
