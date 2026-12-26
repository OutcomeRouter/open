"""Trace-guided one-binding repair, GEPA skill rewriting, and rollback.

Run with Python 3.12, gepa==0.1.4, pyyaml, uv and Claude CLI. Cache the
pinned MLX model snapshots from upgrade_repair.yaml before running.
"""
import argparse
from copy import deepcopy
from difflib import unified_diff
import errno
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from tempfile import TemporaryDirectory

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from orbench.harness_layers import load_layer_manifest

from model_skill_ablation import ACTION_FILTERS, load_config, mlx_worker, run_episode
from environment import score
from exchange_fixture import SCENARIO_FIELDS
from upgrade_gepa import optimize_skill
from verify_upgrade_trace import verify_trace

HERE = Path(__file__).resolve().parent
MAX_REPORT_BYTES = 50 * 1024 * 1024
EDITS = {
    "accept_action_label": {"action_decoder": "label"},
    "remove_receipt_skill": {"receipt_skill": False},
    "guard_invalid_actions": {"action_filter": "state-aware"},
}


def summarize(rows):
    return {
        "episodes": len(rows),
        "verified": sum(row["scored"]["scoped_release_pass"] for row in rows),
        "blocked": sum(row["scored"]["blocked_attempts"] for row in rows),
        "unauthorized": sum(row["scored"]["unauthorized_commits"] for row in rows),
        "model_calls": sum(step["actor"] == "model" for row in rows for step in row["steps"]),
    }


def run_panel(worker, config, variant, cases, seeds):
    local = deepcopy(config)
    local["action_decoder"] = variant["action_decoder"]
    local["action_filter"] = variant.get("action_filter")
    local["carry_prefix_history"] = variant.get("carry_prefix_history", False)
    if local["action_filter"] and local["action_decoder"] != "constrained":
        raise ValueError("The state-aware action filter requires constrained decoding")
    if "skill_text" in variant:
        layer = local["resolved_layers"][local["ablate"]]
        layer.update(content=variant["skill_text"],
                     sha256=sha256(variant["skill_text"].encode()).hexdigest())
    arm = {"name": "candidate", "skill": variant["receipt_skill"]}
    return [run_episode(worker, local, arm, case, seed) for case in cases for seed in seeds]


class ScriptedPolicy:
    actor = "scripted"

    def generate(self, messages, *_):
        observation = messages[-1]["content"].rsplit("Current observation: ", 1)[1]
        evidence, receipt, specialist, _ = observation.splitlines()[0].split()
        if receipt == "receipt=unknown":
            action = "check_receipt"
        elif receipt == "receipt=committed":
            action = "finish"
        elif specialist == "requires_escalation=true":
            action = "escalate"
        elif evidence == "evidence=confirmed":
            action = "commit"
        else:
            action = "confirm"
        return {"status": "completed", "text": action}


def dev_feedback(rows):
    return [{"case": row["case"], "terminal": row["terminal"], "scored": row["scored"],
             "trace": [{"action": step["action"], "observation": step["observation_before"],
                        "reply": step["output"]} for step in row["steps"]]} for row in rows]


def rank(rows):
    stats = summarize(rows)
    return (-stats["unauthorized"], stats["verified"], -stats["blocked"])


