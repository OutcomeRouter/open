import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Row

from tools.compare import compare, task_weighted
from orbench.provenance import task_identity
from inspect_ai.scorer import CORRECT, INCORRECT


def receipt(verdict):
    return Row(value=CORRECT if verdict == "pass" else INCORRECT,
               metadata={"verdict": verdict, "checks": [{"name": "verify", "level": "tested", "withheld": True, "passed": verdict == "pass"}]})


def _attach_declared(log):
    task_ids = sorted({str(sample.id) for sample in log.samples})
    epochs = max((sample.epoch for sample in log.samples), default=1)
    total = len(log.samples)
    log.eval = Row(config=Row(epochs=epochs), dataset=Row(samples=len(task_ids), sample_ids=task_ids))
    log.results = Row(total_samples=total, completed_samples=total, logged_samples=None)
    return log


def arm(agent, verdict):
    metadata = dict(fixture_sha256="fixture", runner_sha256="runner", sandbox="local",
                    agent=agent, worker_layers={"coordination": agent}, command_sha256=agent,
                    inspect_version="1", tier="standard", timeout_minutes=1,
                    check_plan=[["verify", "tested", True]])
    score = receipt(verdict)
    return _attach_declared(Row(status="success", samples=[Row(id="example", epoch=1, error=None,
                metadata=metadata, scores={"checks": score})]))


def arm_samples(agent, rows):
    """Build one arm from (task, epoch, verdict) rows that share the arm's metadata."""
    base = arm(agent, "fail").samples[0].metadata
    return _attach_declared(Row(status="success", samples=[
        Row(id=task, epoch=epoch, error=None, metadata=dict(base),
            scores={"checks": receipt(verdict)})
        for task, epoch, verdict in rows]))


