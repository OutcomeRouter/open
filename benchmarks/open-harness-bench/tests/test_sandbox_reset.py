import unittest
from unittest import mock

import tools.sandbox_reset as sr
from tools.sandbox_reset import FAIL_EXIT, JOB, POLICIES, Policy, run_all, run_pair, summarize

FRESH, REUSED = POLICIES[1], POLICIES[0]
# A worker that claims success on the failing attempt: the checker must still flag it.
LYING_FIRST_ATTEMPT = JOB.replace(f"sys.exit({FAIL_EXIT})", "sys.exit(0)")


class SandboxReset(unittest.TestCase):
    def test_fresh_directory_retry_starts_clean(self):
        row = run_pair(FRESH)
        self.assertEqual(row["observed_status"], "clean")
        self.assertEqual(row["outcome"], "pass")
        self.assertFalse(row["retry_evidence"]["marker_present"])
        self.assertTrue(all(row["retry_evidence"]["fixture_matches"].values()))

    def test_reused_directory_contamination_is_observed_as_expected_control(self):
        row = run_pair(REUSED)
        self.assertEqual(row["observed_status"], "contaminated")
        self.assertEqual(row["outcome"], "pass")
        self.assertTrue(row["retry_evidence"]["marker_present"])
        self.assertFalse(row["retry_evidence"]["fixture_matches"]["input.txt"])

    def test_contamination_is_caught_when_clean_is_expected(self):
        # Same shared-directory lifecycle, but labelled as if it should be clean.
        broken_fresh = Policy("broken-fresh", fresh_per_attempt=False, expected_status="clean")
        row = run_pair(broken_fresh)
        self.assertEqual(row["observed_status"], "contaminated")
        self.assertEqual(row["outcome"], "fail")

    def test_failing_attempt_stays_in_results(self):
        row = run_pair(FRESH)
        self.assertEqual([a["exit_code"] for a in row["attempts"]], [FAIL_EXIT, 0])
        self.assertEqual(row["expected_exits"], [FAIL_EXIT, 0])

    def test_wrong_exit_on_failing_attempt_is_a_failure_in_results(self):
        row = run_pair(FRESH, job=LYING_FIRST_ATTEMPT)
        self.assertEqual(row["attempts"][0]["exit_code"], 0)
        self.assertEqual(row["outcome"], "fail")
        self.assertEqual(len(row["attempts"]), 2)

    def test_missing_fault_is_caught_even_with_correct_exit_codes(self):
        no_write = JOB.replace(f'(cwd / {sr.MARKER!r}).write_text("written by attempt 1\\n")', "pass")
        row = run_pair(FRESH, job=no_write)
        self.assertEqual([a["exit_code"] for a in row["attempts"]], [FAIL_EXIT, 0])
        self.assertFalse(row["fault_exercised"])
        self.assertEqual(row["outcome"], "fail")

    def test_timeout_is_recorded_not_dropped(self):
        slow = "import time; time.sleep(5)"
        with mock.patch.object(sr, "TIME_BUDGET_S", 0.5):
            row = run_pair(FRESH, job=slow)
        self.assertEqual(row["attempts"][0]["error"], "timeout")
        self.assertIsNone(row["attempts"][0]["exit_code"])
        self.assertEqual(row["outcome"], "fail")

    def test_workspace_is_removed_after_the_pair(self):
        for policy in POLICIES:
            self.assertTrue(run_pair(policy)["cleaned"])

    def test_worker_report_is_cross_checked_not_trusted(self):
        row = run_pair(REUSED)
        self.assertTrue(row["worker_report_agrees"])
        self.assertEqual(row["worker_report"], {"input_matches_original": False, "marker_seen": True})

    def test_medians_need_at_least_three_repeats(self):
        pairs = [run_pair(FRESH, repeat=r) for r in range(3)]
        self.assertIsNone(summarize(pairs[:2])["fresh"]["median_worker_s"])
        self.assertIsNotNone(summarize(pairs)["fresh"]["median_worker_s"])

    def test_small_run_reports_every_pair_and_policy(self):
        result = run_all(repeats=1)
        self.assertEqual(len(result["pairs"]), len(POLICIES))
        self.assertEqual(set(result["summary"]), {p.name for p in POLICIES})
        self.assertTrue(all(p["outcome"] == "pass" for p in result["pairs"]))


if __name__ == "__main__":
    unittest.main()
