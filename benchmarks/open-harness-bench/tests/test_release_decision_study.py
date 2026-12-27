import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from tools import release_decision_study as rds


def case(cid, baseline, candidate):
    return {"id": cid, "baseline": baseline, "candidate": candidate}


def doc(incidents, evidence=None):
    out = {"schema_version": 1, "incidents": incidents}
    if evidence is not None:
        out["evidence"] = evidence
    return out


DEV = doc([
    # inc-b: candidate ties on pass count but loses one known-good case -> aggregate promotes, paired blocks.
    {"id": "inc-b", "workflow": "upgrade", "cases": [
        case("d1", True, True), case("d2", True, False), case("d3", False, True)]},
    {"id": "inc-a", "workflow": "shopping", "cases": [
        case("e1", True, True), case("e2", False, False)]},
])

HELD = doc([
    # Compensating outcome: candidate gains h2 and loses known-good h3; counts tie.
    {"id": "inc-a", "workflow": "shopping", "cases": [
        case("h1", True, True), case("h2", False, True), case("h3", True, False)]},
    {"id": "inc-b", "workflow": "upgrade", "cases": [
        case("h4", True, True), case("h5", False, True)]},
])


def freeze_raw(dev, plan_sha=None):
    raw = json.dumps(dev).encode()
    return rds.freeze(raw, dev, plan_sha), raw


def pin(cid):
    return {"fixture_sha256": rds.sha256_hex(f"fixture:{cid}".encode()),
            "verifier_sha256": rds.sha256_hex(f"verifier:{cid}".encode())}


def pinned(held):
    out = copy.deepcopy(held)
    for inc in out["incidents"]:
        for c in inc["cases"]:
            c.update(pin(c["id"]))
    return out


def plan_of(pinned_held):
    """The evaluator's plan: IDs, workflows and pins only."""
    return {"schema_version": 1, "incidents": [
        {"id": inc["id"], "workflow": inc["workflow"], "cases": [
            {"id": c["id"], "fixture_sha256": c["fixture_sha256"], "verifier_sha256": c["verifier_sha256"]}
            for c in inc["cases"]]} for inc in pinned_held["incidents"]]}


HELD_PINNED = pinned(HELD)
PLAN = plan_of(HELD_PINNED)
PLAN_SHA = rds.plan_digest(PLAN)