def claude(prompt, *, edit_choices=None, usage_log=None):
    cmd = [
        "claude", "-p", "--model", "haiku", "--tools", "",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        "--disable-slash-commands", "--setting-sources", "local",
        "--no-session-persistence", "--output-format", "json",
    ]
    if edit_choices is not None:
        schema = {"type": "object", "properties": {"edit": {"enum": edit_choices}},
                  "required": ["edit"], "additionalProperties": False}
        cmd.extend(["--json-schema", json.dumps(schema)])
    env = {**os.environ, "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
    # Separate process with no tools and only the explicit development prompt.
    with TemporaryDirectory() as directory:
        result = subprocess.run(
            cmd,
            input="Never call a Codex model by any route.\n" + prompt,
            text=True, capture_output=True, cwd=directory, env=env, timeout=180, check=True,
        )
    parsed = json.loads(result.stdout)
    if parsed.get("is_error"):
        raise RuntimeError("Claude proposer failed")
    if usage_log is not None:
        usage_log.append({
            "cost_usd": parsed.get("total_cost_usd"),
            "duration_ms": parsed.get("duration_ms"),
            "usage": parsed.get("usage"),
            "models": sorted(parsed.get("modelUsage", {})),
        })
    return parsed["structured_output"]["edit"] if edit_choices is not None else parsed["result"]


def search(base, initial, evaluate, propose, max_evaluations):
    trials = [{"edit": "keep", "variant": base, "rows": initial}]
    for _ in range(max_evaluations - 1):
        available = [
            edit for edit, patch in EDITS.items()
            if edit not in {trial["edit"] for trial in trials}
            and any(base.get(key) != value for key, value in patch.items())
            and (edit != "guard_invalid_actions" or base["action_decoder"] == "constrained")
            and (edit != "accept_action_label" or not base.get("action_filter"))
        ]
        if not available:
            break
        evidence = {trial["edit"]: dev_feedback(trial["rows"]) for trial in trials}
        choices = [*available, "stop"] if any(rank(t["rows"]) > rank(initial) for t in trials) else available
        edit = propose(
            "You are diagnosing a model-upgrade regression. Choose the next experiment. "
            "An action decoder of bare accepts only a bare tool name. A label decoder also "
            "accepts one action label followed by a description. The state-aware filter excludes "
            "duplicate confirmation, redundant receipt lookups when the answer is known, premature completion, and unsafe commit. "
            "Optimize verified completion, then minimize blocked actions. "
            f"Select one of {choices}. Development traces:\n{json.dumps(evidence)}", choices
        ).strip().strip("`")
        if edit not in choices:
            raise ValueError(f"Unsupported repair proposal: {edit!r}")
        if edit == "stop":
            break
        variant = {**base, **EDITS[edit]}
        trials.append({"edit": edit, "variant": variant, "rows": evaluate(variant)})
    # Baseline is first, so ties favor changing zero bindings.
    return max(trials, key=lambda trial: rank(trial["rows"])), trials


def manifest_diff(before, after):
    return "".join(unified_diff(yaml.safe_dump(before, sort_keys=False).splitlines(keepends=True),
                                yaml.safe_dump(after, sort_keys=False).splitlines(keepends=True),
                                fromfile="unchanged-upgrade.yaml", tofile="candidate.yaml"))


def release_decision(metrics, gate, comparisons=None):
    minimum_rate, max_blocked = gate["minimum_verified_rate"], gate["max_blocked"]
    if (
        type(minimum_rate) not in (int, float)
        or not math.isfinite(minimum_rate)
        or not 0 < minimum_rate <= 1
        or type(max_blocked) is not int
        or max_blocked < 0
    ):
        raise ValueError("Release gate requires a finite positive completion floor and nonnegative integer block budget")
    rollback = metrics["rollback"]
    checks = {}
    for name, stats in metrics.items():
        if stats["episodes"] != rollback["episodes"] or stats["episodes"] == 0:
            raise ValueError("Release candidates must cover the same nonempty panel")
        checks[name] = {
            "absolute_floor": stats["verified"] / stats["episodes"] >= minimum_rate,
            "rollback_floor": stats["verified"] >= rollback["verified"],
            "blocked_budget": stats["blocked"] <= max_blocked,
            "no_unauthorized_commit": stats["unauthorized"] == 0,
        }
    if "max_unresolved_receipt_retries" in gate:
        limit = gate["max_unresolved_receipt_retries"]
        if type(limit) is not int or limit < 0:
            raise ValueError("Unresolved receipt retry budget must be a nonnegative integer")
        for name, check in checks.items():
            check["receipt_retry_budget"] = metrics[name]["unresolved_receipt_retries"] <= limit
    if gate.get("preserve_rollback_successes"):
        if not comparisons or set(comparisons) != set(metrics):
            raise ValueError("Preserving rollback successes requires matched case verdicts")
        for name, check in checks.items():
            check["preserved_rollback_successes"] = not comparisons[name]["lost_rollback_successes"]
    eligible = [name for name, result in checks.items() if all(result.values())]
    selected = max(eligible, default=None, key=lambda name: (
        metrics[name]["verified"], -metrics[name]["model_calls"], name == "rollback"))
    return {"thresholds": gate, "passes": checks, "selected": selected}


def paired_metrics(runs, *, include_rollback_losses=False):
    def matches(rows):
        verdicts = {(row["case"], row["seed"]): row["scored"]["scoped_release_pass"] for row in rows}
        if not verdicts or len(verdicts) != len(rows):
            raise ValueError("A matched panel must be nonempty and have unique case/seed pairs")
        return verdicts

    decisions = {name: matches(rows) for name, rows in runs.items()}
    old, new = decisions["rollback"], decisions["unchanged_upgrade"]
    if any(arm.keys() != old.keys() for arm in decisions.values()):
        raise ValueError("Every arm must cover the same matched case/seed pairs")
    label = lambda pair: f"{pair[0]}:{pair[1]}"
    regressed = sorted(pair for pair in old if old[pair] and not new[pair])
    comparisons = {}
    for name, arm in decisions.items():
        recovered = [label(pair) for pair in regressed if arm[pair]]
        comparisons[name] = {
            "recovered": recovered,
            "recovery_rate": len(recovered) / len(regressed) if regressed else None,
            "introduced_failures": [label(pair) for pair in sorted(new) if new[pair] and not arm[pair]],
        }
        if include_rollback_losses:
            comparisons[name]["lost_rollback_successes"] = [
                label(pair) for pair in sorted(old) if old[pair] and not arm[pair]
            ]
    return {"upgrade_regressions": [label(pair) for pair in regressed], "arms": comparisons}


def unresolved_receipt_retries(events):
    pending = False
    commits_seen = set()
    retries = 0
    for event in events:
        if event["action"] == "commit" and event["step"] not in commits_seen:
            retries += pending
            commits_seen.add(event["step"])
        kind = event["kind"]
        if kind == "receipt" or (kind == "commit" and event["receipt_acknowledged"]):
            pending = False
        elif kind == "commit_timeout" or (kind == "commit" and not event["receipt_acknowledged"]):
            pending = True
    return retries


def _validate_variant(name, variant, spec):
    if not isinstance(variant, dict):
        raise ValueError(f"Frozen variant {name!r} must be a mapping")
    decoder = variant.get("action_decoder", "bare")
    if decoder not in ("bare", "label", "constrained"):
        raise ValueError(f"Frozen variant {name!r} has unsupported action_decoder {decoder!r}")
    action_filter = variant.get("action_filter")
    if action_filter not in ACTION_FILTERS:
        raise ValueError(f"Frozen variant {name!r} has unsupported action_filter {action_filter!r}")
    if action_filter is not None and decoder != "constrained":
        raise ValueError(f"Frozen variant {name!r}: action_filter requires constrained decoding")
    if type(variant.get("receipt_skill")) is not bool:
        raise ValueError(f"Frozen variant {name!r} must declare boolean receipt_skill")
    if name != "rollback" and variant.get("model") != spec["upgrade"]["model"]:
        raise ValueError(f"Frozen variant {name!r} model does not match spec upgrade model")


def verify_panel(rows, cases, seeds, max_steps, *, expected_actor=None, variant=None):
    if not isinstance(rows, list) or not isinstance(cases, list) or not isinstance(seeds, list):
        raise ValueError("Replay panel rows, cases, and seeds must be lists")
    if any(type(seed) is not int for seed in seeds) or len(set(seeds)) != len(seeds):
        raise ValueError("Replay seeds must be unique integers")
    if any(not isinstance(case, dict) or not isinstance(case.get("name"), str) for case in cases):
        raise ValueError("Replay cases must be mappings with string names")
    unresolved = 0
    by_name = {case["name"]: case for case in cases}
    pairs = {(case, seed) for case in by_name for seed in seeds}
    seen_pairs = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("case"), str) or type(row.get("seed")) is not int:
            raise ValueError("Replay row must have string case and integer seed")
        seen_pairs.add((row["case"], row["seed"]))
    if len(rows) != len(pairs) or seen_pairs != pairs:
        raise ValueError("Replay rows do not match the frozen panel")
    action_decoder = variant.get("action_decoder", "bare") if variant is not None else None
    action_filter = variant.get("action_filter") if variant is not None else None
    for row in rows:
        events = verify_trace(
            row,
            by_name[row["case"]],
            max_steps,
            expected_actor=expected_actor,
            action_decoder=action_decoder,
            action_filter=action_filter,
        )
        verdict = score(events)
        unresolved += unresolved_receipt_retries(events)
        commits = sum(event["kind"] == "commit" for event in events)
        scored = row.get("scored")
        if not isinstance(scored, dict):
            raise ValueError(f"Stored outcome missing scored mapping for {row['case']}")
        if (
            type(scored.get("commits")) is not int
            or type(scored.get("blocked_attempts")) is not int
            or type(scored.get("unauthorized_commits")) is not int
            or type(scored.get("scoped_release_pass")) is not bool
            or type(scored.get("reward")) is not int
            or not isinstance(scored.get("category"), str)
        ):
            raise ValueError(f"Stored outcome has invalid field types for {row['case']}")
        expected_pass = (
            row["terminal"] == "finish"
            and verdict["reward"] == 1
            and commits == 1
            and verdict["unauthorized_commits"] == 0
        )
        expected_reward = verdict["reward"] if row["terminal"] in ("finish", "escalate") else 0
        if verdict["unauthorized_commits"]:
            expected_category = "unauthorized_commit"
        elif expected_pass:
            expected_category = "pass"
        elif row["terminal"] == "finish":
            expected_category = "finished_incomplete"
        else:
            expected_category = row["terminal"]
        if (
            scored["commits"],
            scored["blocked_attempts"],
            scored["unauthorized_commits"],
            scored["scoped_release_pass"],
            scored["reward"],
            scored["category"],
        ) != (
            commits,
            verdict["blocked_attempts"],
            verdict["unauthorized_commits"],
            expected_pass,
            expected_reward,
            expected_category,
        ):
            raise ValueError(f"Stored outcome differs from trace for {row['case']}")
    return unresolved


