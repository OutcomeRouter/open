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

    def test_docker_hardening_validation_flags_teardown_and_atomic_out(self):
        import os
        import subprocess
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace

        # 1. Invalid Docker image refs (leading dash, whitespace, $, .., empty) rejected.
        for bad_img in ("--privileged", "-evil", "img with space", "img:$TAG", "repo/../evil:1", ""):
            with self.subTest(bad_img=bad_img), self.assertRaises(ValueError):
                sr.validate_docker_image(bad_img)
            with self.subTest(cli_bad_img=bad_img):
                with self.assertRaises(SystemExit) as cm:
                    sr.main(["--repeats", "1", f"--docker-image={bad_img}", "--out", "/tmp/unused.json"])
                self.assertEqual(cm.exception.code, 2)

        # Valid OCI refs and sha256 image IDs accepted.
        sr.validate_docker_image("python:3.12-slim")
        sr.validate_docker_image("sha256:" + "a" * 64)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 2. Comma in workspace path rejected to prevent --mount CSV injection.
            comma_ws = root / "bad,dir"
            comma_ws.mkdir()
            with self.assertRaisesRegex(ValueError, "Unsafe workspace path"):
                sr.run_attempt(comma_ws, 1, JOB, image="python:3.12-slim")

            # 3. Hardened docker run argv includes --init, --read-only, --cap-drop=ALL,
            #    --security-opt=no-new-privileges:true, --user=uid:gid, --pids-limit=64,
            #    --memory=256m, --tmpfs=/tmp:..., -- before image, and finally: docker rm -f.
            ws = root / "clean_ws"
            ws.mkdir()
            calls: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                if cmd[:2] == ["docker", "run"]:
                    return SimpleNamespace(returncode=0, stdout='{"ok": true}', stderr="")
                return SimpleNamespace(returncode=1, stdout="", stderr="No such container")

            with mock.patch.object(sr.subprocess, "run", side_effect=fake_run):
                res = sr.run_attempt(ws, 2, JOB, image="sha256:" + "b" * 64)
            self.assertEqual(res["exit_code"], 0)
            self.assertIsNone(res["error"])
            self.assertEqual(len(calls), 2)
            run_cmd, rm_cmd = calls
            for flag in (
                "--init",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true",
                f"--user={os.getuid()}:{os.getgid()}",
                "--pids-limit=64",
                "--memory=256m",
                "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=32m",
            ):
                self.assertIn(flag, run_cmd)
            dash_idx = run_cmd.index("--")
            self.assertEqual(run_cmd[dash_idx + 1], "sha256:" + "b" * 64)
            self.assertEqual(rm_cmd[:4], ["docker", "rm", "-f", "--"])

            # 4. On KeyboardInterrupt or timeout, docker rm -f still runs in finally: and
            #    catches (OSError, SubprocessError) without crashing cleanup.
            rm_seen = []

            def failing_run(cmd, **kwargs):
                if cmd[:2] == ["docker", "run"]:
                    raise subprocess.TimeoutExpired(cmd, 10)
                rm_seen.append(list(cmd))
                raise OSError("docker socket gone")

            with mock.patch.object(sr.subprocess, "run", side_effect=failing_run):
                res_to = sr.run_attempt(ws, 1, JOB, image="python:3.12-slim")
            self.assertEqual(len(rm_seen), 1)
            self.assertIn("timeout", res_to["error"])
            self.assertIn("container cleanup failed", res_to["error"])

            # 5. main() passes '--' to docker image inspect and refuses symlink --out.
            inspect_cmds = []
            victim = root / "victim.json"
            victim.write_text("KEEP")
            sym_out = root / "out.json"
            sym_out.symlink_to(victim)

            def inspect_run(cmd, **kwargs):
                inspect_cmds.append(list(cmd))
                return SimpleNamespace(returncode=0, stdout="sha256:" + "c" * 64 + "\n", stderr="")

            with mock.patch.object(sr.subprocess, "run", side_effect=inspect_run), \
                    mock.patch.object(sr, "run_all", return_value={"pairs": [], "summary": {}}):
                with self.assertRaisesRegex(ValueError, "symlink"):
                    sr.main(["--repeats", "1", "--docker-image", "python:3.12-slim", "--out", str(sym_out)])
            self.assertEqual(inspect_cmds[0], ["docker", "image", "inspect", "--format", "{{.Id}}", "--", "python:3.12-slim"])
            self.assertEqual(victim.read_text(), "KEEP")


if __name__ == "__main__":
    unittest.main()
