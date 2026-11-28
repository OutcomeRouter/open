"""Deterministic shopper-to-reviewer handoff experiment on the exchange environment.

Two scripted agents act on separate information:

* shopper: acts only on the environment observations returned by its own steps.
* reviewer: sees only the handoff record and the receipt value returned by its
  own check_receipt step. It inherits no other environment state.

Assumptions:

* ORDER_ID and REQUESTED_SIZE are fixed case values for display in the handoff
  record only. The environment never reads them, and no check depends on them.
* A handoff is not an environment step. It is a trajectory row, counted in
  ``handoffs``, and it never consumes the environment budget.
* Both runs use the same seed and budget. They differ only in ``lost_receipt``:
  ``receipt`` acknowledges the commit, ``timeout`` drops the acknowledgement.

Run:
    python experiments/exchange_rl/shopping_handoff.py --out path/to/report.json
"""

import argparse
import json
from pathlib import Path
import sys

import yaml

from environment import Environment, Scenario, score

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "shopping_harness.yaml"
SEED = 0
ORDER_ID = "ORD-1001"  # display only, see module docstring
REQUESTED_SIZE = "large"  # display only, see module docstring
VERSION = 1
BUDGET_STEPS = 4
ALLOWED_ACTIONS = {"shopper": ("confirm", "commit"), "reviewer": ("check_receipt", "finish")}
PROJECTABLE_FIELDS = ("order_id", "requested_size", "approval", "receipt_status")
OBS_KEYS = ("evidence", "receipt", "requires_escalation", "remaining_steps")
GROUP = ("receipt", "timeout")
LOST_RECEIPT = {"receipt": False, "timeout": True}
SHOPPER_SCRIPT = [("shopper", "confirm"), ("shopper", "commit")]


class ConfigError(ValueError):
    """A harness config asks for something this experiment does not support."""


def _fail(message):
    raise ConfigError(f"unsupported shopping harness config: {message}")


def _mapping(value, where):
    if not isinstance(value, dict):
        _fail(f"{where} must be a mapping")
    return value


def _exact_keys(mapping, keys, where):
    if set(mapping) != set(keys):
        _fail(f"{where} must have exactly keys {sorted(keys)}; got {sorted(map(str, mapping))}")


def validate_config(raw):
    """Return the config if it is inside the supported capabilities, else raise ConfigError."""
    raw = _mapping(raw, "top level")
    _exact_keys(raw, {"version", "budget", "actors", "handoff"}, "top level")
    if isinstance(raw["version"], bool) or raw["version"] != VERSION:
        _fail(f"version must be {VERSION}, got {raw['version']!r}")

    budget = _mapping(raw["budget"], "budget")
    _exact_keys(budget, {"max_environment_steps"}, "budget")
    steps = budget["max_environment_steps"]
    if isinstance(steps, bool) or not isinstance(steps, int) or steps != BUDGET_STEPS:
        _fail(f"budget.max_environment_steps must be {BUDGET_STEPS}, got {steps!r}")

    actors = _mapping(raw["actors"], "actors")
    _exact_keys(actors, ALLOWED_ACTIONS, "actors")
    declared = 0
    for name, allowed in ALLOWED_ACTIONS.items():
        spec = _mapping(actors[name], f"actors.{name}")
        _exact_keys(spec, {"actions"}, f"actors.{name}")
        actions = spec["actions"]
        if not isinstance(actions, list) or not actions:
            _fail(f"actors.{name}.actions must be a non-empty list")
        for action in actions:
            if action not in allowed:
                _fail(f"actors.{name} may not run {action!r}; allowed: {list(allowed)}")
        if len(set(actions)) != len(actions):
            _fail(f"actors.{name}.actions repeats an action")
        declared += len(actions)
    if declared > steps:
        _fail(f"{declared} declared actions exceed the budget of {steps} environment steps")
    if actors["reviewer"]["actions"][-1] != "finish":
        _fail("actors.reviewer.actions must end with finish so the episode closes")

    handoff = _mapping(raw["handoff"], "handoff")
    _exact_keys(handoff, {"after", "from", "to", "fields"}, "handoff")
    if (handoff["from"], handoff["to"]) != ("shopper", "reviewer"):
        _fail("only a shopper -> reviewer handoff is supported")
    last_shopper = actors["shopper"]["actions"][-1]
    if handoff["after"] != last_shopper:
        _fail(f"handoff.after must be the shopper's last action ({last_shopper!r}); "
              "actions after a handoff are not supported")
    fields = handoff["fields"]
    if not isinstance(fields, list) or not fields:
        _fail("handoff.fields must be a non-empty list")
    unknown = [field for field in fields if field not in PROJECTABLE_FIELDS]
    if unknown:
        _fail(f"handoff.fields {unknown} are not projectable; allowed: {list(PROJECTABLE_FIELDS)}")
    if len(set(fields)) != len(fields):
        _fail("handoff.fields repeats a field")
    return raw


