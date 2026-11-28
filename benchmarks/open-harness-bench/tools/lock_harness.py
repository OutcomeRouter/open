"""Resolve local harness layer names to ordered content digests."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orbench.harness_layers import LayerError, resolve_layers


def load_lock(path):
    source = path.read_bytes()
    manifest = yaml.safe_load(source)
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] != 1:
        raise LayerError("harness manifest must declare version 1")
    artifacts, bindings = resolve_layers(path.parent, manifest.get("layers"), manifest.get("bindings"))
    layers = {name: {key: layer[key] for key in ("kind", "digest", "size")}
              for name, layer in artifacts.items()}
    slots = {
        target: [{"kind": layers[name]["kind"], "digest": layers[name]["digest"]} for name in names]
        for target, names in manifest["bindings"].items()
    }
    return {
        "version": 1,
        "manifest_digest": f"sha256:{sha256(source).hexdigest()}",
        "layers": layers,
        "bindings": bindings,
    }, slots


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--against", type=Path, help="report effective slot changes from this manifest")
    args = parser.parse_args()
    try:
        lock, slots = load_lock(args.manifest)
        if args.against:
            baseline, old_slots = load_lock(args.against)
            lock["baseline_digest"] = baseline["manifest_digest"]
            lock["changed_bindings"] = {}
            for target in sorted(slots.keys() | old_slots.keys()):
                before, after = old_slots.get(target, []), slots.get(target, [])
                if before != after:
                    lock["changed_bindings"][target] = {"before": before, "after": after}
    except (LayerError, OSError, yaml.YAMLError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(lock, indent=2))


if __name__ == "__main__":
    main()
