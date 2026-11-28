"""Part 2: cost of swapping one shared binding, flat per-pool copies vs versioned definitions + references.

Synthetic manifests at several N. Both representations resolve to the same worker configs. No model runs.
"""
import copy
import hashlib
import json

SCALES = (10, 100, 1000, 10000)
DIGEST_OLD = "sha256:49435d8111a4ae5c4bccccf47a5ce3a424f4a104b28ac92da9d921812a57e57f"  # layer_lock_demo.yaml
DIGEST_NEW = "sha256:" + hashlib.sha256(b"receipt-recovery:synthetic-v2").hexdigest()  # synthetic
UPGRADE = {"id": "mlx-community/Qwen3-4B-Instruct-2507-4bit", "revision": "50d427756c6b1b2fe0c0a10f67fbda1fc8e82c1b"}
DEPLOYED = {"id": "mlx-community/Qwen3-1.7B-4bit", "revision": "3b1b1768f8f8cf8351c712464f906e86c2b8269e"}
DEFINITIONS = {  # shared capability definitions, each with one skill binding
    "worker-a": {"model": UPGRADE, "action_decoder": "constrained", "action_filter": "state-aware",
                 "carry_prefix_history": False, "skill": {"receipt-recovery": DIGEST_OLD}},
    "worker-b": {"model": DEPLOYED, "action_decoder": "bare", "action_filter": None,
                 "carry_prefix_history": True, "skill": {"receipt-recovery": DIGEST_OLD}},
    "worker-c": {"model": UPGRADE, "action_decoder": "bare", "action_filter": None,
                 "carry_prefix_history": True, "skill": {"receipt-recovery": DIGEST_OLD}},
}


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def pool_names(n):
    return [f"pool-{i:05d}" for i in range(n)]


def def_of(i):
    return list(DEFINITIONS)[i % 3]


def targets(n):
    return {i for i in range(n) if i % 10 == 0}  # precisely scoped subset: every tenth pool


def layout(i):
    return {"zone": f"z{i % 5}", "replicas": 1 + i % 4}


def with_skill(worker, digest):
    worker = copy.deepcopy(worker)
    worker["skill"]["receipt-recovery"] = digest
    return worker


def flat_scale(n):
    return {"version": 1, "pools": {nm: {"layout": layout(i), "worker": copy.deepcopy(DEFINITIONS[def_of(i)])}
                                    for i, nm in enumerate(pool_names(n))}}


def ref_scale(n):
    return {"version": 1, "definitions": {k + "@1": copy.deepcopy(v) for k, v in DEFINITIONS.items()},
            "pools": {nm: {"layout": layout(i), "definition": def_of(i) + "@1"} for i, nm in enumerate(pool_names(n))}}


def resolve_bytes(manifest):
    """Canonical bytes of each pool's resolved worker (capability plus layout) in either representation."""
    defs = manifest.get("definitions", {})
    return {nm: canon({"layout": p["layout"], "worker": defs[p["definition"]] if "definition" in p else p["worker"]})
            for nm, p in manifest["pools"].items()}


def apply_patch(doc, ops):
    """RFC 6902 add/replace on object paths only; the same vocabulary for both representations."""
    doc = json.loads(canon(doc))
    for op in ops:
        *parents, last = op["path"].split("/")[1:]
        node = doc
        for key in parents:
            node = node[key]
        if op["op"] not in ("add", "replace") or (op["op"] == "replace" and last not in node):
            raise ValueError(f"Invalid op {op['op']} at {op['path']}")
        node[last] = op["value"]
    return doc


def swap_row(n):
    names, hit = pool_names(n), targets(n)
    nontarget = [nm for i, nm in enumerate(names) if i not in hit]
    flat0, ref0 = flat_scale(n), ref_scale(n)
    flat_ops = [{"op": "replace", "path": f"/pools/{names[i]}/worker/skill/receipt-recovery", "value": DIGEST_NEW}
                for i in sorted(hit)]
    used = sorted({def_of(i) for i in hit})
    ref_ops = [{"op": "add", "path": f"/definitions/{d}@2", "value": with_skill(DEFINITIONS[d], DIGEST_NEW)} for d in used]
    ref_ops += [{"op": "replace", "path": f"/pools/{names[i]}/definition", "value": f"{def_of(i)}@2"} for i in sorted(hit)]
    flat1, ref1 = apply_patch(flat0, flat_ops), apply_patch(ref0, ref_ops)
    expected = {names[i]: canon({"layout": layout(i), "worker": with_skill(DEFINITIONS[def_of(i)], DIGEST_NEW)
                                 if i in hit else DEFINITIONS[def_of(i)]}) for i in range(n)}
    before_f, before_r = resolve_bytes(flat0), resolve_bytes(ref0)
    after_f, after_r = resolve_bytes(flat1), resolve_bytes(ref1)
    # Negative control: mutate the shared definition in place (no copy-on-write) and count leaked non-targets.
    leaky = ref_scale(n)
    pre = resolve_bytes(leaky)
    leaky["definitions"]["worker-a@1"]["skill"]["receipt-recovery"] = DIGEST_NEW
    post = resolve_bytes(leaky)
    same_records = all(canon(flat0["pools"][nm]) == canon(flat1["pools"][nm])
                       and canon(ref0["pools"][nm]) == canon(ref1["pools"][nm]) for nm in nontarget)
    return {"pools": n, "targets": len(hit),
            "manifest_bytes": {"flat": len(canon(flat0)), "ref": len(canon(ref0))},
            "pool_records_touched": {"flat": len(hit), "ref": len(hit)},
            "definition_records_added": {"flat": 0, "ref": len(used)},
            "patch_bytes": {"flat": len(canon(flat_ops)), "ref": len(canon(ref_ops))},
            "match_before": before_f == before_r,
            "match_after": after_f == after_r == expected,
            "nontarget_records_identical": same_records,
            "nontarget_resolved_identical": all(before_f[nm] == after_f[nm] and before_r[nm] == after_r[nm]
                                                for nm in nontarget),
            "in_place_leaked_nontargets": sum(pre[nm] != post[nm] for nm in nontarget)}
