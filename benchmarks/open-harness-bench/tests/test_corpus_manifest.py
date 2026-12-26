import tempfile
import hashlib
import json
import copy
import unittest
from pathlib import Path

from tools.corpus_manifest import manifest, main
from tools.compare import compare
from orbench.provenance import task_identity
from types import SimpleNamespace
from test_compare import arm_samples


class CorpusManifest(unittest.TestCase):
    def test_duplicate_specifications_are_one_group_and_remaining_tasks_distinct(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name, prompt, starter, example in [
                ("a", "Implement it", "def f(x):\n    return None\n", "assert f(1) == 2"),
                ("b", "Implement  it", "# comment\ndef f(x):\n    return None\n", "assert f(2) == 3"),
                ("c", "Implement it", "def f(x):\n    '''Different requirements'''\n    return None\n", "assert f(2) == 3"),
            ]:
                task = root / "family" / name
                (task / "work").mkdir(parents=True)
                (task / "work/solution.py").write_text(starter)
                (task / "work/test_examples.py").write_text(example)
                (task / "spec.toml").write_text(f'task = "{prompt}"\nworkdir = "work"\n[[checks]]\nname = "test"\ncmd = "true"\n')
            report = manifest(root)
            self.assertEqual(report["group_count"], 2)
            self.assertEqual(report["duplicate_groups"], [["family/a", "family/b"]])
            self.assertEqual(report["tasks"][0]["split"], report["tasks"][1]["split"])
            frozen = root / "manifest.json"
            self.assertEqual(main(["--corpus", str(root), "--out", str(frozen)]), 0)
            self.assertEqual(main(["--corpus", str(root), "--check", str(frozen)]), 0)
            (root / "family/a/work/test_examples.py").write_text("different fixture")
            with self.assertRaises(SystemExit) as error:
                main(["--corpus", str(root), "--check", str(frozen)])
            self.assertEqual(error.exception.code, 1)

    def test_group_weighted_prevents_duplicate_inflation(self):
        left = arm_samples("baseline", [("a", 1, "fail"), ("b", 1, "fail"), ("c", 1, "pass")])
        right = arm_samples("candidate", [("a", 1, "pass"), ("b", 1, "pass"), ("c", 1, "fail")])
        for arm in (left, right):
            for sample in arm.samples:
                sample.metadata.update(group_sha256="duplicate" if sample.id in ("a", "b") else "other",
                                       corpus_split="test", manifest_sha256="frozen",
                                       expected_ids_sha256=hashlib.sha256(json.dumps(["a", "b", "c"]).encode()).hexdigest())
        result = compare(left, right)
        self.assertEqual(result["distinct_groups"], 2)
        self.assertAlmostEqual(result["task_weighted"]["delta_right_minus_left"], 1/3)
        self.assertEqual(result["group_weighted"]["delta_right_minus_left"], 0)
        self.assertEqual(result["group_weighted"]["bootstrap"]["resampling_unit"], "group")
        partial_left, partial_right = copy.deepcopy(left), copy.deepcopy(right)
        for arm in (partial_left, partial_right):
            arm.samples.pop()
            arm.eval.dataset.samples = 2
            arm.eval.dataset.sample_ids = ["a", "b"]
            arm.results.total_samples = 2
            arm.results.completed_samples = 2
        with self.assertRaisesRegex(ValueError, "missing/extra tasks"):
            compare(partial_left, partial_right)
        right.samples[0].metadata["corpus_split"] = "dev"
        with self.assertRaisesRegex(ValueError, "corpus_split"):
            compare(left, right)

    def test_fixture_identity_checks_executable_mode_and_refuses_symlinks(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            specfile = root / "spec.toml"
            specfile.write_text("# fixture")
            file = work / "runner.sh"
            file.write_text("echo test")
            spec = SimpleNamespace(path=specfile, workdir=work)
            original = task_identity(spec)
            file.chmod(0o700)
            self.assertNotEqual(task_identity(spec), original)
            (work / "alias").symlink_to(file)
            with self.assertRaisesRegex(ValueError, "symlinks"):
                task_identity(spec)
