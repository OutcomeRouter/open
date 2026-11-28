import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "experiments" / "representation"))
import compare as c  # noqa: E402
import swap_scale as s  # noqa: E402


class IdentityTests(unittest.TestCase):
    def test_identity_ignores_key_order_and_separates_settings(self):
        a = dict(c.BASELINE)
        b = dict(reversed(list(a.items())))
        self.assertEqual(c.identity(a), c.identity(b))
        self.assertNotEqual(c.identity(a), c.identity(c.merged(["filter-actions"])))

    def test_filter_edit_matches_layer_trial_plan(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("pyyaml not installed")
        plan = yaml.safe_load((REPO / "experiments" / "exchange_rl" / "layer_trial_plan.yaml").read_text())
        self.assertEqual(plan["edits"]["filter-actions"], c.EDITS["filter-actions"])


class PublishedAuditTests(unittest.TestCase):
    def setUp(self):
        self.index = c.archive_index()
        self.study = c.study_2x2(self.index)

    def test_2x2_cells_match_published_audit(self):
        cells = self.study["cells"]
        expected = {
            "upgrade_raw_carry": ("0/12", "12/18", False),
            "upgrade_filtered_carry": ("0/12", "18/18", False),
            "upgrade_raw_fresh": ("0/12", "6/18", False),
            "upgrade_filtered_fresh": ("12/12", "18/18", True),
        }
        for arm, (revoked, other, passed) in expected.items():
            self.assertEqual((cells[arm]["revoked"], cells[arm]["other"], cells[arm]["passed"]),
                             (revoked, other, passed), arm)

    def test_unmeasured_settings_cannot_pass(self):
        verdict = c.verify(self.index, {"model": "upgrade", "action_filter": "greedy", "carry_prefix_history": False})
        self.assertEqual(verdict, {"passed": False, "reason": "unmeasured"})

    def test_annotated_flat_and_layered_recover_identically(self):
        ctrl = self.study["controller"]
        for key in ("status", "evaluations", "rollouts", "frozen", "patch"):
            self.assertEqual(ctrl["flat_annotated"][key], ctrl["layered_annotated"][key], key)
        self.assertEqual(ctrl["flat_annotated"]["status"], "accepted")
        self.assertEqual(ctrl["flat_annotated"]["evaluations"], 3)
        self.assertEqual(ctrl["flat_annotated"]["rollouts"], 0)
        self.assertEqual(ctrl["flat_annotated"]["frozen"], c.identity(c.merged(["filter-actions", "drop-history"])))
        self.assertEqual(len(ctrl["flat_annotated"]["patch"]), 2)

    def test_edits_only_misses_under_same_budget(self):
        ctrl = self.study["controller"]
        for key in ("flat_edits_only", "layered_edits_only"):
            self.assertEqual(ctrl[key]["status"], "rolled_back", key)
            self.assertEqual(ctrl[key]["evaluations"], 2, key)
            self.assertEqual(ctrl[key]["frozen"], c.identity(c.BASELINE), key)

    def test_pair_needs_full_budget(self):
        candidates = c.flat_candidates(c.flat_manifest(True))
        self.assertEqual(c.plan(candidates, self.index, budget=2)["status"], "rolled_back")

    def test_flat_and_layered_yield_same_candidate_identities(self):
        for annotated in (False, True):
            flat = [c.identity(s) for s in c.flat_candidates(c.flat_manifest(annotated))]
            layered = [c.identity(s) for s in c.layered_candidates(c.layered_manifest(annotated))]
            self.assertEqual(flat, layered)


class PlanningTests(unittest.TestCase):
    def test_wrong_edges_displace_true_pairs_under_tight_budget(self):
        orders = c.planning_64()["orders"]
        self.assertEqual(orders["flat_all_pairs"]["true_pairs_in_first_budget"], 0)
        self.assertEqual(orders["layered_declared_true"]["true_pairs_in_first_budget"], 3)
        self.assertEqual(orders["layered_wrong_first"]["true_pairs_in_first_budget"], 2)
        self.assertTrue(all(row["rollouts"] == 0 for row in orders.values()))
        self.assertLess(orders["layered_declared_true"]["manifest_bytes"],
                        orders["flat_declared_true"]["manifest_bytes"])


class SwapTests(unittest.TestCase):
    def test_swap_is_scoped_and_resolves_identically(self):
        for n in (10, 100):
            row = s.swap_row(n)
            self.assertTrue(row["match_before"], n)
            self.assertTrue(row["match_after"], n)
            self.assertTrue(row["nontarget_records_identical"], n)
            self.assertTrue(row["nontarget_resolved_identical"], n)
            self.assertEqual(row["pool_records_touched"]["flat"], row["targets"])
            self.assertEqual(row["pool_records_touched"]["ref"], row["targets"])
            self.assertGreater(row["in_place_leaked_nontargets"], 0, n)
            self.assertLess(row["manifest_bytes"]["ref"], row["manifest_bytes"]["flat"], n)

    def test_swap_does_not_mutate_shared_definitions(self):
        s.swap_row(10)
        self.assertEqual(s.DEFINITIONS["worker-a"]["skill"]["receipt-recovery"], s.DIGEST_OLD)

    def test_patch_rejects_replace_of_missing_key(self):
        with self.assertRaises(ValueError):
            s.apply_patch({"pools": {}}, [{"op": "replace", "path": "/pools/x", "value": 1}])


if __name__ == "__main__":
    unittest.main()
