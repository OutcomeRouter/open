import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orbench.harness_layers import LayerError, load_layer_manifest, resolve_layers


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class HarnessLayersTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        (self.dir / "layers").mkdir()
        self.skill = b"Recover the receipt before committing.\n"
        (self.dir / "layers" / "receipt-recovery.md").write_bytes(self.skill)
        (self.dir / "layers" / "guard.md").write_bytes(b"Never skip confirm.\n")

    def tearDown(self):
        self._tmp.cleanup()

    def test_same_artifact_bound_to_several_actors(self):
        layers = {"receipt-recovery": {"kind": "skill", "artifact": "layers/receipt-recovery.md"}}
        bindings = {"agent.instructions": ["receipt-recovery"], "judge.instructions": ["receipt-recovery"]}
        artifacts, locked = resolve_layers(self.dir, layers, bindings)
        digest = "sha256:" + _sha(self.skill)
        self.assertEqual(artifacts["receipt-recovery"]["digest"], digest)
        self.assertEqual(artifacts["receipt-recovery"]["kind"], "skill")
        self.assertEqual(artifacts["receipt-recovery"]["size"], len(self.skill))
        self.assertEqual(artifacts["receipt-recovery"]["bytes"], self.skill)
        self.assertEqual(locked, {"agent.instructions": [digest], "judge.instructions": [digest]})

    def test_binding_order_is_preserved(self):
        layers = {
            "receipt-recovery": {"kind": "skill", "artifact": "layers/receipt-recovery.md"},
            "guard": {"kind": "skill", "artifact": "layers/guard.md"},
        }
        bindings = {"agent.instructions": ["guard", "receipt-recovery"]}
        _, locked = resolve_layers(self.dir, layers, bindings)
        self.assertEqual(
            locked["agent.instructions"],
            ["sha256:" + _sha(b"Never skip confirm.\n"), "sha256:" + _sha(self.skill)],
        )

    def test_wrong_digest_fails_closed(self):
        layers = {
            "receipt-recovery": {
                "kind": "skill",
                "artifact": "layers/receipt-recovery.md",
                "digest": "sha256:" + "0" * 64,
            }
        }
        with self.assertRaisesRegex(LayerError, "digest mismatch"):
            resolve_layers(self.dir, layers, {"agent.instructions": ["receipt-recovery"]})

    def test_correct_digest_accepted_with_or_without_prefix(self):
        for digest in (_sha(self.skill), "sha256:" + _sha(self.skill)):
            layers = {
                "receipt-recovery": {
                    "kind": "skill",
                    "artifact": "layers/receipt-recovery.md",
                    "digest": digest,
                }
            }
            artifacts, _ = resolve_layers(self.dir, layers, {})
            self.assertIn("receipt-recovery", artifacts)

    def test_traversal_outside_manifest_dir_is_rejected(self):
        outside = self.dir.parent / (self.dir.name + "-secret.md")
        outside.write_bytes(b"secret")
        self.addCleanup(outside.unlink)
        for rel in (f"../{outside.name}", str(outside)):
            layers = {"x": {"kind": "skill", "artifact": rel}}
            with self.assertRaises(LayerError):
                resolve_layers(self.dir, layers, {})

    def test_symlink_escape_is_rejected(self):
        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        target = Path(outside_dir.name) / "evil.md"
        target.write_bytes(b"secret")
        link = self.dir / "layers" / "link.md"
        os.symlink(target, link)
        layers = {"x": {"kind": "skill", "artifact": "layers/link.md"}}
        with self.assertRaisesRegex(LayerError, "escapes manifest directory"):
            resolve_layers(self.dir, layers, {})

    def test_unknown_layer_in_binding_fails(self):
        layers = {"guard": {"kind": "skill", "artifact": "layers/guard.md"}}
        with self.assertRaisesRegex(LayerError, "unknown layer"):
            resolve_layers(self.dir, layers, {"agent.instructions": ["missing"]})

    def test_duplicate_name_within_slot_fails(self):
        layers = {"guard": {"kind": "skill", "artifact": "layers/guard.md"}}
        with self.assertRaisesRegex(LayerError, "duplicate"):
            resolve_layers(self.dir, layers, {"agent.instructions": ["guard", "guard"]})

    def test_malformed_definitions_fail(self):
        bad_layers = [
            {"x": "layers/guard.md"},
            {"x": {"kind": "skill"}},
            {"x": {"kind": "", "artifact": "layers/guard.md"}},
            {"x": {"kind": "skill", "artifact": "layers/guard.md", "extra": 1}},
            {"x": {"kind": "skill", "artifact": "layers/guard.md", "digest": "abc"}},
            {"x": {"kind": "skill", "artifact": "layers/missing.md"}},
        ]
        for layers in bad_layers:
            with self.subTest(layers=layers):
                with self.assertRaises(LayerError):
                    resolve_layers(self.dir, layers, {})

    def test_malformed_bindings_fail(self):
        layers = {"guard": {"kind": "skill", "artifact": "layers/guard.md"}}
        for bindings in ({"agent.instructions": "guard"}, {"agent.instructions": [1]}, ["guard"]):
            with self.subTest(bindings=bindings):
                with self.assertRaises(LayerError):
                    resolve_layers(self.dir, layers, bindings)

    def test_duplicate_slot_yaml_key_is_rejected(self):
        source = (
            "layers:\n"
            "  guard: {kind: skill, artifact: layers/guard.md}\n"
            "bindings:\n"
            "  agent.instructions: [guard]\n"
            "  agent.instructions: []\n"
        )
        for raw in (source, source.encode()):
            with self.subTest(type=type(raw).__name__):
                with self.assertRaisesRegex(LayerError, "duplicate YAML mapping key"):
                    load_layer_manifest(raw)

    def test_manifest_loads_from_bytes_and_str(self):
        source = "layers: {guard: {kind: skill, artifact: layers/guard.md}}\nbindings: {}\n"
        self.assertEqual(load_layer_manifest(source), load_layer_manifest(source.encode()))
        self.assertEqual(load_layer_manifest(source)["bindings"], {})

    def test_non_mapping_or_invalid_yaml_manifest_fails(self):
        for raw in ("- a\n- b\n", "layers: [unclosed\n"):
            with self.subTest(raw=raw):
                with self.assertRaises(LayerError):
                    load_layer_manifest(raw)

    def _lora(self, revision=None, base_model=True):
        # Adapter bytes are only hashed; no model is loaded or called.
        (self.dir / "layers" / "adapter.safetensors").write_bytes(b"adapter-bytes")
        definition = {"kind": "lora", "artifact": "layers/adapter.safetensors"}
        if base_model:
            definition["base_model"] = {
                "id": "org/base-7b",
                "revision": revision or "a" * 40,
            }
        return {"adapter": definition}

    def test_matching_lora_bound_to_two_actors(self):
        layers = self._lora()
        actors = {
            "agent": {"id": "org/base-7b", "revision": "a" * 40},
            "judge": {"id": "org/base-7b", "revision": "A" * 40},
        }
        bindings = {"agent.instructions": ["adapter"], "judge.instructions": ["adapter"]}
        artifacts, locked = resolve_layers(self.dir, layers, bindings, actor_models=actors)
        digest = "sha256:" + _sha(b"adapter-bytes")
        self.assertEqual(artifacts["adapter"]["base_model"], {"id": "org/base-7b", "revision": "a" * 40})
        self.assertEqual(artifacts["adapter"]["kind"], "lora")
        self.assertEqual(locked, {"agent.instructions": [digest], "judge.instructions": [digest]})

    def test_lora_base_model_mismatch_is_rejected(self):
        layers = self._lora()
        for actor_model in (
            {"id": "org/other-7b", "revision": "a" * 40},
            {"id": "org/base-7b", "revision": "b" * 40},
        ):
            with self.subTest(actor_model=actor_model):
                with self.assertRaisesRegex(LayerError, "base model mismatch"):
                    resolve_layers(
                        self.dir, layers, {"agent.instructions": ["adapter"]},
                        actor_models={"agent": actor_model},
                    )

    def test_lora_bound_actor_missing_from_actor_models_is_rejected(self):
        layers = self._lora()
        with self.assertRaisesRegex(LayerError, "no entry for actor 'judge'"):
            resolve_layers(
                self.dir, layers, {"judge.instructions": ["adapter"]},
                actor_models={"agent": {"id": "org/base-7b", "revision": "a" * 40}},
            )
        with self.assertRaisesRegex(LayerError, "no entry for actor"):
            resolve_layers(self.dir, layers, {"agent.instructions": ["adapter"]})

    def test_lora_slot_without_actor_prefix_is_rejected(self):
        layers = self._lora()
        with self.assertRaisesRegex(LayerError, "<actor>.<slot>"):
            resolve_layers(
                self.dir, layers, {"instructions": ["adapter"]},
                actor_models={"agent": {"id": "org/base-7b", "revision": "a" * 40}},
            )

    def test_mutable_revision_alias_is_rejected(self):
        for revision in ("main", "latest", "a" * 12, "sha256:" + "a" * 63, "a" * 39 + "g"):
            layers = self._lora(revision=revision)
            with self.subTest(revision=revision):
                with self.assertRaisesRegex(LayerError, "revision must be"):
                    resolve_layers(self.dir, layers, {})

    def test_mutable_revision_in_actor_models_is_rejected(self):
        with self.assertRaisesRegex(LayerError, "revision must be"):
            resolve_layers(
                self.dir, {}, {},
                actor_models={"agent": {"id": "org/base-7b", "revision": "main"}},
            )

    def test_sha256_revision_is_accepted(self):
        revision = "sha256:" + "c" * 64
        layers = self._lora(revision=revision)
        actors = {"agent": {"id": "org/base-7b", "revision": revision}}
        artifacts, _ = resolve_layers(self.dir, layers, {"agent.instructions": ["adapter"]}, actor_models=actors)
        self.assertEqual(artifacts["adapter"]["base_model"]["revision"], revision)

    def test_lora_without_base_model_is_rejected(self):
        with self.assertRaisesRegex(LayerError, "requires base_model"):
            resolve_layers(self.dir, self._lora(base_model=False), {})

    def test_base_model_on_non_lora_layer_is_rejected(self):
        layers = {"guard": {"kind": "skill", "artifact": "layers/guard.md",
                            "base_model": {"id": "org/base-7b", "revision": "a" * 40}}}
        with self.assertRaisesRegex(LayerError, "only allowed for kind lora"):
            resolve_layers(self.dir, layers, {})

    def test_ordinary_slots_stay_valid_without_actor_models(self):
        layers = {"guard": {"kind": "skill", "artifact": "layers/guard.md"}}
        artifacts, locked = resolve_layers(self.dir, layers, {"agent.instructions": ["guard"]})
        self.assertNotIn("base_model", artifacts["guard"])
        self.assertEqual(locked["agent.instructions"], ["sha256:" + _sha(b"Never skip confirm.\n")])


if __name__ == "__main__":
    unittest.main()
