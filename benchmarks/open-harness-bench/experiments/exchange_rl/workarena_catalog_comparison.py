"""Run WorkArena's catalog validator against two in-memory request histories.

This isolates the upstream validator. The browser and ServiceNow API are stubs.
Pass service_catalog.py from the pinned upstream repository as the first argument.
"""
import argparse
import ast
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from urllib import parse

UPSTREAM_REVISION = "e885130962f61fb64ac305497996a46cfc7d18f0"
SOURCE_SHA256 = "dce0f71271d3f385bee5af3952fff645feb72b397d9c05ebae872cad7f62bb21"


def run(source, request_ids):
    tree = ast.parse(source)
    owner = next(node for node in tree.body
                 if isinstance(node, ast.ClassDef) and node.name == "OrderHardwareTask")
    validator = next(node for node in owner.body
                     if isinstance(node, ast.FunctionDef) and node.name == "validate")
    option_match = next(node for node in tree.body
                        if isinstance(node, ast.FunctionDef) and node.name == "option_match_heuristic")
    item = {"short_description": "Developer laptop", "quantity": "1", "options": {}}
    requests = {request_id: {"items": [deepcopy(item)]} for request_id in request_ids}
    reads = []

    def get_request_by_id(instance, sysid):
        reads.append(sysid)
        return requests.get(sysid)

    namespace = {
        "Page": object, "parse": parse, "sleep": lambda _: None,
        "get_request_by_id": get_request_by_id,
    }
    exec(compile(ast.Module(body=[validator, option_match], type_ignores=[]),
                 "<upstream WorkArena validator>", "exec"), namespace)
    task = SimpleNamespace(instance=None, short_description=item["short_description"],
                           quantity=1, requested_configuration={})
    page = SimpleNamespace(evaluate=lambda _: "https://example.test/?sysparm_sys_id=request-b")
    score, done, _, _ = namespace["validate"](task, page, [])
    return {
        "request_creations": request_ids, "upstream_request_reads": reads,
        "upstream_score": score, "upstream_done": done,
        "extended_pass": score == 1 and len(request_ids) == 1,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("upstream_source", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    source = args.upstream_source.read_bytes()
    if sha256(source).hexdigest() != SOURCE_SHA256:
        parser.error("service_catalog.py does not match the pinned upstream revision")
    report = {
        "upstream_revision": UPSTREAM_REVISION,
        "scope": "Upstream validator with in-memory browser and ServiceNow stubs",
        "single_submission": run(source, ["request-b"]),
        "duplicate_submission": run(source, ["request-a", "request-b"]),
    }
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
