#!/usr/bin/env python3
"""Release-decision study runner: freeze a release gate on development data, then score held-out data.

Outputs default to "pilot". The input's "prospective" label records the caller's
declared study design. It does not establish when cases or decisions were chosen.

Stages (stdlib only, no model or network calls):

    python tools/release_decision_study.py freeze --dev DEV.json [--out FROZEN.json]
    python tools/release_decision_study.py score --frozen FROZEN.json --heldout HELDOUT.json \
        [--dev DEV.json] [--oracle ORACLE.json] [--out RESULT.json]

freeze reads only --dev. score is the only stage that reads held-out data.
Omit --out to write to stdout. A failed run writes nothing and exits 2.

Schema. schema_version must be the integer 1 (booleans are rejected).

    development (optional top-level "evidence": "hindsight" | "prospective", default hindsight)
    held-out    (no "evidence" key)
    {"schema_version": 1,
     "incidents": [{"id": str, "workflow": str,
                    "cases": [{"id": str, "baseline": bool, "candidate": bool}]}]}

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
also re-hashes the original file. This is a tamper-evident check, not a digital signature.
It does not authenticate who wrote the file.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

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
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise StudyError(f"cannot read {path}: {exc.strerror or exc}") from exc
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
    if not isinstance(value, str) or not SHA_RE.match(value):
        raise StudyError(f"{where}: must be a lowercase hex SHA-256")
    return value


def validate_study(obj, where="input", allow_evidence=False):
    """Return a normalised study: incidents and cases sorted by ID."""
    _object(obj, where, ("schema_version", "incidents"),
            ("evidence",) if allow_evidence else ())
    _schema(obj["schema_version"], f"{where}.schema_version")
    evidence = "hindsight"
    if allow_evidence and "evidence" in obj:
        evidence = obj["evidence"]
        if evidence not in EVIDENCE_LABELS:
            raise StudyError(f"{where}.evidence: must be 'hindsight' or 'prospective'")
    raw_incidents = obj["incidents"]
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
            c_here = f"{here}.cases[{j}]"
            _object(case, c_here, ("id", "baseline", "candidate"))
            case_id = _text(case["id"], f"{c_here}.id")
            if case_id in seen_cases:
                raise StudyError(f"{here}: duplicate case id {case_id!r}")
            seen_cases.add(case_id)
            cases.append({"id": case_id,
                          "baseline": _boolean(case["baseline"], f"{c_here}.baseline"),
                          "candidate": _boolean(case["candidate"], f"{c_here}.candidate")})
        incidents.append({"id": inc_id, "workflow": workflow,
                          "cases": sorted(cases, key=lambda c: c["id"])})
    incidents.sort(key=lambda inc: inc["id"])
    out = {"schema_version": SCHEMA_VERSION, "incidents": incidents}
    if allow_evidence:
        out["evidence"] = evidence
    return out


# ---------- gates and tallies ----------

def canonical_bytes(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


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

def build_frozen(dev, input_sha256):
    """Build the freeze artifact from a validated development study."""
    label = EVIDENCE_LABELS[dev["evidence"]]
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
    }


def freeze(dev_raw, dev_obj):
    dev = validate_study(dev_obj, "development", allow_evidence=True)
    return build_frozen(dev, sha256_hex(dev_raw))


# ---------- score ----------

def check_frozen(obj, dev_raw=None):
    """Reject any frozen artifact that does not match a recomputation from its embedded data."""
    _object(obj, "frozen", ("schema_version", "stage", "label", "input_sha256",
                            "canonical_sha256", "rules", "development",
                            "development_ids", "incidents"))
    _schema(obj["schema_version"], "frozen.schema_version")
    if obj["stage"] != "freeze":
        raise StudyError("frozen: stage must be 'freeze'")
    _sha(obj["input_sha256"], "frozen.input_sha256")
    _sha(obj["canonical_sha256"], "frozen.canonical_sha256")
    dev = validate_study(obj["development"], "frozen.development", allow_evidence=True)
    if sha256_hex(canonical_bytes(dev)) != obj["canonical_sha256"]:
        raise StudyError("frozen: embedded development does not match canonical_sha256 (edited)")
    if dev_raw is not None:
        if sha256_hex(dev_raw) != obj["input_sha256"]:
            raise StudyError("--dev bytes do not match frozen input_sha256")
        original = validate_study(parse_json_bytes(dev_raw, "--dev"), "--dev", allow_evidence=True)
        if original != dev:
            raise StudyError("--dev contents do not match the frozen development data")
    expected = build_frozen(dev, obj["input_sha256"])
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


def score(frozen_obj, heldout_obj, dev_raw=None, oracle=None):
    frozen = check_frozen(frozen_obj, dev_raw)
    held = validate_study(heldout_obj, "heldout")
    held_hash = sha256_hex(canonical_bytes(held))
    if frozen["label"] == "prospective" and oracle is None:
        raise StudyError("prospective scoring requires --oracle")
    oracle_by_id = oracle_decisions(oracle, held, held_hash) if oracle is not None else None
    dev_by_id = {inc["id"]: inc for inc in frozen["development"]["incidents"]}
    frozen_by_id = {inc["id"]: inc["decisions"] for inc in frozen["incidents"]}
    held_ids = {inc["id"] for inc in held["incidents"]}
    unmatched = sorted(held_ids - dev_by_id.keys())
    if unmatched:
        raise StudyError(f"heldout incidents not in freeze: {unmatched}")
    missing = sorted(dev_by_id.keys() - held_ids)
    if missing:
        raise StudyError(f"freeze incidents missing from heldout: {missing}")

    rows = []
    for inc in held["incidents"]:
        dev_inc = dev_by_id[inc["id"]]
        if inc["workflow"] != dev_inc["workflow"]:
            raise StudyError(f"incident {inc['id']!r}: workflow differs from freeze")
        dev_case_ids = {c["id"] for c in dev_inc["cases"]}
        overlap = sorted(c["id"] for c in inc["cases"] if c["id"] in dev_case_ids)
        if overlap:
            raise StudyError(f"incident {inc['id']!r}: held-out case ids overlap development: {overlap}")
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
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)


def emit(text, out):
    if out:
        write_atomic(out, text)
    else:
        sys.stdout.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="stage", required=True)
    f = sub.add_parser("freeze", help="freeze gates on development data")
    f.add_argument("--dev", required=True, type=Path)
    f.add_argument("--out", type=Path)
    s = sub.add_parser("score", help="score frozen gates on held-out data")
    s.add_argument("--frozen", required=True, type=Path)
    s.add_argument("--heldout", required=True, type=Path)
    s.add_argument("--dev", type=Path, help="original development file to re-hash")
    s.add_argument("--oracle", type=Path, help="separate release decisions bound to the held-out evidence")
    s.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.stage == "freeze":
            dev_raw, dev_obj = read_json(args.dev)
            payload = freeze(dev_raw, dev_obj)
        else:
            frozen_obj = read_json(args.frozen)[1]
            dev_raw = read_json(args.dev)[0] if args.dev else None
            _, held_obj = read_json(args.heldout)
            oracle = read_json(args.oracle)[1] if args.oracle else None
            payload = score(frozen_obj, held_obj, dev_raw, oracle)
        text = dump(payload)
    except StudyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    emit(text, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