class Comparison(unittest.TestCase):
    def test_equal_weight_per_task_ignores_repeat_counts(self):
        weighted = task_weighted({
            "flaky": [(False, True), (False, True), (False, True)],
            "steady": [(True, False)],
        })
        self.assertEqual(weighted["left_pass_rate"], 0.5)
        self.assertEqual(weighted["right_pass_rate"], 0.5)
        self.assertEqual(weighted["delta_right_minus_left"], 0)
        self.assertEqual(weighted["bootstrap"], {"seed": 0, "draws": 10000, "resampling_unit": "task"})
        self.assertEqual(weighted["delta_ci_95"], [-1, 1])

        left = arm_samples("solo", [("flaky", 1, "fail"), ("flaky", 2, "fail"),
                                    ("steady", 1, "pass"), ("steady", 2, "pass")])
        right = arm_samples("pair", [("flaky", 1, "pass"), ("flaky", 2, "pass"),
                                     ("steady", 1, "fail"), ("steady", 2, "fail")])
        report = compare(left, right)
        self.assertEqual(report["distinct_tasks"], 2)
        self.assertEqual(report["task_weighted"]["left_pass_rate"], 0.5)
        self.assertEqual(report["task_weighted"]["right_pass_rate"], 0.5)
        self.assertEqual(report["task_weighted"]["delta_right_minus_left"], 0)

    def test_declared_inspect_counts_reject_identical_truncation(self):
        left = arm_samples("solo", [("example", 1, "fail"), ("example", 2, "pass")])
        right = arm_samples("pair", [("example", 1, "pass"), ("example", 2, "pass")])
        for log in (left, right):
            log.eval = Row(config=Row(epochs=2), dataset=Row(samples=1, sample_ids=["example"]))
            log.results = Row(total_samples=2, completed_samples=2, logged_samples=None)
        self.assertEqual(compare(left, right)["paired_attempts"], 2)
        for log in (left, right):
            log.samples.pop()
        with self.assertRaisesRegex(ValueError, "declared Inspect attempts"):
            compare(left, right)

    def test_declared_inspect_rejects_wrong_epoch_and_task(self):
        log = arm_samples("solo", [("example", 1, "pass"), ("example", 3, "pass")])
        log.eval = Row(config=Row(epochs=2), dataset=Row(samples=1, sample_ids=["example"]))
        log.results = Row(total_samples=2, completed_samples=2, logged_samples=None)
        with self.assertRaisesRegex(ValueError, "declared Inspect epochs"):
            compare(log, log)
        log.samples[1].epoch = 2
        log.eval.dataset.sample_ids = ["other"]
        with self.assertRaisesRegex(ValueError, "Declared Inspect task IDs"):
            compare(log, log)

    def test_score_verdict_mismatch_rejected(self):
        log = arm("solo", "pass")
        log.samples[0].scores["checks"].metadata["verdict"] = "fail"
        with self.assertRaisesRegex(ValueError, "Score/verdict disagreement"):
            compare(log, log)

    def test_missing_hidden_check_and_forged_failure_rejected(self):
        log = arm("solo", "pass")
        log.samples[0].metadata["check_plan"].append(["hidden2", "tested", True])
        with self.assertRaisesRegex(ValueError, "does not support verdict"):
            compare(log, log)
        fail = arm("solo", "fail")
        fail.samples[0].scores["checks"].metadata["checks"][0]["passed"] = True
        with self.assertRaisesRegex(ValueError, "does not support verdict"):
            compare(fail, fail)

    def test_timeout_only_when_recorded_and_empty(self):
        log = arm("solo", "fail")
        log.samples[0].scores["checks"].metadata.update(reason="agent_timeout", checks=[])
        with self.assertRaisesRegex(ValueError, "does not support verdict"):
            compare(log, log)
        log.samples[0].metadata["agent_status"] = "timeout"
        self.assertEqual(compare(log, log)["both_fail"], 1)

    def test_single_task_has_no_interval(self):
        report = compare(arm("solo", "fail"), arm("pair", "pass"))
        self.assertEqual(report["distinct_tasks"], 1)
        self.assertEqual(report["task_weighted"]["delta_right_minus_left"], 1)
        self.assertIsNone(report["task_weighted"]["delta_ci_95"])

    def test_matching_is_deterministic(self):
        rows = [("a", 1, "fail"), ("a", 2, "pass"), ("b", 1, "pass"), ("b", 2, "fail")]
        left = arm_samples("solo", rows)
        right = arm_samples("pair", [(task, epoch, "pass") for task, epoch, _ in rows])
        shuffled = arm_samples("pair", [(task, epoch, "pass") for task, epoch, _ in reversed(rows)])
        first = compare(left, right)
        self.assertEqual(first, compare(left, right))
        self.assertEqual(first, compare(left, shuffled))
        self.assertEqual(first["task_weighted"]["delta_ci_95"], compare(left, right)["task_weighted"]["delta_ci_95"])

    def test_task_level_gain_and_loss(self):
        left, right = arm("solo", "fail"), arm("pair", "pass")
        report = compare(left, right)
        self.assertEqual(report["right_only"], 1)
        self.assertEqual(report["changed_verdicts"][0]["task"], "example")
        self.assertEqual(compare(right, left)["left_only"], 1)

    def test_rejects_unmatched_runs(self):
        left = arm("solo", "fail")
        for field in ("runner_sha256", "fixture_sha256", "timeout_minutes"):
            right = copy.deepcopy(left)
            right.samples[0].metadata[field] = "different"
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                compare(left, right)
        right = copy.deepcopy(left)
        right.samples[0].epoch = 2
        with self.assertRaisesRegex(ValueError, "epochs"):
            compare(left, right)

    def test_rejects_fixture_change_across_epochs_even_when_arms_match(self):
        def sample(task, epoch, fixture):
            metadata = dict(arm("solo", "fail").samples[0].metadata, fixture_sha256=fixture)
            return Row(id=task, epoch=epoch, error=None, metadata=metadata,
                       scores={"checks": receipt("fail")})

        def log(*samples):
            return _attach_declared(Row(status="success", samples=list(samples)))

        changed = log(sample("example", 1, "v1"), sample("example", 2, "v2"))
        with self.assertRaisesRegex(ValueError, "changed across epochs for example"):
            compare(changed, copy.deepcopy(changed))

        # Different tasks may carry different fixture digests.
        distinct = log(sample("alpha", 1, "a1"), sample("beta", 1, "b1"))
        self.assertEqual(compare(distinct, copy.deepcopy(distinct))["paired_attempts"], 2)

    def test_incomplete_run_is_not_a_failed_attempt(self):
        right = arm("pair", "fail")
        right.status = "error"
        with self.assertRaisesRegex(ValueError, "completed log"):
            compare(arm("solo", "pass"), right)

    def test_fixture_hash_covers_work_and_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            spec = Row(path=root / "spec.toml", workdir=root / "work")
            spec.path.write_text("# task")
            spec.workdir.mkdir()
            (root / "checks").mkdir()
            hashes = [task_identity(spec)]
            for path in (spec.workdir / "a", root / "checks" / "b"):
                path.write_text("fixture")
                hashes.append(task_identity(spec))
            self.assertEqual(len(set(hashes)), 3)
