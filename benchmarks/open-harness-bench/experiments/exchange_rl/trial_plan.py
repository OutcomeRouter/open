"""Enumerate a baseline, declared single edits, and selected interactions."""
from hashlib import sha256
import json


def compile_trials(spec):
    baseline, edits = spec["baseline"], spec["edits"]
    if spec["version"] != 1:
        raise ValueError("Trial plan must declare version 1")
    for name, patch in edits.items():
        if len(patch) != 1 or not patch.keys() <= baseline.keys() or all(
            baseline[key] == value for key, value in patch.items()
        ):
            raise ValueError(f"Edit {name!r} must change one declared setting")

    groups = [(), *((name,) for name in edits)]
    for a, b in spec["interactions"]:
        if a not in edits or b not in edits or edits[a].keys() & edits[b].keys():
            raise ValueError(f"Interaction {a!r}, {b!r} must change different settings")
        groups.append((a, b))

    fingerprints, candidates = set(), []
    for group in groups:
        settings = dict(baseline)
        for name in group:
            settings.update(edits[name])
        digest = sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
        if digest in fingerprints:
            continue
        fingerprints.add(digest)
        candidates.append({"edits": list(group), "settings": settings, "sha256": digest})
    return candidates
