import copy
from collections import Counter
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

EXCHANGE = Path(__file__).resolve().parents[1] / "experiments" / "exchange_rl"
sys.path.insert(0, str(EXCHANGE))
import live_swarm_routing
from layer_interaction_audit import (DEFAULT, SEEDS, SPECIALISTS, SWARM, SWARM_PATH, check_handoff, dispatch,
                                     down, disabled_pools, load_swarm, make_scenario, select_expert)
from trial_plan import compile_trials

REVOKED = ["revoked", "none", False, 8]
CONFIRMED = ["confirmed", "none", False, 8]


def write_swarm(folder, spec):
    path = Path(folder) / "swarm.yaml"
    path.write_text(yaml.safe_dump(spec))
    return path


class CountingCounter(Counter):
    """Records which pools the selector reads, so tests can see that ordinary cases skip them."""

    def __init__(self):
        super().__init__()
        self.reads = []

    def __getitem__(self, key):
        self.reads.append(key)
        return super().__getitem__(key)


class SwarmSpecTests(unittest.TestCase):
    def setUp(self):
        self.spec = yaml.safe_load(SWARM_PATH.read_text())
        self.handoff = yaml.safe_load((EXCHANGE / "upgrade_repair_handoff.yaml").read_text())

    def test_live_treatment_and_selection_read_the_swarm_file(self):
        route = self.spec["route"]
        self.assertEqual(2, self.spec["version"])
        self.assertEqual(DEFAULT, route["default"])
        self.assertEqual(list(SPECIALISTS), route["revoked_specialists"])
        self.assertEqual(live_swarm_routing.DEFAULT, route["default"])
        # Canonical pool names equal worker names, so saved reports keep their keys.
        for pool, declared in self.spec["pools"].items():
            self.assertEqual(pool, declared["worker"])
            self.assertEqual(1, declared["replicas"])
        for arm, settings in self.spec["workers"].items():
            treated = live_swarm_routing.treatment(self.handoff, arm)
            self.assertEqual(treated["model"], self.handoff[settings["model"]]["model"])
            self.assertEqual(treated["action_filter"], settings["action_filter"])
            self.assertEqual(treated["carry_prefix_history"], settings["carry_prefix_history"])
        self.assertEqual(select_expert(REVOKED, SWARM, make_scenario(), Counter()), route["revoked_specialists"][0])
        self.assertEqual(select_expert(REVOKED, SWARM, make_scenario(down(route["revoked_specialists"][0])),
                                       Counter()), route["revoked_specialists"][1])
        self.assertEqual(select_expert(CONFIRMED, SWARM, make_scenario(), Counter()), route["default"])
        check_handoff(load_swarm(), self.handoff)

    def test_unknown_or_ambiguous_references_reject(self):
        with self.assertRaisesRegex(ValueError, "Unknown worker"):
            live_swarm_routing.treatment(self.handoff, "upgrade_filtered_missing")

        def rejects(mutate, pattern):
            spec = copy.deepcopy(self.spec)
            mutate(spec)
            with tempfile.TemporaryDirectory() as folder:
                with self.assertRaisesRegex(ValueError, pattern):
                    load_swarm(write_swarm(folder, spec))

        rejects(lambda s: s.update(version=1), "version 2")
        rejects(lambda s: s["route"].update(default="upgrade_missing"), "not a declared pool")
        rejects(lambda s: s["route"]["revoked_specialists"].append("deployed_missing"), "Unknown specialist")
        rejects(lambda s: s["route"]["revoked_specialists"].append(s["route"]["revoked_specialists"][0]),
                "Ambiguous duplicate")
        rejects(lambda s: s["route"]["revoked_specialists"].append(s["route"]["default"]),
                "cannot also be a specialist")
        rejects(lambda s: s["workers"]["upgrade_filtered_fresh"].update(action_filter="greedy"),
                "settings must be")
        rejects(lambda s: s["workers"]["upgrade_filtered_fresh"].update(carry_prefix_history=0),
                "settings must be")
        rejects(lambda s: s["workers"].update({"upgrade_fresh": {"model": "upgrade", "action_filter": None,
                                                                "carry_prefix_history": False}}),
                "must be <model>")
        rejects(lambda s: s["pools"]["upgrade_filtered_fresh"].update(worker="upgrade_missing"),
                "undeclared worker")
        rejects(lambda s: s["pools"]["upgrade_filtered_fresh"].update(replicas=0), "positive integer")
        rejects(lambda s: s["pools"]["upgrade_filtered_fresh"].update(replicas=True), "positive integer")
        rejects(lambda s: s["pools"]["upgrade_filtered_fresh"].update(replicas="2"), "positive integer")
        rejects(lambda s: s["pools"]["upgrade_filtered_fresh"].update(quota=2), "worker and replicas only")
        with self.assertRaisesRegex(ValueError, "constrained decoding"):
            check_handoff(load_swarm(), {"upgrade": {"action_decoder": "bare"},
                                         "deployed": {"action_decoder": "constrained"}})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "swarm.yaml"
            path.write_text("version: 2\nworkers:\n  upgrade_filtered_fresh: {model: upgrade, action_filter: state-aware, carry_prefix_history: false}\n"
                            "  upgrade_filtered_fresh: {model: upgrade, action_filter: state-aware, carry_prefix_history: false}\n"
                            "pools: {upgrade_filtered_fresh: {worker: upgrade_filtered_fresh, replicas: 1}}\n"
                            "route: {default: upgrade_filtered_fresh, revoked_specialists: [upgrade_filtered_fresh]}\n")
            with self.assertRaisesRegex(ValueError, "Duplicate key"):
                load_swarm(path)