class FreezeTests(unittest.TestCase):
    def test_counts_decisions_and_ordering(self):
        frozen, _ = freeze_raw(DEV)
        self.assertEqual(frozen["label"], "pilot")  # hindsight is the default
        self.assertEqual([i["id"] for i in frozen["incidents"]], ["inc-a", "inc-b"])
        self.assertEqual(frozen["development_ids"][1], {"id": "inc-b", "cases": ["d1", "d2", "d3"]})
        b = frozen["incidents"][1]
        self.assertEqual((b["baseline_pass"], b["candidate_pass"], b["baseline_only"], b["candidate_only"]),
                         (2, 2, 1, 1))
        self.assertEqual(b["decisions"], {"aggregate": "promote", "paired": "block"})
        self.assertEqual(frozen["incidents"][0]["decisions"], {"aggregate": "promote", "paired": "promote"})

    def test_prospective_label_and_order_insensitive_canonical_hash(self):
        a, raw_a = freeze_raw(pinned(doc(DEV["incidents"], evidence="prospective")), PLAN_SHA)
        self.assertEqual(a["label"], "prospective")
        reversed_dev = pinned(doc(list(reversed(DEV["incidents"])), evidence="prospective"))
        b = rds.freeze(json.dumps(reversed_dev).encode(), reversed_dev, PLAN_SHA)
        self.assertEqual(a["canonical_sha256"], b["canonical_sha256"])
        self.assertEqual(a["input_sha256"], hashlib.sha256(raw_a).hexdigest())
        self.assertEqual(rds.dump(a), rds.dump(rds.freeze(raw_a, pinned(doc(DEV["incidents"], "prospective")), PLAN_SHA)))

    def test_rejects_malformed_input(self):
        bad = {
            "bool schema": dict(DEV, schema_version=True),
            "string schema": dict(DEV, schema_version="1"),
            "unknown key": dict(DEV, extra=1),
            "string bool": doc([{"id": "x", "workflow": "w",
                                 "cases": [{"id": "c", "baseline": "true", "candidate": True}]}]),
            "int bool": doc([{"id": "x", "workflow": "w",
                              "cases": [{"id": "c", "baseline": 1, "candidate": True}]}]),
            "missing candidate": doc([{"id": "x", "workflow": "w", "cases": [{"id": "c", "baseline": True}]}]),
            "duplicate incident": doc([{"id": "x", "workflow": "w", "cases": [case("c", True, True)]},
                                       {"id": "x", "workflow": "w", "cases": [case("c", True, True)]}]),
            "duplicate case": doc([{"id": "x", "workflow": "w",
                                    "cases": [case("c", True, True), case("c", False, False)]}]),
            "empty incidents": doc([]),
            "blank workflow": doc([{"id": "x", "workflow": " ", "cases": [case("c", True, True)]}]),
            "bad evidence": doc(DEV["incidents"], evidence="maybe"),
        }
        for name, obj in bad.items():
            with self.subTest(name), self.assertRaises(rds.StudyError):
                rds.freeze(json.dumps(obj).encode(), obj)

    def test_held_out_rejects_evidence_key(self):
        with self.assertRaisesRegex(rds.StudyError, "unknown"):
            rds.validate_study(doc(HELD["incidents"], evidence="prospective"), "heldout")

    def test_duplicate_json_keys_nan_and_truncation_rejected(self):
        with self.assertRaises(rds.StudyError):
            rds.parse_json_bytes(b'{"schema_version": 1, "schema_version": 1, "incidents": []}', "t")
        with self.assertRaises(rds.StudyError):
            rds.parse_json_bytes(b'{"schema_version": NaN, "incidents": []}', "t")
        with self.assertRaises(rds.StudyError):
            rds.parse_json_bytes(b'{"schema_version": 1', "t")


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.frozen, self.dev_raw = freeze_raw(DEV)

    def test_score_uses_frozen_decisions_even_when_holdout_would_change_them(self):
        result = rds.score(self.frozen, HELD, self.dev_raw)
        row = next(r for r in result["incidents"] if r["id"] == "inc-a")
        self.assertEqual(row["contract"], "block")  # known-good loss h3
        self.assertEqual(row["gates"]["aggregate"]["decision"], "promote")
        self.assertTrue(row["gates"]["aggregate"]["false_promotion"])
        self.assertEqual(row["gates"]["paired"]["decision"], "promote")
        self.assertTrue(row["gates"]["paired"]["false_promotion"])
        self.assertEqual(result["overall"]["aggregate"], {"unnecessary_blocks": 0, "false_promotions": 1})
        self.assertEqual(result["overall"]["paired"], {"unnecessary_blocks": 1, "false_promotions": 1})

    def test_discordance_split_by_workflow_and_overall(self):
        result = rds.score(self.frozen, HELD, self.dev_raw)
        self.assertEqual(result["by_workflow"]["shopping"]["baseline_only"], 1)
        self.assertEqual(result["by_workflow"]["shopping"]["candidate_only"], 1)
        self.assertEqual(result["by_workflow"]["shopping"]["discordant"], 2)
        self.assertEqual(result["by_workflow"]["upgrade"]["discordant"], 1)
        self.assertEqual(result["overall"]["discordant"], 3)
        self.assertEqual(result["overall"]["baseline_only"], 1)
        self.assertEqual(result["overall"]["candidate_only"], 2)
        self.assertEqual(result["overall"]["contract_ship"], 1)
        self.assertEqual(result["overall"]["completion_ok"], 2)

    def test_blocked_candidate_can_succeed_on_holdout(self):
        clean = doc([{"id": "inc-b", "workflow": "upgrade", "cases": [case("h4", True, True), case("h5", False, True)]},
                     {"id": "inc-a", "workflow": "shopping", "cases": [case("h1", True, True)]}])
        result = rds.score(self.frozen, clean, self.dev_raw)
        self.assertEqual({r["contract"] for r in result["incidents"]}, {"ship"})
        self.assertEqual(result["overall"]["aggregate"], {"unnecessary_blocks": 0, "false_promotions": 0})
        self.assertEqual(result["overall"]["paired"], {"unnecessary_blocks": 1, "false_promotions": 0})

    def test_gate_row_flags_unnecessary_block_and_false_promotion(self):
        self.assertTrue(rds._gate_row("block", True)["unnecessary_block"])
        self.assertFalse(rds._gate_row("block", False)["unnecessary_block"])
        self.assertTrue(rds._gate_row("promote", False)["false_promotion"])
        self.assertFalse(rds._gate_row("promote", True)["false_promotion"])

    def test_heldout_must_match_incident_ids_and_workflows(self):
        extra = copy.deepcopy(HELD)
        extra["incidents"].append({"id": "inc-z", "workflow": "x", "cases": [case("z", True, True)]})
        with self.assertRaisesRegex(rds.StudyError, "not in freeze"):
            rds.score(self.frozen, extra, self.dev_raw)
        short = copy.deepcopy(HELD)
        short["incidents"].pop()
        with self.assertRaisesRegex(rds.StudyError, "missing from heldout"):
            rds.score(self.frozen, short, self.dev_raw)
        wrong = copy.deepcopy(HELD)
        wrong["incidents"][0]["workflow"] = "other"
        with self.assertRaisesRegex(rds.StudyError, "workflow differs"):
            rds.score(self.frozen, wrong, self.dev_raw)

    def test_overlapping_case_ids_within_incident_fail(self):
        held = copy.deepcopy(HELD)
        held["incidents"][0]["cases"][0]["id"] = "e1"  # e1 is a development case of inc-a
        with self.assertRaisesRegex(rds.StudyError, "overlap"):
            rds.score(self.frozen, held, self.dev_raw)

    def test_same_case_id_in_other_incident_is_allowed(self):
        held = copy.deepcopy(HELD)
        held["incidents"][0]["cases"][0]["id"] = "d1"  # d1 belongs to inc-b, not inc-a
        rds.score(self.frozen, held, self.dev_raw)

    def test_score_is_deterministic(self):
        self.assertEqual(rds.dump(rds.score(self.frozen, HELD, self.dev_raw)),
                         rds.dump(rds.score(self.frozen, HELD, self.dev_raw)))

    def test_separate_oracle_can_disagree_with_preservation_rule(self):
        holdout = rds.validate_study(HELD, "heldout")
        oracle = {"schema_version": 1, "heldout_canonical_sha256": rds.sha256_hex(rds.canonical_bytes(holdout)),
                  "decisions": {"inc-a": "ship", "inc-b": "block"}}
        result = rds.score(self.frozen, HELD, self.dev_raw, oracle)
        self.assertEqual(result["contract_source"], "supplied_oracle")
        self.assertEqual(result["overall"]["paired"], {"unnecessary_blocks": 0, "false_promotions": 0})
        wrong_hash = {**oracle, "heldout_canonical_sha256": "0" * 64}
        with self.assertRaisesRegex(rds.StudyError, "different held-out"):
            rds.score(self.frozen, HELD, self.dev_raw, wrong_hash)

    def test_prospective_label_requires_a_separate_oracle(self):
        frozen, raw = freeze_raw(pinned(doc(DEV["incidents"], evidence="prospective")), PLAN_SHA)
        with self.assertRaisesRegex(rds.StudyError, "requires --oracle"):
            rds.score(frozen, HELD_PINNED, raw, None, PLAN)