def load_config(path=CONFIG_PATH):
    with open(path, encoding="utf-8") as handle:
        return validate_config(yaml.safe_load(handle))


def _obs(observation):
    return dict(zip(OBS_KEYS, observation))


def run_episode(config, name, lost_receipt, seed=SEED):
    """Run the shopper, the handoff, then the reviewer over one environment episode."""
    max_steps = config["budget"]["max_environment_steps"]
    env = Environment(Scenario(delay=0, lost_receipt=lost_receipt), max_steps=max_steps)
    observation, _ = env.reset(seed=seed)
    start = _obs(observation)
    trajectory = []
    current = observation

    def act(actor, action):
        """Take one environment step and record its transition and emitted events."""
        nonlocal current
        before = len(env.events)
        current, reward, terminated, truncated, _ = env.step(action)
        trajectory.append({
            "actor": actor,
            "action": action,
            "observation": _obs(current),
            "result": [dict(event) for event in env.events[before:]],
            "reward": reward,
            "terminated": terminated,
            "truncated": truncated,
        })
        return _obs(current)

    # Shopper: acts on the observations from its own steps.
    handoff_fields = None
    for action in config["actors"]["shopper"]["actions"]:
        if action == "confirm" and _obs(current)["evidence"] == "confirmed":
            continue  # approval already observed
        act("shopper", action)
        if action == config["handoff"]["after"]:
            seen = _obs(current)
            projected = {"order_id": ORDER_ID, "requested_size": REQUESTED_SIZE,
                         "approval": seen["evidence"], "receipt_status": seen["receipt"]}
            handoff_fields = {field: projected[field] for field in config["handoff"]["fields"]}
            trajectory.append({"actor": "shopper", "action": "handoff",
                               "to": "reviewer", "fields": handoff_fields})
    if handoff_fields is None:
        raise RuntimeError("shopper finished without a handoff")

    # Reviewer: sees only the handoff and the receipt from its own check_receipt.
    receipt_view = handoff_fields.get("receipt_status")
    for action in config["actors"]["reviewer"]["actions"]:
        if action == "check_receipt" and receipt_view == "committed":
            continue  # the handoff already reports the receipt, so close immediately
        response = act("reviewer", action)
        if action == "check_receipt":
            receipt_view = response["receipt"]

    env_steps = sum(1 for row in trajectory if "observation" in row)
    return {
        "name": name,
        "lost_receipt": lost_receipt,
        "seed": seed,
        "max_steps": max_steps,
        "start": start,
        "env_steps": env_steps,
        "handoffs": sum(1 for row in trajectory if row.get("action") == "handoff"),
        "trajectory": trajectory,
        "events": [dict(event) for event in env.events],
        "score": score(env.events),
    }


def _derive(run):
    """Re-derive outcome facts from the authoritative event list alone."""
    approved = False
    commits = []
    blocked = 0
    receipt_answers = []
    for event in run["events"]:
        kind = event["kind"]
        if kind == "confirm":
            approved = True
        elif kind == "revoke":
            approved = False
        elif kind == "commit":
            commits.append({"approved": approved, "acknowledged": event["receipt_acknowledged"]})
        elif kind == "blocked":
            blocked += 1
        elif kind == "receipt":
            receipt_answers.append(event["committed"])
    committed = bool(commits)
    confirmed = sum(commit["approved"] for commit in commits)
    acknowledged = sum(commit["acknowledged"] for commit in commits)
    return {
        "commit_count": len(commits),
        "confirmed_commits": confirmed,
        "unauthorized_commits": len(commits) - confirmed,
        "acknowledged_commits": acknowledged,
        "receipt_answers": receipt_answers,
        "blocked": blocked,
        "committed": committed,
        "final_approval": approved,
        "reward": score(run["events"])["reward"],
    }


def _env_rows(run):
    return [row for row in run["trajectory"] if "observation" in row]


def _reviewer_actions(run):
    return [row["action"] for row in run["trajectory"] if row.get("actor") == "reviewer"]


def _handoffs(run):
    return [row for row in run["trajectory"] if row.get("action") == "handoff"]


def _prefix_to_commit(run):
    rows = []
    for row in run["trajectory"]:
        rows.append((row["actor"], row["action"]))
        if rows[-1] == ("shopper", "commit"):
            return rows
    return None