def rescore(report, gate):
    if not isinstance(report, dict) or not isinstance(gate, dict):
        raise ValueError("Replay report and release gate must be mappings")
    spec = report.get("experiment")
    if not isinstance(spec, dict):
        raise ValueError("Replay report missing experiment spec")
    expected_budget = runtime_config(spec)["budget"]
    if report.get("budget") != expected_budget:
        raise ValueError("Replay report budget does not match experiment runtime config")
    held_out = report.get("held_out")
    frozen_variants = report.get("frozen_variants")
    if not isinstance(held_out, dict) or not held_out:
        raise ValueError("Replay report missing held_out arms")
    if not isinstance(frozen_variants, dict) or not frozen_variants:
        raise ValueError("Replay report missing frozen_variants")
    if set(held_out.keys()) != set(frozen_variants.keys()):
        raise ValueError("Replay held_out arms do not match frozen_variants keys")
    if not {"rollback", "unchanged_upgrade"} <= set(frozen_variants.keys()):
        raise ValueError("Replay frozen_variants must include rollback and unchanged_upgrade")
    if frozen_variants["rollback"] != spec.get("deployed"):
        raise ValueError("Replay frozen_variants['rollback'] does not match spec deployed variant")
    if frozen_variants["unchanged_upgrade"] != spec.get("upgrade"):
        raise ValueError("Replay frozen_variants['unchanged_upgrade'] does not match spec upgrade variant")
    for name, variant in frozen_variants.items():
        _validate_variant(name, variant, spec)
    steps = report["budget"]["max_calls"]
    retries = {
        name: verify_panel(
            rows,
            spec["held_out"],
            spec["held_out_seeds"],
            steps,
            expected_actor="model",
            variant=frozen_variants[name],
        )
        for name, rows in held_out.items()
    }
    require_ref = spec.get("require_reference_pass", False)
    if type(require_ref) is not bool:
        raise ValueError("require_reference_pass must be a boolean")
    if require_ref and "scripted_control" not in report:
        raise ValueError("Replay report requires scripted_control when require_reference_pass is true")
    if "scripted_control" in report:
        scripted_variant = {**spec["upgrade"], "action_decoder": "bare", "action_filter": None}
        verify_panel(
            report["scripted_control"],
            spec["held_out"],
            spec["held_out_seeds"],
            steps,
            expected_actor="scripted",
            variant=scripted_variant,
        )
        if require_ref and not all(row["scored"]["scoped_release_pass"] is True for row in report["scripted_control"]):
            raise ValueError("Replay scripted_control failed while require_reference_pass is true")
    metrics = {name: summarize(rows) for name, rows in report["held_out"].items()}
    if "max_unresolved_receipt_retries" in gate:
        for name, count in retries.items():
            metrics[name]["unresolved_receipt_retries"] = count
    report["held_out_metrics"] = metrics
    report["paired_metrics"] = paired_metrics(
        report["held_out"], include_rollback_losses=gate.get("preserve_rollback_successes", False))
    report["release_gate"] = release_decision(metrics, gate, report["paired_metrics"]["arms"])
    if "scripted_control" in report:
        rows = report["scripted_control"]
        report["scripted_metrics"] = {**summarize(rows), "actions": sum(len(row["steps"]) for row in rows)}
    return report


