#!/usr/bin/env python3
"""Route the frozen upgrade-repair release through a local OutcomeRouter checkout.

Two scripted workers propose exact frozen variants from
results/upgrade-repair-handoff.json:

  no-change    $0.01  proposes unchanged_upgrade, which fails the release gate
  state-aware  $0.02  proposes repair_agent, which passes the release gate

The withheld check re-scores the pinned saved tool actions with
experiments/exchange_rl/upgrade_repair.rescore and accepts only a candidate equal
to a frozen variant that passes the gate. Nothing calls a model or the network:
workers copy JSON and the gate replays saved trajectories.

Usage:
    python tools/route_release_demo.py --router /path/to/outcomerouter.py --out result.json

Requires pyyaml. The run uses a temporary OUTCOMEROUTER_HOME and a temporary
spec folder, and writes only the --out file. The output has no paths.
"""

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

BENCH_ROOT = Path(__file__).resolve().parents[1]
REPORT = BENCH_ROOT / "results" / "upgrade-repair-handoff.json"
RESCORE_DIR = BENCH_ROOT / "experiments" / "exchange_rl"
REPORT_SHA256 = "cb3a26348f9f430458d72b2625ddce48ac4457ff2c27d92c822a3022dce63afc"
GATE_CHECK = "independently replayed release gate"
WORKERS = [  # (worker name, frozen variant it proposes, configured price per attempt)
    ("no-change", "unchanged_upgrade", 0.01),
    ("state-aware", "repair_agent", 0.02),
]
EXPECTED_VERDICTS = {"no-change": False, "state-aware": True}

WORKER_SRC = """import shutil, sys
shutil.copyfile(sys.argv[1], "candidate.json")
"""

VERIFY_SRC = """import hashlib, json, sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path[:0] = [__RESCORE_DIR__, __BENCH_ROOT__]
from upgrade_repair import rescore

report_bytes = Path(__REPORT__).read_bytes()
if hashlib.sha256(report_bytes).hexdigest() != __SHA__:
    raise SystemExit("pinned release-run fixture changed")
original = json.loads(report_bytes)
scored = rescore(original, original["experiment"]["release_gate"])
eligible = [name for name, checks in scored["release_gate"]["passes"].items() if all(checks.values())]
candidate = json.loads(Path("candidate.json").read_text())
if not any(candidate == scored["frozen_variants"][name] for name in eligible):
    raise SystemExit("candidate failed held-out gate")
"""


def fail(message):
    sys.exit(f"route_release_demo: {message}")


def require_pyyaml():
    try:
        import yaml  # noqa: F401  (the release gate's replay code imports it)
    except ImportError:
        fail("pyyaml is required: pip install pyyaml")


def load_frozen_variants():
    data = REPORT.read_bytes()
    if hashlib.sha256(data).hexdigest() != REPORT_SHA256:
        fail("results/upgrade-repair-handoff.json does not match the pinned release-run fixture")
    frozen = json.loads(data)["frozen_variants"]
    for _, variant, _ in WORKERS:
        if variant not in frozen:
            fail(f"configured variant {variant!r} is not in the frozen variants")
    return frozen


def toml_string(value):
    # JSON string escapes are valid TOML basic-string escapes.
    return json.dumps(value)


def write_fixture(root, frozen, python, router_home):
    spec_dir = root / "spec"
    variants = spec_dir / "variants"
    variants.mkdir(parents=True)
    work = spec_dir / "work"
    work.mkdir()
    (work / "README.md").write_text("Deliver the release candidate as candidate.json.\n")
    router_home.mkdir()

    (spec_dir / "worker.py").write_text(WORKER_SRC)
    agents = []
    for name, variant, price in WORKERS:
        path = variants / f"{name}.json"
        path.write_text(json.dumps(frozen[variant], indent=2, sort_keys=True) + "\n")
        cmd = f"{shlex.quote(python)} {shlex.quote(str(spec_dir / 'worker.py'))} {shlex.quote(str(path))}"
        agents.append(f'[[agents]]\nname = {toml_string(name)}\ncmd = {toml_string(cmd)}\nprice_usd = {price}\n')
    (router_home / "agents.toml").write_text("\n".join(agents))

    verifier = spec_dir / "verify.py"
    verifier.write_text(
        VERIFY_SRC.replace("__RESCORE_DIR__", json.dumps(str(RESCORE_DIR)))
        .replace("__BENCH_ROOT__", json.dumps(str(BENCH_ROOT)))
        .replace("__REPORT__", json.dumps(str(REPORT)))
        .replace("__SHA__", json.dumps(REPORT_SHA256))
    )
    gate_cmd = f"{shlex.quote(python)} {shlex.quote(str(verifier))}"
    spec = (
        'type = "harness-repair"\n'
        'task = "Choose a configuration that passes the held-out harness upgrade gate. '
        'Deliver it as candidate.json."\n'
        'workdir = "work"\n'
        "deadline_minutes = 5\n"
        "max_attempts = 2\n\n"
        "[[checks]]\n"
        'name = "candidate exists"\n'
        'level = "verified"\n'
        'cmd = "test -f candidate.json"\n\n'
        "[[checks]]\n"
        f"name = {toml_string(GATE_CHECK)}\n"
        'level = "verified"\n'
        "withheld = true\n"
        f"cmd = {toml_string(gate_cmd)}\n"
    )
    spec_path = spec_dir / "spec.toml"
    spec_path.write_text(spec)
    return spec_path


