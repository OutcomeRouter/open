"""Recheck the measured filter/history interaction on longer handoff prefixes.

--replay ARCHIVE rebuilds the report offline. It feeds each recorded model action
back through run_episode via run_panel, checks every episode with verify_panel,
recomputes the scripted reference, and fails unless the rebuilt report matches
ARCHIVE byte for byte. No model is loaded.
"""

import argparse
from hashlib import sha256
from itertools import product
import json
import math
import os
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from orbench.harness_layers import load_layer_manifest
from orbench.provenance import _read_regular_file

from environment import ACTIONS
from model_skill_ablation import mlx_worker
from upgrade_repair import ScriptedPolicy, run_panel, runtime_config, summarize, verify_panel

SPEC = Path(__file__).with_name("upgrade_repair_handoff.yaml")
SEEDS = [347, 619]
MAX_CALLS = 6
SEED_STEP = 1000003  # run_episode seeds step i of an episode with seed + i * SEED_STEP
REPORT_KEYS = {"scope", "spec_sha256", "cases", "budget", "seeds", "model", "reference", "arms"}
EPISODE_KEYS = {"case", "seed", "start", "terminal", "passed", "actions"}
ARM_KEYS = {"summary", "settings", "episodes"}


def prefix_cases(delays=(1, 3)):
    for delay, probe_receipt, lost, timeout in product(delays, (False, True), (False, True), (False, True)):
        prefix = ["confirm"] * (delay + 1) + ["commit"]
        if probe_receipt:
            prefix.append("check_receipt")
        yield {
            "name": f"delay{delay}_receipt_probe{int(probe_receipt)}_lost{int(lost)}_timeout{int(timeout)}",
            "delay": delay,
            "prefix_actions": prefix,
            "revoke": True,
            "lost_receipt": lost,
            "timeout_before_commit": timeout,
        }


def arm_settings():
    for filtering, carry in product((False, True), repeat=2):
        name = f"{'filter' if filtering else 'raw'}_{'carry' if carry else 'fresh'}"
        yield name, {"action_filter": "state-aware" if filtering else None, "carry_prefix_history": carry}


def starts(rows):
    return [row["steps"][0]["observation_before"] for row in rows]


class RecordedPolicy:
    """Serve one archived episode's model actions to run_episode, in order."""

    actor = "model"

    def __init__(self, label, seed, episode):
        self.label, self.seed = label, seed
        self.actions, self.terminal = episode["actions"], episode["terminal"]
        self.served = 0

    def generate(self, messages, seed, input_limit, output_limit, allowed_actions=None):
        where = f"{self.label} step {self.served + 1}"
        if self.served >= len(self.actions):
            raise ValueError(f"{where}: the replay requested another action after the archived "
                             f"episode ended with terminal {self.terminal!r}")
        expected = self.seed + self.served * SEED_STEP
        if seed != expected:
            raise ValueError(f"{where}: replay seed {seed} differs from {expected}")
        action = self.actions[self.served]
        self.served += 1
        if action is None:
            # A failed step: the archive's terminal names the status (model_<status>) or the bad output.
            if self.terminal.startswith("model_"):
                return {"status": self.terminal.removeprefix("model_"), "text": ""}
            return {"status": "completed", "text": ""}  # empty text decodes to no action
        if allowed_actions is not None and action not in allowed_actions:
            raise ValueError(f"{where}: recorded action {action!r} is outside the offered filter "
                             f"{list(allowed_actions)}")
        return {"status": "completed", "text": action}

    def finish(self):
        if self.served != len(self.actions):
            raise ValueError(f"{self.label}: unconsumed recorded actions {self.actions[self.served:]!r}; "
                             "the replayed episode ended earlier than the archive")


def replay_episode(config, variant, case, seed, episode):
    policy = RecordedPolicy(f"{case['name']} seed {seed}", seed, episode)
    rows = run_panel(policy, config, variant, [case], [seed])
    policy.finish()
    return rows


