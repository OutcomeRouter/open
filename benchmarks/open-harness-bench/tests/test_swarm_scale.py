"""Scale check for the swarm router: 11,000 configured replicas and 12,000 dispatches.

Run from the repo root:
    python -m unittest tests/test_swarm_scale.py -v
Offline only: it replays saved-style rows built in memory, so no model or MLX worker is needed.
"""
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

EXCHANGE = Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"
sys.path.insert(0, str(EXCHANGE))
from layer_interaction_audit import SEEDS, SWARM_PATH, dispatch, load_swarm, make_scenario

REVOKED = ["revoked", "none", False, 8]
CONFIRMED = ["confirmed", "none", False, 8]
CASE_COUNT = 4000  # x 3 seeds = 12,000 dispatches; every fourth case starts confirmed
REVOKED_SLOTS = 9000
ORDINARY_SLOTS = 3000
DEFAULT_WORKER = "upgrade_filtered_carry"


def write_swarm(folder, spec):
    path = Path(folder) / "swarm.yaml"
    path.write_text(yaml.safe_dump(spec))
    return path


def build_arms(workers):
    """Rows per worker. Specialist workers pass, the default fails, so verified counts show routing."""
    cases = [{"name": f"case_{i}", "observation": CONFIRMED if i % 4 == 0 else REVOKED}
             for i in range(CASE_COUNT)]
    arms = {worker: [
        {"case": case["name"], "seed": seed,
         "steps": [{"actor": "model", "observation_before": case["observation"]}],
         "scored": {"scoped_release_pass": worker != DEFAULT_WORKER,
                    "blocked_attempts": 0, "unauthorized_commits": 0}}
        for case in cases for seed in SEEDS]
        for worker in workers}
    return cases, arms


class SwarmScaleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = yaml.safe_load(SWARM_PATH.read_text())
        # Two independent pools share one worker; sizes add up to 11,000 replicas.
        spec["pools"] = {
            "lead": {"worker": DEFAULT_WORKER, "replicas": 2000},
            "primary": {"worker": "upgrade_filtered_fresh", "replicas": 3000},
            "primary_shadow": {"worker": "upgrade_filtered_fresh", "replicas": 3000},
            "reserve": {"worker": "deployed_filtered_fresh", "replicas": 3000},
        }
        spec["route"] = {"default": "lead", "revoked_specialists": ["primary", "primary_shadow", "reserve"]}
        with tempfile.TemporaryDirectory() as folder:
            cls.swarm = load_swarm(write_swarm(folder, spec))
        cls.cases, cls.arms = build_arms(sorted(cls.swarm.workers))
        cls.replicas = sum(pool["replicas"] for pool in cls.swarm.pools.values())

    def replay(self, lost=None, capacity=None):
        scenario = make_scenario(lost, capacity, swarm=self.swarm)
        return dispatch(self.cases, self.arms, scenario, swarm=self.swarm)

    def test_configured_size_meets_the_bar(self):
        self.assertGreaterEqual(self.replicas, 10_000)
        self.assertEqual(self.swarm.pools["primary"]["worker"], self.swarm.pools["primary_shadow"]["worker"])

    def test_both_available_routes_to_first_specialist(self):
        result = self.replay()
        self.assertEqual(result["all_cases"]["episodes"], CASE_COUNT * len(SEEDS))
        self.assertEqual(result["expert_episodes"], {"primary": REVOKED_SLOTS, "lead": ORDINARY_SLOTS})
        self.assertEqual(result["disabled"], [])
        self.assertEqual(result["all_cases"]["verified"], REVOKED_SLOTS)
        self.assertEqual(result["revoked_cases"]["episodes"], REVOKED_SLOTS)

    def test_partial_outage_keeps_the_pool_routable(self):
        result = self.replay(lost={"primary": 1500, "primary_shadow": 2999, "reserve": 1})
        self.assertEqual(result["expert_episodes"], {"primary": REVOKED_SLOTS, "lead": ORDINARY_SLOTS})
        self.assertEqual(result["disabled"], [])

    def test_full_outage_fails_over_to_the_shadow_pool(self):
        result = self.replay(lost={"primary": 3000})
        self.assertEqual(result["expert_episodes"], {"primary_shadow": REVOKED_SLOTS, "lead": ORDINARY_SLOTS})
        self.assertEqual(result["disabled"], ["primary"])
        self.assertEqual(result["all_cases"]["verified"], REVOKED_SLOTS)

    def test_two_full_outages_reach_the_reserve(self):
        result = self.replay(lost={"primary": 3000, "primary_shadow": 3000})
        self.assertEqual(result["expert_episodes"], {"reserve": REVOKED_SLOTS, "lead": ORDINARY_SLOTS})
        self.assertEqual(result["disabled"], ["primary", "primary_shadow"])

    def test_quota_exhaustion_spills_to_the_default(self):
        result = self.replay(capacity=1000)
        self.assertEqual(result["expert_episodes"],
                         {"primary": 1000, "primary_shadow": 1000, "reserve": 1000, "lead": 9000})
        self.assertEqual(result["specialist_capacity"], 1000)
        self.assertEqual(result["all_cases"]["verified"], 3000)
        self.assertEqual(result["revoked_cases"]["verified"], 3000)
        self.assertEqual(result["revoked_cases"]["episodes"], REVOKED_SLOTS)

    def test_quota_with_outage_uses_remaining_pools(self):
        result = self.replay(lost={"primary": 3000}, capacity=1000)
        self.assertEqual(result["expert_episodes"],
                         {"primary_shadow": 1000, "reserve": 1000, "lead": 10000})
        self.assertEqual(result["all_cases"]["verified"], 2000)

    def test_all_specialists_down_default_services_revoked_cases(self):
        result = self.replay(lost={"primary": 3000, "primary_shadow": 3000, "reserve": 3000})
        self.assertEqual(result["expert_episodes"], {"lead": CASE_COUNT * len(SEEDS)})
        self.assertEqual(result["disabled"], ["primary", "primary_shadow", "reserve"])
        self.assertEqual(result["revoked_cases"]["episodes"], REVOKED_SLOTS)
        self.assertEqual(result["all_cases"]["verified"], 0)

    def test_bad_scenarios_fail_when_built(self):
        with self.assertRaisesRegex(ValueError, "unknown pools"):
            make_scenario({"primary_typo": 1}, swarm=self.swarm)
        with self.assertRaisesRegex(ValueError, "integer in 0..3000"):
            make_scenario({"primary": 3001}, swarm=self.swarm)
        with self.assertRaisesRegex(ValueError, "capacity"):
            make_scenario(capacity=0, swarm=self.swarm)
        self.assertEqual(make_scenario({"lead": 2000}, swarm=self.swarm).lost, {"lead": 2000})

    def test_default_down_serves_revoked_and_fails_confirmed_slots(self):
        result = self.replay(lost={"lead": 2000})
        self.assertEqual(result["expert_episodes"], {"primary": REVOKED_SLOTS})
        self.assertEqual(result["all_cases"]["episodes"], CASE_COUNT * len(SEEDS))
        self.assertEqual(result["all_cases"]["verified"], REVOKED_SLOTS)
        self.assertEqual(result["revoked_cases"]["episodes"], REVOKED_SLOTS)
        self.assertEqual(result["no_dispatch"]["count"], ORDINARY_SLOTS)
        self.assertEqual(len(result["no_dispatch"]["cases"]), ORDINARY_SLOTS)
        self.assertTrue(all(case["observation_before"] == CONFIRMED for case in result["no_dispatch"]["cases"]))
        self.assertNotIn("steps", result["no_dispatch"]["cases"][0])

    def test_exhausted_specialist_quota_without_default_fails_the_rest(self):
        result = self.replay(lost={"lead": 2000}, capacity=1000)
        self.assertEqual(result["expert_episodes"], {"primary": 1000, "primary_shadow": 1000, "reserve": 1000})
        self.assertEqual(result["all_cases"]["episodes"], CASE_COUNT * len(SEEDS))
        self.assertEqual(result["all_cases"]["verified"], 3000)
        self.assertEqual(result["revoked_cases"]["episodes"], REVOKED_SLOTS)
        self.assertEqual(result["no_dispatch"]["count"], REVOKED_SLOTS - 3000 + ORDINARY_SLOTS)

    def test_all_pools_down_records_every_slot_as_failed(self):
        result = self.replay(lost={"lead": 2000, "primary": 3000, "primary_shadow": 3000, "reserve": 3000})
        self.assertEqual(result["expert_episodes"], {})
        self.assertEqual(result["all_cases"]["episodes"], CASE_COUNT * len(SEEDS))
        self.assertEqual(result["all_cases"]["verified"], 0)
        self.assertEqual(result["no_dispatch"]["count"], CASE_COUNT * len(SEEDS))

    def test_historic_scenarios_gain_no_field(self):
        self.assertNotIn("no_dispatch", self.replay())
        self.assertNotIn("no_dispatch", self.replay(lost={"primary": 3000}))


if __name__ == "__main__":
    unittest.main()