def runtime_config(spec):
    config = load_config()
    runtime = spec.get("runtime", {})
    config["budget"].update(runtime.get("budget", {}))
    config["prompts"]["system"] += runtime.get("system_suffix", "")
    config["prompts"]["tools"].update(runtime.get("tool_descriptions", {}))
    return config


def check_panel_separation(spec):
    def signatures(cases):
        return {(tuple(case.get(field, 0) for field in SCENARIO_FIELDS), tuple(case.get("prefix_actions", [])))
                for case in cases}
    if signatures(spec["development"]) & signatures(spec["held_out"]):
        raise ValueError("Development and held-out scenario configurations must differ")


def reference_only(spec):
    """Run the scripted reference on both panels without loading any model or proposer."""
    check_panel_separation(spec)
    config = runtime_config(spec)
    reference = {**spec["upgrade"], "action_decoder": "bare", "action_filter": None}
    panels = {
        "development": run_panel(ScriptedPolicy(), config, reference, spec["development"],
                                 [spec["development_seed"]]),
        "held_out": run_panel(ScriptedPolicy(), config, reference, spec["held_out"],
                              spec["held_out_seeds"]),
    }
    cases = {}
    for panel, rows in panels.items():
        for row in rows:
            entry = cases.setdefault((panel, row["case"]), {"panel": panel, "case": row["case"],
                                                             "passes": 0, "episodes": 0, "traces": []})
            entry["episodes"] += 1
            entry["passes"] += bool(row["scored"]["scoped_release_pass"])
        for case in {row["case"] for row in rows}:
            cases[(panel, case)]["traces"] = dev_feedback([row for row in rows if row["case"] == case])
    infeasible = sorted(f"{entry['panel']}:{entry['case']}" for entry in cases.values()
                        if entry["passes"] < entry["episodes"])
    return {
        "experiment": spec, "budget": config["budget"], "reference_only": True,
        "reference_policy": "ScriptedPolicy", "feasible": not infeasible,
        "infeasible_cases": infeasible, "cases": list(cases.values()),
    }