class CommitmentTests(unittest.TestCase):
    """The plan digest is committed at freeze and checked against pinned held-out data at score."""

    def setUp(self):
        self.frozen, self.dev_raw = freeze_raw(DEV, PLAN_SHA)
        self.plain, self.plain_raw = freeze_raw(DEV)

    def committed(self, plan):
        """Freeze DEV with a commitment to this plan, whatever it contains."""
        return freeze_raw(DEV, rds.plan_digest(plan))[0]

    def test_digest_is_normalised_and_binds_ids_and_pins(self):
        shuffled = copy.deepcopy(PLAN)
        shuffled["incidents"].reverse()
        for inc in shuffled["incidents"]:
            inc["cases"].reverse()
        self.assertEqual(rds.plan_digest(shuffled), PLAN_SHA)
        repinned = copy.deepcopy(PLAN)
        repinned["incidents"][0]["cases"][0]["fixture_sha256"] = "0" * 64
        self.assertNotEqual(rds.plan_digest(repinned), PLAN_SHA)
        renamed = copy.deepcopy(PLAN)
        renamed["incidents"][0]["cases"][0]["id"] = "rsv-other"
        self.assertNotEqual(rds.plan_digest(renamed), PLAN_SHA)

    def test_plan_rejects_outcomes_and_missing_or_malformed_pins(self):
        bad = {
            "outcome in case": {**copy.deepcopy(PLAN), "incidents": [
                {**PLAN["incidents"][0], "cases": [{**PLAN["incidents"][0]["cases"][0], "baseline": True}]}]},
            "missing verifier": {**copy.deepcopy(PLAN), "incidents": [
                {**PLAN["incidents"][0], "cases": [{k: v for k, v in PLAN["incidents"][0]["cases"][0].items()
                                                    if k != "verifier_sha256"}]}]},
            "uppercase pin": {**copy.deepcopy(PLAN), "incidents": [
                {**PLAN["incidents"][0], "cases": [{**PLAN["incidents"][0]["cases"][0],
                                                    "fixture_sha256": "A" * 64}]}]},
            "wrong schema": {**copy.deepcopy(PLAN), "schema_version": "1"},
        }
        for name, obj in bad.items():
            with self.subTest(name), self.assertRaises(rds.StudyError):
                rds.plan_digest(obj)

    def test_freeze_commits_only_to_a_digest_and_prospective_requires_it(self):
        with self.assertRaisesRegex(rds.StudyError, "requires --holdout-plan-sha256"):
            freeze_raw(pinned(doc(DEV["incidents"], evidence="prospective")))
        with self.assertRaisesRegex(rds.StudyError, "SHA-256"):
            freeze_raw(DEV, "ABC")
        self.assertEqual(self.frozen["holdout_plan_sha256"], PLAN_SHA)
        self.assertNotIn("holdout_plan_sha256", self.plain)

    def test_freeze_output_contains_no_plan_ids_or_pins(self):
        reserved = {"incidents": [{"id": "rsv-inc", "workflow": "rsv-wf", "cases": [
            {"id": "rsv-case", **pin("rsv-case")}]}], "schema_version": 1}
        frozen, _ = freeze_raw(DEV, rds.plan_digest(reserved))
        text = rds.dump(frozen)
        for token in ("rsv-inc", "rsv-wf", "rsv-case", pin("rsv-case")["fixture_sha256"]):
            self.assertNotIn(token, text)

    def test_matching_plan_scores_and_records_commitment(self):
        result = rds.score(self.frozen, HELD_PINNED, self.dev_raw, None, PLAN)
        self.assertEqual(result["holdout_plan_sha256"], PLAN_SHA)
        self.assertEqual(result["overall"], rds.score(self.plain, HELD, self.plain_raw)["overall"])
        self.assertNotIn("holdout_plan_sha256", rds.score(self.plain, HELD, self.plain_raw))

    def test_swapped_plan_is_rejected(self):
        other = copy.deepcopy(PLAN)
        other["incidents"].pop()
        with self.assertRaisesRegex(rds.StudyError, "does not match the frozen commitment"):
            rds.score(self.frozen, HELD_PINNED, self.dev_raw, None, other)

    def test_substituted_plan_with_same_ids_and_different_pins_is_rejected(self):
        substituted = copy.deepcopy(PLAN)
        substituted["incidents"][0]["cases"][0]["verifier_sha256"] = "1" * 64
        with self.assertRaisesRegex(rds.StudyError, "does not match the frozen commitment"):
            rds.score(self.frozen, HELD_PINNED, self.dev_raw, None, substituted)
        # Even a freeze committed to the substituted plan fails the per-case pin check.
        frozen = self.committed(substituted)
        with self.assertRaisesRegex(rds.StudyError, "SHA-256 differs from plan"):
            rds.score(frozen, HELD_PINNED, self.dev_raw, None, substituted)

    def test_missing_coverage_is_rejected(self):
        no_case = copy.deepcopy(PLAN)
        no_case["incidents"][1]["cases"].pop()  # inc-b loses h5
        with self.assertRaisesRegex(rds.StudyError, "cases of incident 'inc-b' differ"):
            rds.score(self.committed(no_case), HELD_PINNED, self.dev_raw, None, no_case)
        no_incident = copy.deepcopy(PLAN)
        no_incident["incidents"].pop()
        with self.assertRaisesRegex(rds.StudyError, "incidents differ"):
            rds.score(self.committed(no_incident), HELD_PINNED, self.dev_raw, None, no_incident)

    def test_extra_coverage_is_rejected(self):
        extra = copy.deepcopy(PLAN)
        extra["incidents"][0]["cases"].append({"id": "h9", **pin("h9")})
        with self.assertRaisesRegex(rds.StudyError, "only in plan \\['h9'\\]"):
            rds.score(self.committed(extra), HELD_PINNED, self.dev_raw, None, extra)

    def test_workflow_mismatch_with_plan_is_rejected(self):
        wrong = copy.deepcopy(PLAN)
        wrong["incidents"][0]["workflow"] = "other"
        with self.assertRaisesRegex(rds.StudyError, "plan workflow differs"):
            rds.score(self.committed(wrong), HELD_PINNED, self.dev_raw, None, wrong)

    def test_committed_freeze_requires_plan_and_plan_requires_commitment(self):
        with self.assertRaisesRegex(rds.StudyError, "pass --holdout-plan"):
            rds.score(self.frozen, HELD_PINNED, self.dev_raw)
        with self.assertRaisesRegex(rds.StudyError, "no holdout-plan commitment"):
            rds.score(self.plain, HELD_PINNED, self.plain_raw, None, PLAN)

    def test_provenance_fields_follow_the_plan(self):
        with self.assertRaisesRegex(rds.StudyError, "missing keys"):
            rds.score(self.frozen, HELD, self.dev_raw, None, PLAN)
        with self.assertRaisesRegex(rds.StudyError, "unknown keys"):
            rds.score(self.plain, HELD_PINNED, self.plain_raw)

    def test_edited_commitment_is_rejected_by_recomputation(self):
        tampered = copy.deepcopy(self.frozen)
        tampered["holdout_plan_sha256"] = "1" * 64
        with self.assertRaisesRegex(rds.StudyError, "does not match the frozen commitment"):
            rds.score(tampered, HELD_PINNED, self.dev_raw, None, PLAN)
        dropped = copy.deepcopy(self.frozen)
        del dropped["holdout_plan_sha256"]
        with self.assertRaisesRegex(rds.StudyError, "no holdout-plan"):
            rds.score(dropped, HELD_PINNED, self.dev_raw, None, PLAN)

    def test_prospective_enrollment_scores_with_plan_and_oracle(self):
        frozen, raw = freeze_raw(pinned(doc(DEV["incidents"], evidence="prospective")), PLAN_SHA)
        held = rds.validate_study(HELD_PINNED, "heldout", provenance=True)
        oracle = {"schema_version": 1, "heldout_canonical_sha256": rds.sha256_hex(rds.canonical_bytes(held)),
                  "decisions": {"inc-a": "ship", "inc-b": "block"}}
        result = rds.score(frozen, HELD_PINNED, raw, oracle, PLAN)
        self.assertEqual((result["label"], result["contract_source"]), ("prospective", "supplied_oracle"))

    def test_renamed_development_fixture_cannot_enter_the_reserved_set(self):
        dev = pinned(doc(DEV["incidents"], evidence="prospective"))
        held = copy.deepcopy(HELD_PINNED)
        held["incidents"][0]["cases"][0]["fixture_sha256"] = pin("e1")["fixture_sha256"]
        plan = plan_of(held)
        frozen, raw = freeze_raw(dev, rds.plan_digest(plan))
        held = rds.validate_study(held, "heldout", provenance=True)
        oracle = {"schema_version": 1, "heldout_canonical_sha256": rds.sha256_hex(rds.canonical_bytes(held)),
                  "decisions": {"inc-a": "ship", "inc-b": "block"}}
        with self.assertRaisesRegex(rds.StudyError, "reuse development fixtures"):
            rds.score(frozen, held, raw, oracle, plan)