def run_router(router, spec_path, out_root, router_home, python):
    env = dict(os.environ)
    env.update(OUTCOMEROUTER_HOME=str(router_home), OUTCOMEROUTER_SEED="42", PYTHONDONTWRITEBYTECODE="1")
    proc = subprocess.run(
        [python, str(router), "run", str(spec_path), "--tier", "standard", "--out", str(out_root)],
        env=env, capture_output=True, text=True, timeout=900,
    )
    return proc


def collect(out_root, frozen):
    runs = list(out_root.iterdir())
    if len(runs) != 1:
        fail(f"expected one run folder, found {len(runs)}")
    run_dir = runs[0]
    report = json.loads((run_dir / "report.json").read_text())
    configured = {name: (variant, price) for name, variant, price in WORKERS}

    if report["status"] != "passed" or report["agent"] != "state-aware":
        fail(f"run did not deliver the state-aware worker's result (status {report['status']!r})")
    verdicts = []
    for attempt in report["attempts"]:
        name = attempt["agent"]
        failed = next((c["name"] for c in attempt["checks"] if not c["passed"]), None)
        verdicts.append({"worker": name, "variant": configured[name][0], "passed": attempt["passed"],
                         "failed_check": failed})
    got = {v["worker"]: v["passed"] for v in verdicts}
    if len(verdicts) != 2 or got != EXPECTED_VERDICTS:
        fail(f"unexpected verdicts {got}")
    if verdicts[0]["failed_check"] != GATE_CHECK:
        fail("no-change should fail the independent withheld gate")

    candidate = json.loads((run_dir / "result" / "candidate.json").read_text())
    delivered = configured["state-aware"][0]
    if candidate != frozen[delivered]:
        fail("delivered candidate differs from the frozen repair_agent variant")

    spend = round(sum(configured[v["worker"]][1] for v in verdicts), 2)
    if abs(spend - round(report["agent_spend_usd"], 2)) > 1e-9:
        fail(f"spend {spend} does not match the run report {report['agent_spend_usd']}")
    return {
        "fixture_sha256": REPORT_SHA256,
        "verdicts": verdicts,
        "delivered": {"worker": "state-aware", "variant": delivered},
        "candidate_matches_frozen": True,
        "spend_usd": spend,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--router", required=True, type=Path, help="path to a local outcomerouter.py")
    parser.add_argument("--out", required=True, type=Path, help="where to write the JSON summary")
    args = parser.parse_args(argv)

    require_pyyaml()
    if not args.router.is_file():
        fail("--router must point at an existing outcomerouter.py")
    frozen = load_frozen_variants()
    python = sys.executable
    router = args.router.resolve()

    with TemporaryDirectory(prefix="route-release-") as tmp:
        root = Path(tmp)
        if any(ch in tmp for ch in "{}"):  # the router fills agent commands with str.format
            fail("temporary path must not contain braces")
        spec_path = write_fixture(root, frozen, python, root / "home")
        proc = run_router(router, spec_path, root / "outcomes", root / "home", python)
        if proc.returncode not in (0, 1):
            fail(f"router exited {proc.returncode}")
        if proc.returncode != 0:
            fail("router delivered no passing result")
        summary = collect(root / "outcomes", frozen)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, indent=2) + "\n")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
