import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orbench.harness_layers import LayerError, resolve_layers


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


if __name__ == "__main__":
    unittest.main()