class CommitmentCliTests(unittest.TestCase):
    def test_commit_plan_then_freeze_then_score_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev, held, plan = root / "dev.json", root / "held.json", root / "plan.json"
            digest, frozen, out = root / "digest.json", root / "frozen.json", root / "result.json"
            dev.write_text(json.dumps(DEV), encoding="utf-8")
            held.write_text(json.dumps(HELD_PINNED), encoding="utf-8")
            plan.write_text(json.dumps(PLAN), encoding="utf-8")
            self.assertEqual(rds.main(["commit-plan", "--plan", str(plan), "--out", str(digest)]), 0)
            self.assertEqual(json.loads(digest.read_text(encoding="utf-8"))["holdout_plan_sha256"], PLAN_SHA)
            self.assertEqual(rds.main(["freeze", "--dev", str(dev), "--holdout-plan-sha256", PLAN_SHA,
                                       "--out", str(frozen)]), 0)
            self.assertEqual(rds.main(["score", "--frozen", str(frozen), "--heldout", str(held),
                                       "--dev", str(dev), "--holdout-plan", str(plan),
                                       "--out", str(out)]), 0)
            self.assertIn(PLAN_SHA, out.read_text(encoding="utf-8"))

    def test_prospective_freeze_without_commitment_exits_2_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev, out = root / "dev.json", root / "frozen.json"
            dev.write_text(json.dumps(pinned(doc(DEV["incidents"], evidence="prospective"))), encoding="utf-8")
            self.assertEqual(rds.main(["freeze", "--dev", str(dev), "--out", str(out)]), 2)
            self.assertFalse(out.exists())


