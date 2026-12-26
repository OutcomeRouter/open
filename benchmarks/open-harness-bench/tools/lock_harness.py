"""Resolve local harness layer names to ordered content digests."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from orbench.harness_layers import LayerError, load_layer_manifest, resolve_layers
from orbench.provenance import _read_regular_file


def load_lock(path):
    try:
        source, _ = _read_regular_file(Path(path))
    except ValueError as exc:
        raise LayerError(str(exc)) from exc
    manifest = load_layer_manifest(source)
    if not isinstance(manifest, dict) or type(manifest.get("version")) is not int or manifest["version"] != 1:
        raise LayerError("harness manifest must declare version 1")
    actors = manifest.get("actor_models", {})
    if not isinstance(actors, dict):
        raise LayerError("actor_models must be a mapping")
    artifacts, bindings = resolve_layers(path.parent, manifest.get("layers"), manifest.get("bindings"),
                                         actor_models=actors)
    models = {actor: {"id": value["id"].strip(), "revision": value["revision"].strip().lower()}
              for actor, value in actors.items()}
    layers = {name: {key: layer[key] for key in ("kind", "digest", "size", "base_model") if key in layer}
              for name, layer in artifacts.items()}
    slots = {target: [layers[name] for name in names] for target, names in manifest["bindings"].items()}
    return {
        "version": 1,
        "manifest_digest": f"sha256:{sha256(source).hexdigest()}",
        "layers": layers,
        "bindings": bindings,
        **({"actor_models": models} if models else {}),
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
            old_models, models = baseline.get("actor_models", {}), lock.get("actor_models", {})
            lock["changed_models"] = {
                actor: {"before": old_models.get(actor), "after": models.get(actor)}
                for actor in sorted(old_models.keys() | models.keys())
                if old_models.get(actor) != models.get(actor)
            }
    except (LayerError, OSError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(lock, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
