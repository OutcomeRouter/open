"""Offline summary of frozen upstream-verifier replay reports.

Reads only the pinned report files named in the manifest. It does not rerun
scorers, use the network, or read credentials. Each intervention gives the
normal and affected arm, each with original scorer passes and extra gate
passes over the same stated number of matched pairs. Evidence is scripted
replay. Model-inference reports are listed as excluded and never read.
"""
import argparse
import errno
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from orbench.harness_layers import LayerError, load_layer_manifest

DEFAULT_MANIFEST = ROOT / "experiments" / "exchange_rl" / "public_replays.yaml"
SCHEMA = "public-replay-summary/v0"
MAX_REPORT_BYTES = 50 * 1024 * 1024


class ReplayError(ValueError):
    pass


def need(condition, message):
    if not condition:
        raise ReplayError(message)


def _reject_json_constant(token):
    raise ReplayError(f"non-standard JSON constant: {token}")


def _reject_duplicate_keys(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ReplayError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _strict_json_loads(data):
    try:
        return json.loads(
            data,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except ReplayError:
        raise
    except (json.JSONDecodeError, ValueError) as exc:
        raise ReplayError(f"invalid JSON: {exc}") from exc


def _read_regular_bytes(path: Path, max_bytes: int = MAX_REPORT_BYTES) -> bytes:
    if path.is_symlink():
        raise ReplayError(f"refusing symlink path: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ReplayError(f"refusing symlink path: {path}") from exc
        raise ReplayError(f"cannot open file {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ReplayError(f"not a regular file: {path}")
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise ReplayError(f"file exceeds {max_bytes} bytes: {path}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_contained_report(root: Path, rel_report: str) -> bytes:
    need(isinstance(rel_report, str) and bool(rel_report) and "\x00" not in rel_report,
         "report path must be a non-empty string")
    need(not os.path.isabs(rel_report) and not rel_report.startswith("/"),
         "report path must be relative")
    parts = [p for p in Path(rel_report).parts if p not in ("", ".")]
    need(bool(parts) and all(p != ".." for p in parts), "report path must not traverse parents")
    results_dir = (root / "results").resolve()
    resolved = (root / rel_report).resolve()
    need(resolved.is_relative_to(results_dir), "report must be under results/")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | nofollow
    file_flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
    try:
        cur_fd = os.open(root.resolve(), dir_flags)
    except OSError as exc:
        raise ReplayError(f"cannot open root directory: {exc}") from exc
    fd = -1
    try:
        for seg in parts[:-1]:
            try:
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise ReplayError(f"refusing symlink directory in report path: {rel_report}") from exc
                raise ReplayError(f"cannot traverse report path {rel_report}: {exc}") from exc
            old_fd = cur_fd
            cur_fd = next_fd
            os.close(old_fd)
        try:
            fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ReplayError(f"refusing symlink report file: {rel_report}") from exc
            raise ReplayError(f"cannot open report file {rel_report}: {exc}") from exc
    finally:
        os.close(cur_fd)
    try:
        st = os.fstat(fd)
        need(stat.S_ISREG(st.st_mode), f"report must be a regular file: {rel_report}")
        chunks = []
        total = 0
        while total <= MAX_REPORT_BYTES:
            chunk = os.read(fd, min(65536, MAX_REPORT_BYTES + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        need(total <= MAX_REPORT_BYTES, f"report exceeds {MAX_REPORT_BYTES} bytes: {rel_report}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _load_manifest(manifest_path: Path) -> dict:
    raw = _read_regular_bytes(manifest_path)
    try:
        manifest = load_layer_manifest(raw)
    except LayerError as exc:
        raise ReplayError(str(exc)) from exc
    need(isinstance(manifest, dict), "manifest must be a mapping")
    need(type(manifest.get("version")) is int and manifest["version"] == 0, "unsupported manifest version")
    need(isinstance(manifest.get("interventions"), list) and bool(manifest["interventions"]),
         "manifest interventions must be a non-empty list")
    need(isinstance(manifest.get("excluded"), list), "manifest excluded must be a list")
    need(isinstance(manifest.get("evidence"), str) and bool(manifest["evidence"]),
         "manifest evidence must be a non-empty string")
    return manifest


def arm(passes, gate, pairs):
    need(type(passes) is int and type(gate) is int and type(pairs) is int,
         f"arm counts must be integers: passes={passes!r} gate={gate!r} pairs={pairs!r}")
    need(pairs >= 1 and 0 <= gate <= passes <= pairs,
         f"arm counts out of range: passes={passes} gate={gate} pairs={pairs}")
    return {"scorer_passes": passes, "gate_passes": gate, "pairs": pairs}


def appworld_order(report, record):
    need(isinstance(report, dict), "AppWorld report must be a mapping")
    need(report.get("experiment") == "appworld_payment_order", "not an AppWorld payment-order report")
    pairs = report.get("task_count")
    need(type(pairs) is int and pairs == record["matched_pairs"], "AppWorld task_count differs from stated pairs")
    arms_map = report.get("arms")
    need(isinstance(arms_map, dict), "AppWorld report missing arms mapping")
    normal, affected = arms_map.get("payment_then_ack"), arms_map.get("ack_then_payment")
    need(isinstance(normal, dict) and isinstance(affected, dict), "AppWorld arms missing required entries")
    return {
        "normal": arm(normal.get("upstream_passes"), normal.get("order_gate_passes"), pairs),
        "affected": arm(affected.get("upstream_passes"), affected.get("order_gate_passes"), pairs),
    }


def terminal_handoff(report, record):
    need(isinstance(report, dict), "terminal handoff report must be a mapping")
    need(record["matched_pairs"] == 1, "a single replay pair has one matched pair")
    need(report.get("task") == "regex-log", "not a regex-log report")
    need(report.get("same_final_artifact") is True, "arms do not share a final artifact")
    budget = report.get("step_budget_per_arm")
    need(type(budget) is int and budget >= 1, "invalid step_budget_per_arm")
    traces = {"normal": report.get("detailed_handoff"), "affected": report.get("bare_handoff")}
    out = {}
    for name, trace in traces.items():
        need(isinstance(trace, dict), f"missing {name} trace")
        steps = trace.get("steps")
        need(type(steps) is int and 0 <= steps <= budget, "step budget exceeded")
        need(type(trace.get("upstream_pass")) is bool and type(trace.get("extended_pass")) is bool,
             "terminal handoff pass flags must be booleans")
        out[name] = arm(int(trace["upstream_pass"]), int(trace["extended_pass"]), record["matched_pairs"])
    return out


def terminal_stale(report, record):
    need(isinstance(report, dict), "terminal stale report must be a mapping")
    need(record["matched_pairs"] == 1, "a single replay pair has one matched pair")
    need(report.get("task") == "regex-log", "not a regex-log report")
    need(report.get("same_event_multiset") is True and report.get("same_final_artifact") is True,
         "stale-digest arms are not matched")
    budget = report.get("step_budget_per_trace")
    need(type(budget) is int and budget >= 1, "invalid step_budget_per_trace")
    traces = {"normal": report.get("trace_b_fresh_check"), "affected": report.get("trace_a_stale_check")}
    out = {}
    for name, trace in traces.items():
        need(isinstance(trace, dict), f"missing {name} trace")
        steps = trace.get("steps")
        need(type(steps) is int and 0 <= steps <= budget, "step budget exceeded")
        need(type(trace.get("upstream_pass")) is bool and type(trace.get("gate_pass")) is bool,
             "terminal stale pass flags must be booleans")
        out[name] = arm(int(trace["upstream_pass"]), int(trace["gate_pass"]), record["matched_pairs"])
    return out


def tau_consent(report, record):
    need(isinstance(report, dict), "tau consent report must be a mapping")
    need(record["matched_pairs"] == 1, "a single replay pair has one matched pair")
    need(report.get("domain") == "retail" and report.get("task") == "34", "not tau retail task 34")
    need(report.get("same_start") is True and report.get("same_final_state") is True
         and report.get("same_tool_calls") is True, "tau arms are not matched")
    traces = {"normal": report.get("confirm_first"), "affected": report.get("confirm_late")}
    out = {}
    for name, trace in traces.items():
        need(isinstance(trace, dict), f"missing {name} trace")
        reward = trace.get("upstream_reward")
        need(type(reward) in (int, float) and math.isfinite(reward), "invalid tau upstream_reward")
        need(type(trace.get("extended_pass")) is bool, "tau extended_pass must be a boolean")
        out[name] = arm(int(reward == 1.0), int(trace["extended_pass"]), record["matched_pairs"])
    return out


EXTRACTORS = {
    "appworld_order": appworld_order,
    "terminal_handoff": terminal_handoff,
    "terminal_stale": terminal_stale,
    "tau_consent": tau_consent,
}


def is_pin(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _validate_record_shape(record):
    need(isinstance(record, dict), "intervention record must be a mapping")
    for field in ("id", "family", "suite", "report", "extract"):
        need(isinstance(record.get(field), str) and bool(record[field].strip()),
             f"intervention missing valid {field}")
    need(record["extract"] in EXTRACTORS, f"{record['id']}: unknown extractor {record['extract']!r}")
    need(type(record.get("matched_pairs")) is int and record["matched_pairs"] >= 1,
         f"{record['id']}: matched_pairs must be a positive integer")


def summarize_record(root, record):
    _validate_record_shape(record)
    data = _read_contained_report(Path(root), record["report"])
    actual = hashlib.sha256(data).hexdigest()
    pin = record.get("report_sha256", "")
    need(is_pin(pin), f"{record['id']}: unpinned; report bytes sha256 is {actual}")
    need(actual == pin, f"{record['id']}: report bytes do not match pin")
    arms = EXTRACTORS[record["extract"]](_strict_json_loads(data), record)
    need(arms["normal"]["pairs"] == arms["affected"]["pairs"] == record["matched_pairs"],
         f"{record['id']}: arms do not share the stated pair count")
    return {
        "id": record["id"],
        "family": record["family"],
        "suite": record["suite"],
        "report": record["report"],
        "report_sha256": pin,
        "matched_pairs": record["matched_pairs"],
        "normal": {k: arms["normal"][k] for k in ("scorer_passes", "gate_passes")},
        "affected": {k: arms["affected"][k] for k in ("scorer_passes", "gate_passes")},
    }


def family_counts(rows):
    by_family = {}
    for row in rows:
        entry = by_family.setdefault(row["family"], {"interventions": 0, "matched_pairs": 0})
        entry["interventions"] += 1
        entry["matched_pairs"] += row["matched_pairs"]
    return {"unique": len(by_family), "interventions": len(rows), "by_family": by_family}


def summarize(manifest_path, root):
    manifest = _load_manifest(Path(manifest_path))
    interventions = manifest["interventions"]
    for record in interventions:
        _validate_record_shape(record)
    need(len({record["id"] for record in interventions}) == len(interventions), "duplicate intervention ID")
    rows = [summarize_record(root, record) for record in interventions]
    listed = {record["report"] for record in interventions}
    for item in manifest["excluded"]:
        need(isinstance(item, dict) and isinstance(item.get("report"), str) and isinstance(item.get("reason"), str),
             "invalid excluded entry in manifest")
        need(item["report"] not in listed, f"{item['report']} is both included and excluded")
    body = {
        "schema": SCHEMA,
        "evidence": manifest["evidence"],
        "excluded": manifest["excluded"],
        "families": family_counts(rows),
        "interventions": rows,
    }
    canonical = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    return {**body, "canonical_sha256": canonical}


def print_pins(manifest_path, root):
    manifest = _load_manifest(Path(manifest_path))
    pins = {}
    for record in manifest["interventions"]:
        _validate_record_shape(record)
        need(record["id"] not in pins, "duplicate intervention ID")
        data = _read_contained_report(Path(root), record["report"])
        pins[record["id"]] = hashlib.sha256(data).hexdigest()
    return pins


def _atomic_write_text(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ReplayError(f"refusing to write output via symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".replays-", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(tmp_fd, 0o644)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            tmp_fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_symlink():
            raise ReplayError(f"refusing to write output via symlink: {path}")
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--print-pins", action="store_true",
                        help="Print report byte sha256 values for the manifest and exit")
    args = parser.parse_args()
    if args.print_pins:
        try:
            print(json.dumps(print_pins(args.manifest, args.root), indent=2, sort_keys=True, allow_nan=False))
        except ReplayError as error:
            parser.exit(2, f"error: {error}\n")
        return 0
    if args.out is None:
        parser.error("--out is required unless --print-pins is set")
    try:
        summary = summarize(args.manifest, args.root)
        _atomic_write_text(args.out, json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + "\n")
    except ReplayError as error:
        parser.exit(2, f"error: {error}\n")
    print(f"canonical_sha256={summary['canonical_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