class FenceTests(unittest.TestCase):
    """The frozen artifact is the fence between development and held-out data."""

    def setUp(self):
        self.frozen, self.dev_raw = freeze_raw(DEV)

    def test_edited_decision_is_rejected(self):
        tampered = copy.deepcopy(self.frozen)
        tampered["incidents"][0]["decisions"]["paired"] = "block"
        with self.assertRaisesRegex(rds.StudyError, "edited"):
            rds.score(tampered, HELD, self.dev_raw)

    def test_edited_development_is_rejected_by_hash(self):
        tampered = copy.deepcopy(self.frozen)
        tampered["development"]["incidents"][0]["cases"][0]["baseline"] = False
        with self.assertRaisesRegex(rds.StudyError, "canonical_sha256"):
            rds.score(tampered, HELD, self.dev_raw)

    def test_recomputed_forgery_conflicts_with_original_development_contents(self):
        changed = copy.deepcopy(self.frozen["development"])
        changed["incidents"][0]["cases"][0]["baseline"] = False
        tampered = rds.build_frozen(changed, self.frozen["input_sha256"])
        with self.assertRaisesRegex(rds.StudyError, "contents do not match"):
            rds.score(tampered, HELD, self.dev_raw)

    def test_edited_counts_with_hash_left_intact_is_rejected(self):
        tampered = copy.deepcopy(self.frozen)
        tampered["incidents"][1]["baseline_pass"] = 99
        with self.assertRaisesRegex(rds.StudyError, "edited"):
            rds.score(tampered, HELD, self.dev_raw)

    def test_wrong_dev_file_is_rejected(self):
        with self.assertRaisesRegex(rds.StudyError, "input_sha256"):
            rds.score(self.frozen, HELD, b"{}")

    def test_absent_fence_is_rejected(self):
        with self.assertRaisesRegex(rds.StudyError, "cannot read"):
            rds.read_json("/nonexistent/frozen.json")

    def test_wrong_stage_and_missing_key_are_rejected(self):
        wrong = copy.deepcopy(self.frozen)
        wrong["stage"] = "score"
        with self.assertRaisesRegex(rds.StudyError, "stage"):
            rds.score(wrong, HELD, self.dev_raw)
        missing = copy.deepcopy(self.frozen)
        del missing["input_sha256"]
        with self.assertRaisesRegex(rds.StudyError, "missing"):
            rds.score(missing, HELD, self.dev_raw)

    def test_malformed_fence_values_are_rejected(self):
        bad = copy.deepcopy(self.frozen)
        bad["input_sha256"] = "ABC"
        with self.assertRaisesRegex(rds.StudyError, "SHA-256"):
            rds.score(bad, HELD, self.dev_raw)
        bad = copy.deepcopy(self.frozen)
        bad["extra"] = True
        with self.assertRaisesRegex(rds.StudyError, "unknown"):
            rds.score(bad, HELD, self.dev_raw)