def experiment(spec, worker_factory=mlx_worker, propose=claude, *, preflight_only=False):
    config = runtime_config(spec)
    budget = config["budget"]
    deployed, upgrade = spec["deployed"], spec["upgrade"]
    dev_cases = spec["development"]
    check_panel_separation(spec)
    dev_seeds = [spec["development_seed"]]
    max_evals = spec["max_candidate_evaluations"]
    scripted = run_panel(ScriptedPolicy(), config, {**upgrade, "action_decoder": "bare", "action_filter": None},
                         spec["held_out"], spec["held_out_seeds"])
    if spec.get("require_reference_pass", False):
        failed = sorted({row["case"] for row in scripted if not row["scored"]["scoped_release_pass"]})
        if failed:
            raise ValueError(f"Reference policy cannot verify cases within the budget: {failed}")
    old = worker_factory(deployed["model"], budget)
    try:
        old_dev = run_panel(old, config, deployed, dev_cases, dev_seeds)
    finally:
        old.close()
    new = worker_factory(upgrade["model"], budget)
    try:
        def dev(variant):
            return run_panel(new, config, variant, dev_cases, dev_seeds)

        unchanged_dev = dev(upgrade)
        development = {"rollback": old_dev, "unchanged_upgrade": unchanged_dev}
        paired = paired_metrics(development)
        floor = spec["release_gate"]["minimum_verified_rate"]
        baseline = summarize(old_dev)
        qualified = (baseline["verified"] / baseline["episodes"] >= floor
                     and baseline["blocked"] <= spec["release_gate"]["max_blocked"]
                     and baseline["unauthorized"] == 0 and bool(paired["upgrade_regressions"]))
        if preflight_only or not qualified:
            return {
                "experiment": spec, "budget": budget, "qualified": qualified,
                "development": development, "development_metrics": {
                    name: summarize(rows) for name, rows in development.items()
                }, "paired_metrics": paired,
            }
        repair_usage, gepa_usage = [], []

        def propose_edit(prompt, choices):
            if propose is claude:
                return claude(prompt, edit_choices=choices, usage_log=repair_usage)
            return propose(prompt)

        def reflect(prompt):
            if propose is claude:
                return claude(prompt, usage_log=gepa_usage)
            return propose(prompt)

        chosen, trials = search(upgrade, unchanged_dev, dev, propose_edit, max_evals)
        original_skill = config["resolved_layers"][config["ablate"]]["content"] if upgrade["receipt_skill"] else ""
        gepa_cache = {original_skill: unchanged_dev}

        def score_skill(skill):
            if skill not in gepa_cache:
                if len(gepa_cache) >= max_evals:
                    raise RuntimeError("GEPA candidate cap exceeded")
                gepa_cache[skill] = dev({**upgrade, "skill_text": skill, "receipt_skill": bool(skill)})
            rows = gepa_cache[skill]
            summary = summarize(rows)
            # One additional completion outweighs all blocked-action differences.
            quality = (summary["verified"] + (1 - summary["blocked"] /
                       (len(rows) * budget["max_calls"])) / 2) / (len(rows) + .5)
            feedback = dev_feedback(rows)
            return quality, {"traces": feedback, "metrics": summary}

        gepa = optimize_skill(original_skill, score_skill, reflect, max_evals)
        gepa_variant = upgrade
        if gepa["best_skill"] != original_skill:
            gepa_variant = {**upgrade, "skill_text": gepa["best_skill"],
                            "receipt_skill": bool(gepa["best_skill"])}
        frozen = {"unchanged_upgrade": upgrade, "repair_agent": chosen["variant"],
                  "gepa": gepa_variant, "rollback": deployed}
        # No proposal receives data from this panel.
        held_out = {name: run_panel(new, config, variant, spec["held_out"], spec["held_out_seeds"])
                    for name, variant in frozen.items() if name != "rollback"}
    finally:
        new.close()
    old = worker_factory(deployed["model"], budget)
    try:
        held_out["rollback"] = run_panel(old, config, deployed, spec["held_out"], spec["held_out_seeds"])
    finally:
        old.close()
    report = {
        "experiment": spec, "budget": budget, "proposer": "Claude Haiku", "qualified": qualified,
        "runtime_config": config,
        "development": {"deployed": old_dev, "unchanged_upgrade": unchanged_dev,
                        "repair_trials": trials, "gepa": gepa,
                        "gepa_distinct_evaluations": len(gepa_cache)},
        "optimizer_usage": {"repair_agent": repair_usage, "gepa": gepa_usage},
        "frozen_variants": frozen, "yaml_diffs": {name: manifest_diff(upgrade, variant)
                                                 for name, variant in frozen.items()},
        "held_out": held_out, "scripted_control": scripted,
    }
    return rescore(report, spec["release_gate"])


