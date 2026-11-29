"""Shared comparable identity and field-level diffs for the layer-interaction routing reports.

The offline replay and the live run both build their identity with ``comparable_identity``
from the objects they actually used, so ``--check`` compares the same canonical inputs.
Stdlib only: no model code is imported here.
"""
import json

IDENTITY_FIELDS = {
    "cases": list, "seeds": list, "budget": dict, "prompts": dict, "manifest_sha256": str,
    "skills": dict, "models": dict, "workers": dict, "pools": dict, "route": dict,
}
DISPATCH_FIELDS = {"case", "seed", "observation", "pool", "verdict", "blocked_attempts", "unauthorized_commits"}


def identity_slots(identity):
    """Read the declared slot order, rejecting absent or incomplete provenance."""
    if not isinstance(identity, dict):
        raise ValueError("no identity; regenerate the routing report")
    invalid = [key for key, kind in IDENTITY_FIELDS.items() if not isinstance(identity.get(key), kind)]
    if invalid:
        raise ValueError(f"incomplete identity fields: {', '.join(invalid)}")
    cases, seeds = identity["cases"], identity["seeds"]
    if not cases or not seeds or any(not isinstance(case, dict) or not isinstance(case.get("name"), str)
                                     for case in cases) or any(type(seed) is not int for seed in seeds):
        raise ValueError("identity must declare named cases and integer seeds")
    slots = [(case["name"], seed) for case in cases for seed in seeds]
    if len(set(slots)) != len(slots):
        raise ValueError("identity contains duplicate case/seed slots")
    return slots


def evidence_errors(scenario, slots):
    errors = []
    fault = scenario.get("scenario")
    if not isinstance(fault, dict) or set(fault) != {"lost", "capacity"} or not isinstance(fault["lost"], dict):
        errors.append("missing or invalid scenario evidence")
    rows = scenario.get("dispatch")
    if not isinstance(rows, list) or any(not isinstance(row, dict) or not DISPATCH_FIELDS <= row.keys()
                                         for row in rows):
        errors.append("missing or invalid dispatch evidence")
    elif slots is not None and [(row["case"], row["seed"]) for row in rows] != slots:
        errors.append("dispatch evidence does not cover the declared case/seed slots in order")
    return errors


def comparable_identity(*, cases, seeds, config, spec, swarm):
    """Inputs that decide which pool serves each slot and with what settings, as plain JSON data.

    ``config`` is the loaded layer config after the prompt suffix, tool descriptions and
    max_calls were applied; ``spec`` is the handoff spec; ``swarm`` is the routing spec.
    """
    models = sorted({settings["model"] for settings in swarm.workers.values()})
    identity = {
        "cases": list(cases),
        "seeds": list(seeds),
        "budget": config["budget"],
        "prompts": config["prompts"],
        "manifest_sha256": config["manifest_sha256"],
        "skills": {name: {"target": layer["target"], "sha256": layer["sha256"]}
                   for name, layer in config["resolved_layers"].items()},
        "models": {name: spec[name] for name in models},
        "workers": swarm.workers,
        "pools": swarm.pools,
        "route": {"default": swarm.default, "revoked_specialists": list(swarm.specialists)},
    }
    # Round-trip through JSON so tuples, key order and int/str keys match what a report file holds.
    return json.loads(json.dumps(identity, sort_keys=True))


def _show(value, limit=160):
    text = json.dumps(value, sort_keys=True)
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _item_label(item, index):
    if isinstance(item, dict) and "case" in item and "seed" in item:
        return f"{item['case']}/{item['seed']}"
    return str(index)


def diff_paths(online, offline, path):
    """Field-level differences as ``path: online=... offline=...`` lines, in stable order.

    Lists are compared by position and labelled by case/seed when the items carry them.
    Types must match too, so 1 and True are different values.
    """
    if isinstance(online, dict) and isinstance(offline, dict):
        found = []
        for key in sorted(set(online) | set(offline), key=str):
            child = f"{path}.{key}"
            if key not in offline:
                found.append(f"{child}: only in online")
            elif key not in online:
                found.append(f"{child}: only in offline")
            else:
                found += diff_paths(online[key], offline[key], child)
        return found
    if isinstance(online, list) and isinstance(offline, list):
        found = []
        if len(online) != len(offline):
            found.append(f"{path}: length online={len(online)} offline={len(offline)}")
        for index, (ours, theirs) in enumerate(zip(online, offline)):
            found += diff_paths(ours, theirs, f"{path}[{_item_label(ours, index)}]")
        return found
    if type(online) is not type(offline) or online != offline:
        return [f"{path}: online={_show(online)} offline={_show(offline)}"]
    return []