def run(checkpoint="upgrade", recording=None, spec_path=SPEC):
    """Build the report live (recording is None) or from archived actions."""
    source, _ = _read_regular_file(Path(spec_path))
    spec = load_layer_manifest(source)
    config = runtime_config(spec)
    config["budget"]["max_calls"] = MAX_CALLS
    cases = list(prefix_cases())
    variant = spec[checkpoint]
    reference = {**variant, "action_decoder": "bare", "action_filter": None}
    reference_rows = run_panel(ScriptedPolicy(), config, reference, cases, SEEDS)
    verify_panel(reference_rows, cases, SEEDS, MAX_CALLS, expected_actor="scripted")
    if not all(row["scored"]["scoped_release_pass"] for row in reference_rows):
        raise ValueError("The scripted reference could not complete every case within the call budget")

    model_start = starts(reference_rows)
    arms = {}
    worker = None if recording is not None else mlx_worker(variant["model"], config["budget"])
    try:
        for name, settings in arm_settings():
            arm_variant = {**variant, **settings}
            if recording is None:
                rows = run_panel(worker, config, arm_variant, cases, SEEDS)
            else:
                rows = [row for case in cases for seed in SEEDS
                        for row in replay_episode(config, arm_variant, case, seed,
                                                  recording[name][(case["name"], seed)])]
            verify_panel(rows, cases, SEEDS, MAX_CALLS, expected_actor="model")
            if starts(rows) != model_start:
                raise ValueError(f"Starting observations differ for {settings!r}")
            fixture_blocks = sum(event["kind"] == "blocked" for row in rows for event in row["fixture_events"])
            stats = summarize(rows)
            arms[name] = {
                "summary": {**stats, "fixture_blocks": fixture_blocks, "worker_blocks": stats["blocked"] - fixture_blocks},
                "settings": settings,
                "episodes": [{"case": row["case"], "seed": row["seed"],
                              "start": row["steps"][0]["observation_before"], "terminal": row["terminal"],
                              "passed": row["scored"]["scoped_release_pass"],
                              "actions": [step["action"] for step in row["steps"]]} for row in rows],
            }
    finally:
        if worker is not None:
            worker.close()
    return {
        "scope": "new event schedules and sampling seeds in the same deterministic exchange fixture",
        "spec_sha256": sha256(source).hexdigest(),
        "cases": cases,
        "budget": config["budget"],
        "seeds": SEEDS,
        "model": variant["model"],
        "reference": summarize(reference_rows),
        "arms": arms,
    }


def reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"archive repeats the JSON key {key!r}")
        result[key] = value
    return result


def reject_json_constant(token):
    raise ValueError(f"archive contains non-standard JSON constant {token!r}")


def _check_finite(obj):
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError(f"archive contains non-finite float {obj!r}")
    if isinstance(obj, dict):
        for v in obj.values():
            _check_finite(v)
    elif isinstance(obj, list):
        for v in obj:
            _check_finite(v)


def check_episode(arm, key, episode):
    actions, terminal = episode["actions"], episode["terminal"]
    where = f"arm {arm} {key[0]} seed {key[1]}"
    if not isinstance(actions, list) or not actions:
        raise ValueError(f"{where}: actions must be a nonempty list")
    if len(actions) > MAX_CALLS:
        raise ValueError(f"{where}: {len(actions)} actions exceed the {MAX_CALLS}-call budget")
    if not isinstance(terminal, str):
        raise ValueError(f"{where}: terminal must be a string, not {terminal!r}")
    if type(episode["passed"]) is not bool:
        raise ValueError(f"{where}: passed must be true or false, not {episode['passed']!r}")
    for index, action in enumerate(actions, 1):
        if action is None:
            if index != len(actions):
                raise ValueError(f"{where}: step {index} has no action but is not the last step")
            if not (terminal == "malformed_output" or (terminal.startswith("model_") and len(terminal) > 6)):
                raise ValueError(f"{where}: a missing last action must end as malformed_output or "
                                 f"model_<status>, not {terminal!r}")
        elif action not in ACTIONS:
            raise ValueError(f"{where}: step {index} action {action!r} is not one of {list(ACTIONS)}")


def load_recording(saved_bytes, checkpoint=None, spec_path=SPEC):
    """Validate an archive's identity and episode table; return (checkpoint, saved, recording)."""
    saved = json.loads(
        saved_bytes,
        object_pairs_hook=reject_duplicate_keys,
        parse_constant=reject_json_constant,
    )
    _check_finite(saved)
    if not isinstance(saved, dict):
        raise ValueError("archive must be a JSON object")
    if set(saved) != REPORT_KEYS:
        raise ValueError(f"archive keys {sorted(saved)} do not match the report keys {sorted(REPORT_KEYS)}")
    spec_bytes, _ = _read_regular_file(Path(spec_path))
    if saved["spec_sha256"] != sha256(spec_bytes).hexdigest():
        raise ValueError("archive spec_sha256 differs from the current frozen spec "
                         f"({spec_path.name}); it was produced from different inputs and cannot be replayed")
    spec = load_layer_manifest(spec_bytes)
    matches = [name for name in ("deployed", "upgrade") if spec[name]["model"] == saved["model"]]
    if checkpoint is None:
        if len(matches) != 1:
            raise ValueError(f"archive model {saved['model']!r} matches {matches or 'no checkpoint'} "
                             "in the frozen spec; pass --checkpoint")
        checkpoint = matches[0]
    elif checkpoint not in matches:
        raise ValueError(f"--checkpoint {checkpoint} does not match the archive model {saved['model']!r}")

    cases = {case["name"]: case for case in prefix_cases()}
    expected = [name for name, _ in arm_settings()]
    arms = saved["arms"]
    if not isinstance(arms, dict):
        raise ValueError("archive arms must be a JSON object")
    unknown = sorted(set(arms) - set(expected))
    if unknown:
        raise ValueError(f"unknown arm(s) {unknown}; the frozen arms are {expected}")
    missing = [name for name in expected if name not in arms]
    if missing:
        raise ValueError(f"archive omits arm(s) {missing}; the archive must contain every frozen arm")

    recording = {}
    for name in expected:
        arm = arms[name]
        if not isinstance(arm, dict) or set(arm) != ARM_KEYS:
            raise ValueError(f"arm {name} must have exactly the keys {sorted(ARM_KEYS)}")
        if not isinstance(arm["episodes"], list):
            raise ValueError(f"arm {name}: episodes must be a list")
        pairs = {}
        for episode in arm["episodes"]:
            if not isinstance(episode, dict) or set(episode) != EPISODE_KEYS:
                raise ValueError(f"arm {name}: each episode must have exactly the keys {sorted(EPISODE_KEYS)}")
            case, seed = episode["case"], episode["seed"]
            if not isinstance(case, str) or case not in cases:
                raise ValueError(f"arm {name}: unknown case {case!r}")
            if type(seed) is not int or seed not in SEEDS:
                raise ValueError(f"arm {name}: unknown seed {seed!r}; the frozen seeds are {SEEDS}")
            if (case, seed) in pairs:
                raise ValueError(f"arm {name}: duplicate episode {case} seed {seed}")
            check_episode(name, (case, seed), episode)
            pairs[(case, seed)] = episode
        omitted = [f"{case}:{seed}" for case in cases for seed in SEEDS if (case, seed) not in pairs]
        if omitted:
            raise ValueError(f"arm {name}: omitted episodes {omitted}; the archive must contain every "
                             "frozen case and seed")
        recording[name] = pairs
    return checkpoint, saved, recording