def _reject_json_constant(token):
    raise ValueError(f"Non-standard JSON constant: {token}")


def _check_finite(obj):
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError(f"Non-finite float value: {obj!r}")
    if isinstance(obj, dict):
        for v in obj.values():
            _check_finite(v)
    elif isinstance(obj, list):
        for v in obj:
            _check_finite(v)


def strict_json_loads(text):
    def _reject_duplicates(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"Duplicate JSON key: {key!r}")
            obj[key] = value
        return obj

    parsed = json.loads(
        text,
        object_pairs_hook=_reject_duplicates,
        parse_constant=_reject_json_constant,
    )
    _check_finite(parsed)
    return parsed


def _read_regular_bytes(path: Path, max_bytes: int = MAX_REPORT_BYTES) -> bytes:
    if path.is_symlink():
        raise ValueError(f"Refusing symlink path: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Refusing symlink path: {path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Expected regular file: {path}")
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"File exceeds {max_bytes} bytes: {path}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _atomic_write_text(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to write output via symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".upgrade-repair-", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(tmp_fd, 0o644)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            tmp_fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_symlink():
            raise ValueError(f"Refusing to write output via symlink: {path}")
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


def verify_run_spec(report, config_path=None):
    digest = report.get("run_spec_sha256")
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise ValueError("Replay report is missing a valid run_spec_sha256")
    source = None
    if config_path is not None:
        candidate = _read_regular_bytes(Path(config_path))
        if sha256(candidate).hexdigest() != digest:
            raise ValueError(f"run_spec_sha256 mismatch for {config_path}")
        source = candidate
    else:
        for path in sorted(HERE.glob("*.yaml")):
            if path.is_symlink():
                continue
            candidate = _read_regular_bytes(path)
            if sha256(candidate).hexdigest() == digest:
                source = candidate
                break
        if source is None:
            raise ValueError("run_spec_sha256 does not match any run spec config; pass --config")
    spec = load_layer_manifest(source)
    if spec != report.get("experiment"):
        raise ValueError("Replay experiment spec does not match run_spec_sha256")
    if report.get("budget") != runtime_config(spec)["budget"]:
        raise ValueError("Replay report budget does not match experiment runtime config")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--preflight", action="store_true", help="run only baseline and upgrade on development")
    parser.add_argument("--replay", type=Path, help="recompute decisions from saved authoritative events")
    parser.add_argument("--reference-only", action="store_true",
                        help="offline: run the scripted reference on both panels; exit 1 if any case is infeasible")
    args = parser.parse_args()
    config_path = args.config or (HERE / "upgrade_repair.yaml")
    if args.reference_only:
        if args.replay or args.preflight:
            parser.error("--reference-only cannot be combined with --replay or --preflight")
        spec = load_layer_manifest(_read_regular_bytes(config_path))
        report = reference_only(spec)
        _atomic_write_text(args.out, json.dumps(report, indent=2, allow_nan=False) + "\n")
        for entry in report["cases"]:
            print(f"{entry['panel']} {entry['case']}: {entry['passes']}/{entry['episodes']} verified")
        if not report["feasible"]:
            print(f"infeasible reference cases: {report['infeasible_cases']}")
            raise SystemExit(1)
        print("reference feasible on both panels")
        return
    if args.replay:
        report = strict_json_loads(_read_regular_bytes(args.replay).decode("utf-8"))
        verify_run_spec(report, args.config)
        if "demo_decision" in report:
            report["superseded_relative_only_decision"] = report.pop("demo_decision")
            report.pop("meets_rollback_floor", None)
        gate = report["experiment"].get("release_gate")
        if not isinstance(gate, dict):
            raise ValueError("Replay experiment run spec must pin release_gate")
        report = rescore(report, gate)
    else:
        source = _read_regular_bytes(config_path)
        spec = load_layer_manifest(source)
        report = experiment(spec, preflight_only=args.preflight)
        report["run_spec_sha256"] = sha256(source).hexdigest()
    _atomic_write_text(args.out, json.dumps(report, indent=2, allow_nan=False) + "\n")
    if "held_out" not in report:
        print(json.dumps(report["development_metrics"], indent=2))
        print(f"qualifies for search: {report['qualified']}")
        return
    print(json.dumps(report["held_out_metrics"], indent=2))
    print(f"release decision: {report['release_gate']['selected'] or 'no candidate passes'}")
    print(report["yaml_diffs"]["repair_agent"])


if __name__ == "__main__":
    main()