class CliTests(unittest.TestCase):
    def test_freeze_then_score_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev, held = root / "dev.json", root / "held.json"
            frozen, out = root / "frozen.json", root / "result.json"
            dev.write_text(json.dumps(DEV), encoding="utf-8")
            held.write_text(json.dumps(HELD), encoding="utf-8")
            self.assertEqual(rds.main(["freeze", "--dev", str(dev), "--out", str(frozen)]), 0)
            args = ["score", "--frozen", str(frozen), "--heldout", str(held), "--dev", str(dev), "--out", str(out)]
            self.assertEqual(rds.main(args), 0)
            first = out.read_text(encoding="utf-8")
            self.assertEqual(rds.main(args), 0)
            self.assertEqual(out.read_text(encoding="utf-8"), first)
            self.assertNotIn(tmp, first)  # output carries no paths

    def test_absent_fence_exits_2_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            held = root / "held.json"
            held.write_text(json.dumps(HELD), encoding="utf-8")
            out = root / "never.json"
            code = rds.main(["score", "--frozen", str(root / "absent.json"), "--heldout", str(held),
                             "--out", str(out)])
            self.assertEqual(code, 2)
            self.assertFalse(out.exists())

    def test_study_code_has_no_network_or_model_imports(self):
        source = Path(rds.__file__).read_text(encoding="utf-8")
        for name in ("socket", "urllib", "http", "requests", "anthropic", "openai", "subprocess"):
            self.assertNotRegex(source, rf"(?m)^\s*(import|from)\s+{name}\b")

    def test_symlink_fifo_inputs_and_symlink_outputs_rejected_without_clobbering_tmp(self):
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dev = root / "real_dev.json"
            real_dev.write_text(json.dumps(DEV), encoding="utf-8")
            sym_dev = root / "sym_dev.json"
            sym_dev.symlink_to(real_dev)
            fifo_dev = root / "fifo_dev.json"
            os.mkfifo(fifo_dev)

            with self.assertRaises(rds.StudyError):
                rds.read_json(sym_dev)
            with self.assertRaises(rds.StudyError):
                rds.read_json(fifo_dev)
            self.assertEqual(rds.main(["freeze", "--dev", str(sym_dev)]), 2)
            self.assertEqual(rds.main(["freeze", "--dev", str(fifo_dev)]), 2)

            # Symlink --out rejected with exit 2 and target untouched.
            victim = root / "victim.json"
            victim.write_text("KEEP", encoding="utf-8")
            sym_out = root / "out.json"
            sym_out.symlink_to(victim)
            self.assertEqual(rds.main(["freeze", "--dev", str(real_dev), "--out", str(sym_out)]), 2)
            self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP")

            # Pre-existing predictable "<out>.tmp" symlink must NOT be followed or clobbered!
            real_out = root / "frozen.json"
            predictable_tmp = root / "frozen.json.tmp"
            predictable_tmp.symlink_to(victim)
            self.assertEqual(rds.main(["freeze", "--dev", str(real_dev), "--out", str(real_out)]), 0)
            self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP")
            self.assertTrue(real_out.is_file())


if __name__ == "__main__":
    unittest.main()