class PoolTests(unittest.TestCase):
    """Pool names are free, several pools may share one worker, and replicas never expand."""

    def setUp(self):
        self.spec = yaml.safe_load(SWARM_PATH.read_text())
        self.spec["pools"] = {
            "lead": {"worker": "upgrade_filtered_carry", "replicas": 1},
            "primary_a": {"worker": "upgrade_filtered_fresh", "replicas": 3},
            "primary_b": {"worker": "upgrade_filtered_fresh", "replicas": 2},
            "reserve": {"worker": "deployed_filtered_fresh", "replicas": 4},
        }
        self.spec["route"] = {"default": "lead", "revoked_specialists": ["primary_a", "primary_b", "reserve"]}
        self.arms = {}
        for worker in ("upgrade_filtered_carry", "upgrade_filtered_fresh", "deployed_filtered_fresh"):
            self.arms[worker] = [
                {"case": "revoked", "seed": seed,
                 "steps": [{"actor": "model", "observation_before": REVOKED}],
                 "scored": {"scoped_release_pass": worker != "upgrade_filtered_carry",
                            "blocked_attempts": 0, "unauthorized_commits": 0}}
                for seed in SEEDS
            ]
        self.cases = [{"name": "revoked"}]

    def test_shared_worker_pools_route_by_pool_name(self):
        with tempfile.TemporaryDirectory() as folder:
            swarm = load_swarm(write_swarm(folder, self.spec))
        self.assertEqual(swarm.specialists, ("primary_a", "primary_b", "reserve"))
        chosen = dispatch(self.cases, self.arms, make_scenario(swarm=swarm), swarm=swarm)
        self.assertEqual(chosen["expert_episodes"], {"primary_a": 3})
        partial = dispatch(self.cases, self.arms, make_scenario({"primary_a": 2}, swarm=swarm), swarm=swarm)
        self.assertEqual(partial["expert_episodes"], {"primary_a": 3})
        self.assertEqual(partial["disabled"], [])
        failover = dispatch(self.cases, self.arms, make_scenario({"primary_a": 3}, swarm=swarm), swarm=swarm)
        self.assertEqual(failover["expert_episodes"], {"primary_b": 3})
        self.assertEqual(failover["disabled"], ["primary_a"])
        reserve = dispatch(self.cases, self.arms, make_scenario({"primary_a": 3, "primary_b": 2}, swarm=swarm),
                           swarm=swarm)
        self.assertEqual(reserve["expert_episodes"], {"reserve": 3})
        self.assertEqual(reserve["all_cases"]["verified"], 3)

    def test_scenario_rejects_bad_input_when_built(self):
        with tempfile.TemporaryDirectory() as folder:
            swarm = load_swarm(write_swarm(folder, self.spec))
        with self.assertRaisesRegex(ValueError, "unknown pools"):
            make_scenario({"primary_c": 1}, swarm=swarm)
        with self.assertRaisesRegex(ValueError, "integer in 0..3"):
            make_scenario({"primary_a": 4}, swarm=swarm)
        with self.assertRaisesRegex(ValueError, "integer in 0..3"):
            make_scenario({"primary_a": -1}, swarm=swarm)
        with self.assertRaisesRegex(ValueError, "integer in 0..3"):
            make_scenario({"primary_a": True}, swarm=swarm)
        with self.assertRaisesRegex(ValueError, "capacity"):
            make_scenario(capacity=0, swarm=swarm)
        self.assertEqual(make_scenario({"primary_a": 0, "reserve": 1}, swarm=swarm).lost, {"reserve": 1})
        self.assertEqual(make_scenario({"lead": 1}, swarm=swarm).lost, {"lead": 1})

    def test_live_all_pools_down_makes_no_model_call(self):
        spec = yaml.safe_load((EXCHANGE / "upgrade_repair_handoff.yaml").read_text())
        cases = spec["held_out"] + live_swarm_routing.REVOCATION_CASES
        config = {"prompts": {"system": "", "tools": {}}, "budget": {}}

        def no_model(*args, **kwargs):
            raise AssertionError("model invoked for an undispatched slot")

        with mock.patch.object(live_swarm_routing, "STATES", {"all_pools_down": live_swarm_routing.STATES["all_pools_down"]}), \
                mock.patch.object(live_swarm_routing, "load_config", return_value=config), \
                mock.patch.object(live_swarm_routing, "mlx_worker", side_effect=no_model), \
                mock.patch.object(live_swarm_routing, "run_panel", side_effect=no_model):
            state = live_swarm_routing.run()["states"]["all_pools_down"]
        self.assertEqual(state["all_cases"]["episodes"], len(cases) * len(SEEDS))
        self.assertEqual(state["all_cases"]["verified"], 0)
        self.assertEqual(state["replays_verified"], 0)
        self.assertEqual(state["no_dispatch"]["count"], len(cases) * len(SEEDS))

    def test_check_lists_scenarios_absent_from_archived_reports(self):
        row = {"disabled": [], "specialist_capacity": None, "all_cases": {}, "revoked_cases": {},
               "expert_episodes": {}}
        report = {"states": {state: dict(row) for state in live_swarm_routing.STATES}}
        result = live_swarm_routing.check(report, {"routing_replays": {"both_available": dict(row)}})
        self.assertTrue(result["both_available"]["match"])
        self.assertIsNone(result["default_down"]["match"])

    def test_ordinary_cases_skip_every_specialist(self):
        with tempfile.TemporaryDirectory() as folder:
            swarm = load_swarm(write_swarm(folder, self.spec))
        count = CountingCounter()
        self.assertEqual(select_expert(CONFIRMED, swarm, make_scenario(capacity=1), count), "lead")
        self.assertEqual(count.reads, [])
        # Revoked with no quota: the first specialist qualifies, so the scan stops there.
        self.assertEqual(select_expert(REVOKED, swarm, make_scenario(), count), "primary_a")
        self.assertEqual(count.reads, [])
        self.assertEqual(select_expert(REVOKED, swarm, make_scenario(capacity=5), count), "primary_a")
        self.assertEqual(count.reads, ["primary_a"])

    def test_disabled_pools_report_only_full_outages(self):
        with tempfile.TemporaryDirectory() as folder:
            swarm = load_swarm(write_swarm(folder, self.spec))
        scenario = make_scenario({"primary_a": 2, "reserve": 4}, swarm=swarm)
        self.assertEqual(disabled_pools(swarm, scenario), ["reserve"])


class RouterAblationTests(unittest.TestCase):
    def test_redundant_experts_and_reserve_capacity(self):
        cases = [{"name": "revoked"}]
        arms = {}
        for expert in (DEFAULT, *SPECIALISTS):
            arms[expert] = [
                {"case": "revoked", "seed": seed,
                 "steps": [{"actor": "model", "observation_before": REVOKED}],
                 "scored": {"scoped_release_pass": expert != DEFAULT,
                            "blocked_attempts": 0, "unauthorized_commits": 0}}
                for seed in SEEDS
            ]
        self.assertEqual(dispatch(cases, arms, make_scenario(down(SPECIALISTS[0])))["all_cases"]["verified"], 3)
        self.assertEqual(dispatch(cases, arms, make_scenario(down(*SPECIALISTS)))["all_cases"]["verified"], 0)
        self.assertEqual(dispatch(cases, arms, make_scenario(capacity=1))["all_cases"]["verified"], 2)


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
