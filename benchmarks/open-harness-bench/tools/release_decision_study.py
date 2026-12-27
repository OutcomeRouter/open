#!/usr/bin/env python3
"""Release-decision study runner: freeze a release gate on development data, then score held-out data.

Outputs default to "pilot". The input's "prospective" label records the caller's
declared study design. It does not establish when cases or decisions were chosen.

Stages (stdlib only, no model or network calls):

    python tools/release_decision_study.py commit-plan --plan PLAN.json [--out DIGEST.json]
    python tools/release_decision_study.py freeze --dev DEV.json [--holdout-plan-sha256 HEX] [--out FROZEN.json]
    python tools/release_decision_study.py score --frozen FROZEN.json --heldout HELDOUT.json \
        [--dev DEV.json] [--holdout-plan PLAN.json] [--oracle ORACLE.json] [--out RESULT.json]

commit-plan prints the normalised SHA-256 of a holdout plan. freeze reads only --dev and
the digest. score is the only stage that reads held-out data.
Omit --out to write to stdout. A failed run writes nothing and exits 2.

Schema. schema_version must be the integer 1 (booleans are rejected).

    development (optional top-level "evidence": "hindsight" | "prospective", default hindsight;
                 prospective cases must carry fixture_sha256 and verifier_sha256)
    held-out    (no "evidence" key; cases may carry fixture_sha256 and verifier_sha256
                 only when score gets --holdout-plan)
    holdout plan (no outcomes; written by the evaluator before any held-out outcome exists)
    {"schema_version": 1,
     "incidents": [{"id": str, "workflow": str,
                    "cases": [{"id": str, "baseline": bool, "candidate": bool}]}]}
    {"schema_version": 1,
     "incidents": [{"id": str, "workflow": str,
                    "cases": [{"id": str, "fixture_sha256": hex, "verifier_sha256": hex}]}]}

Unknown keys, duplicate JSON keys, NaN/Infinity, duplicate incident IDs, and duplicate
case IDs within an incident are errors. Case "baseline" and "candidate" are pass/fail.

Gates, per incident. freeze records each gate's decision on development data. score
applies the same frozen rules to held-out observations.
    aggregate  promote iff candidate_pass >= baseline_pass
    paired     promote iff aggregate AND no case with baseline pass and candidate fail

Held-out contract, fixed, per incident:
    ship iff no known-good loss (baseline pass, candidate fail)
         AND candidate_pass >= baseline_pass.
The default retrospective contract runs on held-out outcomes. To score against
an evaluator's decisions instead, pass an oracle with schema_version, the
heldout_canonical_sha256, and a decisions map from incident IDs to ship/block.
Prospective runs require that oracle. Both gate decisions come from the frozen
development artifact.

Score reports, per incident and per gate, unnecessary blocks (gate blocks, contract ships)
and false promotions (gate promotes, contract blocks). It also reports discordance
(baseline-only and candidate-only passes) and completion counts, by workflow and overall.

Integrity. freeze records the SHA-256 of the raw --dev bytes (input_sha256) and of the
canonical embedded development data (canonical_sha256). score recomputes the whole frozen
artifact from the embedded development data and rejects any difference. With --dev, score
also re-hashes the original file. Prospective freezes must also record holdout_plan_sha256,
the digest of the plan that enumerates the reserved held-out incidents and cases and pins
each case's fixture and verifier. score --holdout-plan checks that the plan hashes to that
digest, covers the held-out incidents and cases exactly, and matches each case's pins.
Every digest is a tamper-evident check, not a digital signature. It does not authenticate
who wrote the file, and it does not prove when the plan was written.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

_BENCH_ROOT = Path(__file__).resolve().parents[1]
if str(_BENCH_ROOT) not in sys.path:
    sys.path.insert(0, str(_BENCH_ROOT))
from orbench.provenance import _read_regular_file  # noqa: E402

SCHEMA_VERSION = 1
EVIDENCE_LABELS = {"hindsight": "pilot", "prospective": "prospective"}
GATES = ("aggregate", "paired")
RULES = {
    "aggregate": "promote iff candidate_pass >= baseline_pass",
    "paired": "promote iff aggregate and no case with baseline pass and candidate fail",
    "contract": "ship iff no baseline-only case and candidate_pass >= baseline_pass, per incident",
}
TALLY_KEYS = ("n", "baseline_pass", "candidate_pass", "both_pass", "baseline_only",
              "candidate_only", "neither")
PROVENANCE = ("fixture_sha256", "verifier_sha256")
OUTCOME_KEYS = ("baseline", "candidate")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class StudyError(ValueError):
    """Input or artifact is invalid. The CLI reports it and exits 2."""


# ---------- JSON input ----------

def _reject_duplicate_keys(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise StudyError(f"duplicate JSON key {key!r}")
        out[key] = value
    return out


def _reject_constant(name):
    raise StudyError(f"non-finite number {name} is not allowed")


def parse_json_bytes(raw, where):
    try:
        text = raw.decode("utf-8")
        return json.loads(text, object_pairs_hook=_reject_duplicate_keys,
                          parse_constant=_reject_constant)
    except StudyError as exc:
        raise StudyError(f"{where}: {exc}") from exc
    except ValueError as exc:
        raise StudyError(f"{where}: malformed JSON ({exc})") from exc


def read_json(path):
    try:
        raw, _ = _read_regular_file(Path(path))
    except (OSError, ValueError) as exc:
        raise StudyError(f"cannot read {path}: {getattr(exc, 'strerror', None) or exc}") from exc
    return raw, parse_json_bytes(raw, str(path))


# ---------- validation ----------

def _object(value, where, required, optional=()):
    if not isinstance(value, dict):
        raise StudyError(f"{where}: expected an object")
    missing = sorted(set(required) - set(value))
    unknown = sorted(set(value) - set(required) - set(optional))
    if missing:
        raise StudyError(f"{where}: missing keys {missing}")
    if unknown:
        raise StudyError(f"{where}: unknown keys {unknown}")
    return value


def _text(value, where):
    if not isinstance(value, str) or not value.strip():
        raise StudyError(f"{where}: must be a non-empty string")
    return value


def _boolean(value, where):
    if not isinstance(value, bool):
        raise StudyError(f"{where}: must be true or false")
    return value


def _schema(value, where):
    if type(value) is not int or value != SCHEMA_VERSION:
        raise StudyError(f"{where}: schema_version must be {SCHEMA_VERSION}")


def _sha(value, where):
    if not isinstance(value, str) or not SHA_RE.fullmatch(value):
        raise StudyError(f"{where}: must be a lowercase hex SHA-256")
    return value


def _incidents(raw_incidents, where, parse_case):
    """Parse and sort incidents and their cases. parse_case(raw, where) returns a dict with an "id"."""
    if not isinstance(raw_incidents, list) or not raw_incidents:
        raise StudyError(f"{where}.incidents: must be a non-empty list")
    incidents, seen_incidents = [], set()
    for i, inc in enumerate(raw_incidents):
        here = f"{where}.incidents[{i}]"
        _object(inc, here, ("id", "workflow", "cases"))
        inc_id = _text(inc["id"], f"{here}.id")
        if inc_id in seen_incidents:
            raise StudyError(f"{here}: duplicate incident id {inc_id!r}")
        seen_incidents.add(inc_id)
        workflow = _text(inc["workflow"], f"{here}.workflow")
        raw_cases = inc["cases"]
        if not isinstance(raw_cases, list) or not raw_cases:
            raise StudyError(f"{here}.cases: must be a non-empty list")
        cases, seen_cases = [], set()
        for j, case in enumerate(raw_cases):
            parsed = parse_case(case, f"{here}.cases[{j}]")
            if parsed["id"] in seen_cases:
                raise StudyError(f"{here}: duplicate case id {parsed['id']!r}")
            seen_cases.add(parsed["id"])
            cases.append(parsed)
        incidents.append({"id": inc_id, "workflow": workflow,
                          "cases": sorted(cases, key=lambda c: c["id"])})
    return sorted(incidents, key=lambda inc: inc["id"])


def _outcome_case(case, where, provenance):
    keys = ("id",) + OUTCOME_KEYS + (PROVENANCE if provenance else ())
    _object(case, where, keys)
    out = {"id": _text(case["id"], f"{where}.id"),
           "baseline": _boolean(case["baseline"], f"{where}.baseline"),
           "candidate": _boolean(case["candidate"], f"{where}.candidate")}
    if provenance:
        out.update({key: _sha(case[key], f"{where}.{key}") for key in PROVENANCE})
    return out


def _plan_case(case, where):
    if isinstance(case, dict) and set(case) & set(OUTCOME_KEYS):
        raise StudyError(f"{where}: a holdout plan must not contain outcomes")
    _object(case, where, ("id",) + PROVENANCE)
    return {"id": _text(case["id"], f"{where}.id"),
            **{key: _sha(case[key], f"{where}.{key}") for key in PROVENANCE}}


def validate_study(obj, where="input", allow_evidence=False, provenance=False):
    """Return a normalised study: incidents and cases sorted by ID."""
    _object(obj, where, ("schema_version", "incidents"),
            ("evidence",) if allow_evidence else ())
    _schema(obj["schema_version"], f"{where}.schema_version")
    evidence = "hindsight"
    if allow_evidence and "evidence" in obj:
        evidence = obj["evidence"]
        if not isinstance(evidence, str) or evidence not in EVIDENCE_LABELS:
            raise StudyError(f"{where}.evidence: must be 'hindsight' or 'prospective'")
    provenance = provenance or evidence == "prospective"
    out = {"schema_version": SCHEMA_VERSION,
           "incidents": _incidents(obj["incidents"], where,
                                   lambda case, w: _outcome_case(case, w, provenance))}
    if allow_evidence:
        out["evidence"] = evidence
    return out


def validate_plan(obj, where="holdout plan"):
    """Return a normalised plan: IDs and per-case pins only, sorted. Outcomes are rejected."""
    _object(obj, where, ("schema_version", "incidents"))
    _schema(obj["schema_version"], f"{where}.schema_version")
    return {"schema_version": SCHEMA_VERSION,
            "incidents": _incidents(obj["incidents"], where, _plan_case)}


# ---------- gates and tallies ----------

def canonical_bytes(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def plan_digest(obj):
    """SHA-256 of the normalised plan. Raw file bytes, key order and list order do not change it."""
    return sha256_hex(canonical_bytes(validate_plan(obj)))


def tally(cases):
    t = {key: 0 for key in TALLY_KEYS}
    for case in cases:
        b, k = case["baseline"], case["candidate"]
        t["n"] += 1
        t["baseline_pass"] += int(b)
        t["candidate_pass"] += int(k)
        if b and k:
            t["both_pass"] += 1
        elif b:
            t["baseline_only"] += 1
        elif k:
            t["candidate_only"] += 1
        else:
            t["neither"] += 1
    return t


def add_tallies(rows):
    total = {key: 0 for key in TALLY_KEYS}
    for row in rows:
        for key in TALLY_KEYS:
            total[key] += row[key]
    return total


def gate_decisions(t):
    aggregate = t["candidate_pass"] >= t["baseline_pass"]
    paired = aggregate and t["baseline_only"] == 0
    return {"aggregate": "promote" if aggregate else "block",
            "paired": "promote" if paired else "block"}


def contract_ship(t):
    return t["baseline_only"] == 0 and t["candidate_pass"] >= t["baseline_pass"]


# ---------- freeze ----------

def build_frozen(dev, input_sha256, plan_sha256=None):
    """Build the freeze artifact from a validated development study."""
    label = EVIDENCE_LABELS[dev["evidence"]]
    if label == "prospective" and plan_sha256 is None:
        raise StudyError("prospective freeze requires --holdout-plan-sha256")
    incidents = []
    for inc in dev["incidents"]:
        t = tally(inc["cases"])
        incidents.append({"id": inc["id"], "workflow": inc["workflow"], **t,
                          "decisions": gate_decisions(t)})
    return {
        "schema_version": SCHEMA_VERSION,
        "stage": "freeze",
        "label": label,
        "input_sha256": input_sha256,
        "canonical_sha256": sha256_hex(canonical_bytes(dev)),
        "rules": RULES,
        "development": dev,
        "development_ids": [{"id": inc["id"], "cases": [c["id"] for c in inc["cases"]]}
                            for inc in dev["incidents"]],
        "incidents": incidents,
        **({"holdout_plan_sha256": plan_sha256} if plan_sha256 is not None else {}),
    }


def freeze(dev_raw, dev_obj, holdout_plan_sha256=None):
    dev = validate_study(dev_obj, "development", allow_evidence=True)
    plan = _sha(holdout_plan_sha256, "--holdout-plan-sha256") if holdout_plan_sha256 is not None else None
    return build_frozen(dev, sha256_hex(dev_raw), plan)


# ---------- score ----------

def check_frozen(obj, dev_raw=None):
    """Reject any frozen artifact that does not match a recomputation from its embedded data."""
    _object(obj, "frozen", ("schema_version", "stage", "label", "input_sha256",
                            "canonical_sha256", "rules", "development",
                            "development_ids", "incidents"), ("holdout_plan_sha256",))
    _schema(obj["schema_version"], "frozen.schema_version")
    if obj["stage"] != "freeze":
        raise StudyError("frozen: stage must be 'freeze'")
    _sha(obj["input_sha256"], "frozen.input_sha256")
    _sha(obj["canonical_sha256"], "frozen.canonical_sha256")
    plan = obj.get("holdout_plan_sha256")
    if plan is not None:
        _sha(plan, "frozen.holdout_plan_sha256")
    dev = validate_study(obj["development"], "frozen.development", allow_evidence=True)
    if sha256_hex(canonical_bytes(dev)) != obj["canonical_sha256"]:
        raise StudyError("frozen: embedded development does not match canonical_sha256 (edited)")
    if dev_raw is not None:
        if sha256_hex(dev_raw) != obj["input_sha256"]:
            raise StudyError("--dev bytes do not match frozen input_sha256")
        original = validate_study(parse_json_bytes(dev_raw, "--dev"), "--dev", allow_evidence=True)
        if original != dev:
            raise StudyError("--dev contents do not match the frozen development data")
    expected = build_frozen(dev, obj["input_sha256"], plan)
    if obj != expected:
        raise StudyError("frozen: decisions, counts or IDs do not match recomputation (edited)")
    return obj


def _gate_row(decision, ship):
    return {"decision": decision,
            "unnecessary_block": decision == "block" and ship,
            "false_promotion": decision == "promote" and not ship}


def oracle_decisions(oracle, held, held_hash):
    _object(oracle, "oracle", ("schema_version", "heldout_canonical_sha256", "decisions"))
    _schema(oracle["schema_version"], "oracle.schema_version")
    if _sha(oracle["heldout_canonical_sha256"], "oracle.heldout_canonical_sha256") != held_hash:
        raise StudyError("oracle was produced for different held-out evidence")
    ids = {inc["id"] for inc in held["incidents"]}
    decisions = _object(oracle["decisions"], "oracle.decisions", ids)
    for incident, value in decisions.items():
        if value not in ("ship", "block"):
            raise StudyError(f"oracle incident {incident!r} must say 'ship' or 'block'")
    return decisions


def _exact(what, want, got):
    only_held, only_plan = sorted(want - got), sorted(got - want)
    if only_held or only_plan:
        raise StudyError(f"holdout plan {what} differ from heldout: "
                         f"only in heldout {only_held}, only in plan {only_plan}")


def check_holdout_plan(plan, held):
    """Exact incident, workflow and case coverage, then per-case pins, between a plan and held-out data."""
    plan_by_id = {inc["id"]: inc for inc in plan["incidents"]}
    held_by_id = {inc["id"]: inc for inc in held["incidents"]}
    _exact("incidents", set(held_by_id), set(plan_by_id))
    for inc_id, h_inc in held_by_id.items():
        p_inc = plan_by_id[inc_id]
        if p_inc["workflow"] != h_inc["workflow"]:
            raise StudyError(f"incident {inc_id!r}: plan workflow differs from heldout")
        p_cases = {c["id"]: c for c in p_inc["cases"]}
        h_cases = {c["id"]: c for c in h_inc["cases"]}
        _exact(f"cases of incident {inc_id!r}", set(h_cases), set(p_cases))
        for case_id, h_case in h_cases.items():
            if any(p_cases[case_id][key] != h_case[key] for key in PROVENANCE):
                raise StudyError(f"case {case_id!r} of incident {inc_id!r}: "
                                 "fixture or verifier SHA-256 differs from plan")


def _summary(rows):
    total = add_tallies(rows)
    summary = {key: total[key] for key in TALLY_KEYS}
    summary["discordant"] = total["baseline_only"] + total["candidate_only"]
    summary["incidents"] = len(rows)
    summary["contract_ship"] = sum(1 for r in rows if r["contract"] == "ship")
    summary["completion_ok"] = sum(1 for r in rows if r["candidate_pass"] >= r["baseline_pass"])
    for gate in GATES:
        summary[gate] = {
            "unnecessary_blocks": sum(1 for r in rows if r["gates"][gate]["unnecessary_block"]),
            "false_promotions": sum(1 for r in rows if r["gates"][gate]["false_promotion"]),
        }
    return summary


def score(frozen_obj, heldout_obj, dev_raw=None, oracle=None, holdout_plan=None):
    frozen = check_frozen(frozen_obj, dev_raw)
    committed = frozen.get("holdout_plan_sha256")
    plan = None
    if holdout_plan is not None:
        if committed is None:
            raise StudyError("freeze has no holdout-plan commitment; rerun freeze with --holdout-plan-sha256")
        plan = validate_plan(holdout_plan)
        if sha256_hex(canonical_bytes(plan)) != committed:
            raise StudyError("holdout plan does not match the frozen commitment")
    elif committed is not None:
        raise StudyError("freeze is committed to a holdout plan; pass --holdout-plan")
    held = validate_study(heldout_obj, "heldout", provenance=plan is not None)
    held_hash = sha256_hex(canonical_bytes(held))
    if frozen["label"] == "prospective" and oracle is None:
        raise StudyError("prospective scoring requires --oracle")
    oracle_by_id = oracle_decisions(oracle, held, held_hash) if oracle is not None else None
    dev_by_id = {inc["id"]: inc for inc in frozen["development"]["incidents"]}
    dev_fixture_pins = (
        {case["fixture_sha256"] for inc in dev_by_id.values() for case in inc["cases"]}
        if frozen["label"] == "prospective" else set()
    )
    frozen_by_id = {inc["id"]: inc["decisions"] for inc in frozen["incidents"]}
    held_ids = {inc["id"] for inc in held["incidents"]}
    unmatched = sorted(held_ids - dev_by_id.keys())
    if unmatched:
        raise StudyError(f"heldout incidents not in freeze: {unmatched}")
    missing = sorted(dev_by_id.keys() - held_ids)
    if missing:
        raise StudyError(f"freeze incidents missing from heldout: {missing}")
    if plan is not None:
        check_holdout_plan(plan, held)

    rows = []
    for inc in held["incidents"]:
        dev_inc = dev_by_id[inc["id"]]
        if inc["workflow"] != dev_inc["workflow"]:
            raise StudyError(f"incident {inc['id']!r}: workflow differs from freeze")
        dev_case_ids = {c["id"] for c in dev_inc["cases"]}
        overlap = sorted(c["id"] for c in inc["cases"] if c["id"] in dev_case_ids)
        if overlap:
            raise StudyError(f"incident {inc['id']!r}: held-out case ids overlap development: {overlap}")
        reused = [c["id"] for c in inc["cases"] if c.get("fixture_sha256") in dev_fixture_pins]
        if reused:
            raise StudyError(f"incident {inc['id']!r}: held-out cases reuse development fixtures: {reused}")
        t = tally(inc["cases"])
        ship = (oracle_by_id[inc["id"]] == "ship") if oracle_by_id is not None else contract_ship(t)
        decisions = frozen_by_id[inc["id"]]
        rows.append({"id": inc["id"], "workflow": inc["workflow"], **t,
                     "contract": "ship" if ship else "block",
                     "gates": {g: _gate_row(decisions[g], ship) for g in GATES}})

    by_workflow = {}
    for wf in sorted({r["workflow"] for r in rows}):
        by_workflow[wf] = _summary([r for r in rows if r["workflow"] == wf])
    return {
        "schema_version": SCHEMA_VERSION,
        "stage": "score",
        "label": frozen["label"],
        "frozen_input_sha256": frozen["input_sha256"],
        "frozen_canonical_sha256": frozen["canonical_sha256"],
        "heldout_canonical_sha256": held_hash,
        "contract_source": "supplied_oracle" if oracle_by_id is not None else "preserve_heldout_successes",
        **({"holdout_plan_sha256": committed} if plan is not None else {}),
        **({"oracle_canonical_sha256": sha256_hex(canonical_bytes(oracle))} if oracle is not None else {}),
        "rules": RULES,
        "incidents": rows,
        "by_workflow": by_workflow,
        "overall": _summary(rows),
    }


# ---------- CLI ----------

def dump(payload):
    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"


def write_atomic(path, text):
    target = Path(path)
    if target.is_symlink():
        raise StudyError(f"refusing to write output via symlink: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".study-", suffix=".tmp", dir=target.parent)
    try:
        os.fchmod(tmp_fd, 0o644)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            tmp_fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if target.is_symlink():
            raise StudyError(f"refusing to write output via symlink: {target}")
        os.replace(tmp_name, target)
        tmp_name = None
    finally:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def emit(text, out):
    if out:
        write_atomic(out, text)
    else:
        sys.stdout.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="stage", required=True)
    p = sub.add_parser("commit-plan", help="print the normalised SHA-256 of a holdout plan")
    p.add_argument("--plan", required=True, type=Path)
    p.add_argument("--out", type=Path)
    f = sub.add_parser("freeze", help="freeze gates on development data")
    f.add_argument("--dev", required=True, type=Path)
    f.add_argument("--holdout-plan-sha256", help="digest from commit-plan; required for prospective")
    f.add_argument("--out", type=Path)
    s = sub.add_parser("score", help="score frozen gates on held-out data")
    s.add_argument("--frozen", required=True, type=Path)
    s.add_argument("--heldout", required=True, type=Path)
    s.add_argument("--dev", type=Path, help="original development file to re-hash")
    s.add_argument("--holdout-plan", type=Path, help="committed plan; checked against the freeze and held-out data")
    s.add_argument("--oracle", type=Path, help="separate release decisions bound to the held-out evidence")
    s.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.stage == "commit-plan":
            digest = plan_digest(read_json(args.plan)[1])
            payload = {"schema_version": SCHEMA_VERSION, "stage": "commit-plan",
                       "holdout_plan_sha256": digest}
        elif args.stage == "freeze":
            dev_raw, dev_obj = read_json(args.dev)
            payload = freeze(dev_raw, dev_obj, args.holdout_plan_sha256)
        else:
            frozen_obj = read_json(args.frozen)[1]
            dev_raw = read_json(args.dev)[0] if args.dev else None
            _, held_obj = read_json(args.heldout)
            oracle = read_json(args.oracle)[1] if args.oracle else None
            plan = read_json(args.holdout_plan)[1] if args.holdout_plan else None
            payload = score(frozen_obj, held_obj, dev_raw, oracle, plan)
        text = dump(payload)
        emit(text, args.out)
    except StudyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
