import copy
import json
import tempfile
import unittest
from pathlib import Path

from tools.qualify_corpus import report, qualified_task_ids, main
from tools.corpus_manifest import manifest
from tools.import_inspect import Imported, write_task

GOOD = "def add(a,b):\n    return a+b\n"


def fixture(corpus, name, hidden="assert add(2,3)==5", visible="python3 -c 'import solution'"):
    t = Imported(name, "public/" + name, "code", "Implement add(a,b)",
                 {"solution.py": "def add(a,b):\n    raise NotImplementedError\n"},
                 ("visible", visible), "from solution import add\n" + hidden)
    return write_task(t, corpus / "example")


class Qualification(unittest.TestCase):
    def test_stub_only_is_not_reference_evidence_and_weak_oracle_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            corpus = Path(td)
            fixture(corpus, "good")
            fixture(corpus, "nohidden", hidden="pass", visible="false")
            fixture(corpus, "reference-wrong", hidden="assert add(2,3)==6")
            fixture(corpus, "stub")
            evidence = report(corpus, {("example", "public/good"): GOOD,
                                       ("example", "public/nohidden"): GOOD,
                                       ("example", "public/reference-wrong"): GOOD}, {}, workers=2)
            self.assertEqual(evidence["counts"], {"reference-validated": 1, "stub-only": 1, "unqualified": 2})
            spec = manifest(corpus)
            self.assertEqual(qualified_task_ids(spec, evidence), {"example/good"})
            corrupt = copy.deepcopy(evidence)
            corrupt["rows"].pop()
            with self.assertRaisesRegex(ValueError, "exactly"):
                qualified_task_ids(spec, corrupt)
            corrupt = copy.deepcopy(evidence)
            corrupt["rows"][0]["reference_checks"][0]["status"] = "reject"
            with self.assertRaisesRegex(ValueError, "lacks sufficient evidence"):
                qualified_task_ids(spec, corrupt)
            # All equal starters/specifications remain one regression group.
            self.assertEqual(spec["group_count"], 1)

    def test_evaluator_reference_bundle_is_fixture_bound_and_aggregate_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            corpus = root / "corpus"
            fixture(corpus, "good")
            bundle = root / "bundle.json"
            key = manifest(corpus)["tasks"][0]["fixture_sha256"]
            rows = {"example/good": {"fixture_sha256": key, "solution_py": GOOD}}
            bundle.write_text(json.dumps(rows))
            output = root / "output.json"
            self.assertEqual(main(["--corpus", str(corpus), "--reference-bundle", str(bundle),
                                   "--out", str(output), "--require-reference"]), 0)
            result = json.loads(output.read_text())
            self.assertNotIn("rows", result)
            self.assertNotIn("example/good", output.read_text())
            self.assertNotIn("def add", output.read_text())
            self.assertEqual(result["counts"], {"reference-validated": 1})
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            rows["example/good"]["fixture_sha256"] = "wrong"
            bundle.write_text(json.dumps(rows))
            with self.assertRaisesRegex(ValueError, "fixture digest mismatch"):
                main(["--corpus", str(corpus), "--reference-bundle", str(bundle),
                      "--out", str(root / "other.json")])