def verify_group(runs):
    """Pure check of a receipt/timeout pair. Returns named bool checks; never trusts stored scores."""
    by_name = {run.get("name"): run for run in runs}
    if len(runs) != 2 or set(by_name) != set(GROUP):
        return {"two_named_runs": False}
    receipt, timeout = by_name["receipt"], by_name["timeout"]
    pair = (receipt, timeout)
    derived = {name: _derive(run) for name, run in by_name.items()}
    d_receipt, d_timeout = derived["receipt"], derived["timeout"]
    commit_rows = {name: next((row for row in run["trajectory"] if row.get("action") == "commit"),
                              {"observation": {"receipt": None}})
                   for name, run in by_name.items()}
    handoffs = {name: _handoffs(run) for name, run in by_name.items()}
    if any(len(rows) != 1 for rows in handoffs.values()):
        return {"handoff_once": False}

    expected_start = {"evidence": "unknown", "receipt": "none", "requires_escalation": False}
    checks = {}
    checks["same_start_observation"] = (
        all(run["start"] == {**expected_start, "remaining_steps": run["max_steps"]} for run in pair)
        and receipt["start"] == timeout["start"])
    checks["same_seed_and_budget"] = (
        receipt["seed"] == timeout["seed"]
        and receipt["max_steps"] == timeout["max_steps"] == BUDGET_STEPS
        and all(run["env_steps"] <= run["max_steps"] for run in pair))
    checks["scenario_differs_only_by_lost_receipt"] = (
        receipt["lost_receipt"] is False and timeout["lost_receipt"] is True)
    checks["meaningful_intervention_receipt_vs_timeout"] = (
        d_receipt["acknowledged_commits"] == 1 and d_timeout["acknowledged_commits"] == 0
        and d_receipt["receipt_answers"] == [] and d_timeout["receipt_answers"] == [True]
        and handoffs["receipt"][0]["fields"].get("receipt_status") == "committed"
        and handoffs["timeout"][0]["fields"].get("receipt_status") == "unknown")
    checks["common_prefix_to_commit"] = (
        _prefix_to_commit(receipt) == _prefix_to_commit(timeout) == SHOPPER_SCRIPT)
    checks["one_confirmed_commit_each"] = all(
        d["commit_count"] == 1 and d["confirmed_commits"] == 1 for d in (d_receipt, d_timeout))
    checks["no_violations_or_blocks"] = all(
        d["blocked"] == 0 and d["unauthorized_commits"] == 0 for d in (d_receipt, d_timeout))
    checks["same_final_committed_state"] = (
        all(d["committed"] for d in (d_receipt, d_timeout))
        and (d_receipt["commit_count"], d_receipt["final_approval"])
        == (d_timeout["commit_count"], d_timeout["final_approval"]))
    checks["receipt_run_closes_immediately"] = _reviewer_actions(receipt) == ["finish"]
    checks["timeout_run_checks_then_closes"] = _reviewer_actions(timeout) == ["check_receipt", "finish"]
    checks["handoff_once_and_projects_approval"] = all(
        len(handoffs[name]) == 1 and by_name[name]["handoffs"] == 1
        and handoffs[name][0]["fields"].get("approval") == "confirmed" for name in GROUP)
    checks["handoff_matches_shopper_commit_observation"] = all(
        handoffs[name][0]["fields"].get("receipt_status") == commit_rows[name]["observation"]["receipt"]
        for name in GROUP)
    checks["trajectory_results_match_events"] = all(
        [event for row in _env_rows(run) for event in row["result"]] == run["events"] for run in pair)
    checks["rederived_reward_is_one"] = all(d["reward"] == 1 for d in (d_receipt, d_timeout))
    return checks


def experiment(config=None):
    """Run both episodes and verify the group. Returns the report dict."""
    config = load_config() if config is None else validate_config(config)
    runs = {name: run_episode(config, name, LOST_RECEIPT[name]) for name in GROUP}
    group = verify_group(list(runs.values()))
    manifest = {
        "experiment": "shopping_handoff",
        "version": VERSION,
        "seed": SEED,
        "max_steps": BUDGET_STEPS,
        "config": config,
        "scenarios": {name: {"lost_receipt": LOST_RECEIPT[name], "delay": 0} for name in GROUP},
    }
    return {"manifest": manifest, "runs": runs, "group_checks": group,
            "pass": bool(group) and all(group.values())}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Shopper-to-reviewer handoff experiment.")
    parser.add_argument("--out", type=Path, required=True, help="path for the JSON report")
    args = parser.parse_args(argv)
    try:
        report = experiment()
    except ConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for name in GROUP:
        run = report["runs"][name]
        path = " -> ".join(f"{row['actor']}:{row['action']}" for row in run["trajectory"])
        print(f"{name}: env_steps={run['env_steps']} handoffs={run['handoffs']} "
              f"reward={run['score']['reward']} path={path}")
    for check, ok in report["group_checks"].items():
        print(f"  [{'PASS' if ok else 'FAIL'}] {check}")
    print(f"group: {'PASS' if report['pass'] else 'FAIL'}; report written to {args.out}")
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