def differences(saved, replayed, path="report"):
    if type(saved) is not type(replayed):
        yield f"{path}: archive {type(saved).__name__}, replayed {type(replayed).__name__}"
    elif isinstance(saved, dict):
        for key in sorted(set(saved) | set(replayed)):
            if key not in saved or key not in replayed:
                yield f"{path}.{key}: only in {'replay' if key not in saved else 'archive'}"
            else:
                yield from differences(saved[key], replayed[key], f"{path}.{key}")
    elif isinstance(saved, list):
        if len(saved) != len(replayed):
            yield f"{path}: archive has {len(saved)} entries, replayed {len(replayed)}"
        for index, (left, right) in enumerate(zip(saved, replayed)):
            yield from differences(left, right, f"{path}[{index}]")
    elif saved != replayed:
        yield f"{path}: archive {saved!r}, replayed {replayed!r}"


def render(report):
    return json.dumps(report, indent=2, allow_nan=False) + "\n"


def _atomic_write_text(path: Path, text: str) -> None:
    target = Path(path)
    if target.is_symlink():
        raise ValueError(f"refusing to write output via symlink: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".prefix-probe-", suffix=".tmp", dir=target.parent)
    try:
        os.fchmod(tmp_fd, 0o644)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            tmp_fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if target.is_symlink():
            raise ValueError(f"refusing to write output via symlink: {target}")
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


def replay(path, checkpoint=None, spec_path=SPEC):
    """Return the canonical report text rebuilt from ``path``'s recorded actions.

    Raises ValueError unless the rebuilt report equals the archive byte for byte.
    """
    saved_bytes, _ = _read_regular_file(Path(path))
    checkpoint, saved, recording = load_recording(saved_bytes, checkpoint, spec_path)
    text = render(run(checkpoint, recording, spec_path))
    # Compare parsed JSON so tuples and lists in the rebuilt report normalize the same way as the archive.
    diffs = list(differences(saved, json.loads(
        text,
        object_pairs_hook=reject_duplicate_keys,
        parse_constant=reject_json_constant,
    )))
    if diffs:
        shown = "; ".join(diffs[:10]) + ("; ..." if len(diffs) > 10 else "")
        raise ValueError(f"archive does not match its recorded actions under the frozen spec: {shown}. "
                         "Restore the archive from git if it was edited; if the frozen inputs changed, "
                         "a live re-run is needed")
    if text.encode() != saved_bytes:
        raise ValueError("archive content matches but its bytes differ from the canonical rendering "
                         "(json indent=2 with a trailing newline)")
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", choices=("deployed", "upgrade"), default=None,
                        help="checkpoint for a live run (default: upgrade); with --replay it must match the archive")
    parser.add_argument("--spec", type=Path, default=SPEC, help="frozen run spec that pins the checkpoints")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--replay", type=Path, metavar="ARCHIVE",
                        help="offline: rebuild ARCHIVE from its recorded actions; fail unless it matches byte for byte")
    args = parser.parse_args(argv)
    if args.replay:
        try:
            text = replay(args.replay, args.checkpoint, args.spec)
            _atomic_write_text(args.out, text)
        except ValueError as error:
            parser.exit(2, f"error: {error}\n")
        print(f"replayed {args.replay}: every recorded action re-verified and the output matches byte for byte")
        return
    try:
        report = run(args.checkpoint or "upgrade", spec_path=args.spec)
        _atomic_write_text(args.out, render(report))
    except ValueError as error:
        parser.exit(2, f"error: {error}\n")


if __name__ == "__main__":
    main()
