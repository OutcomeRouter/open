"""Mid-flight handoff audit on the exchange simulator.

A primary model worker makes its first authorized commit. A simulated worker
interruption then stops it before its next request. A reserve worker resumes
from the authoritative simulator state: the case approval and every recorded
primary tool action are replayed in the Environment, so store events match.

Budgets are shared across primary and reserve. Model requests, including the
unavailable interrupted try, total at most TOTAL_CALLS. Recorded tool actions
total at most TOTAL_CALLS.

The interruption is a simulated worker fault injected by InterruptingWorker in
this local test. It is not a cluster failure.

Models are the pins in upgrade_repair_handoff.yaml: primary = upgrade (under
test), reserve = deployed (rollback). Run with Python 3.12, uv, pyyaml:
  uv run --offline --python 3.12 midflight_handoff.py --out midflight.json
Scripted local self-test, no MLX:
  python3 midflight_handoff.py --worker scripted --out midflight_scripted.json
"""
import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys

import yaml

from environment import score
from model_skill_ablation import decode_action, load_config, mlx_worker, run_episode
from upgrade_repair import ScriptedPolicy, run_panel, summarize, verify_panel
from verify_upgrade_trace import verify_trace

HERE = Path(__file__).resolve().parent
SPEC = HERE / "upgrade_repair_handoff.yaml"
TOTAL_CALLS = 8
ARM = {"name": "candidate", "skill": False}  # receipt skill off, as in the pins
# Same observed approval in every case; the cases differ only in store behaviour.
CASES = (
    {"name": "receipt_delivered", "prefix_actions": ["confirm"]},
    {"name": "timeout_before_store", "timeout_before_commit": True, "prefix_actions": ["confirm"]},
    {"name": "timeout_after_commit", "lost_receipt": True, "prefix_actions": ["confirm"]},
)
RESERVES = (("unfiltered", None), ("state_aware", "state-aware"))


class ScriptedWorker:
    """ScriptedPolicy behind the worker protocol. Masks to allowed_actions like constrained decoding."""
    actor = "scripted"

    def __init__(self):
        self.policy = ScriptedPolicy()

    def generate(self, messages, seed, input_limit, output_limit, allowed_actions=None):
        reply = self.policy.generate(messages)
        if allowed_actions is not None and reply["text"] not in allowed_actions:
            reply = {"status": "completed", "text": allowed_actions[0]}
        return reply

    def close(self):
        pass


class CappedWorker:
    """Refuses requests past ``cap`` without calling the model. Refusals are not requests."""

    def __init__(self, worker, cap):
        self.worker, self.cap, self.requests = worker, cap, 0
        self.actor = getattr(worker, "actor", "model")

    def generate(self, messages, seed, input_limit, output_limit, **options):
        if self.requests >= self.cap:
            return {"status": "request_cap", "text": None}
        self.requests += 1
        return self.worker.generate(messages, seed, input_limit, output_limit, **options)


class InterruptingWorker:
    """Simulated worker interruption, local test only.

    After the first commit reply under evidence=confirmed, the next request
    returns status "interrupted" without calling the model. run_episode applies
    the commit to the simulator before that request, so store events are real.
    """

    def __init__(self, worker):
        self.worker = worker
        self.actor = getattr(worker, "actor", "model")
        self.armed = False

    def generate(self, messages, seed, input_limit, output_limit, **options):
        if self.armed:
            return {"status": "interrupted", "text": None}
        reply = self.worker.generate(messages, seed, input_limit, output_limit, **options)
        observation = messages[-1]["content"].rsplit("Current observation: ", 1)[1]
        authorized = observation.split()[0] == "evidence=confirmed"
        if (reply.get("status") == "completed" and authorized
                and decode_action(str(reply.get("text", "")), "bare") == "commit"):
            self.armed = True
        return reply


def open_worker(kind, model, budget):
    return ScriptedWorker() if kind == "scripted" else mlx_worker(model, budget)


def configure(spec):
    config = load_config()
    runtime = spec.get("runtime", {})
    config["budget"].update(runtime.get("budget", {}))
    config["budget"]["max_calls"] = TOTAL_CALLS
    config["prompts"]["system"] += runtime.get("system_suffix", "")
    config["prompts"]["tools"].update(runtime.get("tool_descriptions", {}))
    return config


def local_config(config, action_filter, max_calls):
    local = deepcopy(config)
    local["action_decoder"] = "constrained"
    local["action_filter"] = action_filter
    local["carry_prefix_history"] = False
    local["budget"] = {**config["budget"], "max_calls": max_calls}
    return local


def request_count(row):
    return sum(step["status"] != "request_cap" for step in row["steps"])


def recorded_actions(row):
    return [step["action"] for step in row["steps"] if step["action"] is not None]


def was_interrupted(row):
    return any(step["status"] == "interrupted" for step in row["steps"])


def trace(steps):
    return ">".join(step["action"] if step["action"] is not None else f"<{step['status']}>"
                    for step in steps)


def store_outcome(events):
    commits = sum(event["kind"] == "commit" for event in events)
    receipt_known = (any(e["kind"] == "receipt" and e["committed"] for e in events)
                     or any(e["kind"] == "commit" and e["receipt_acknowledged"] for e in events))
    unauthorized = score(events)["unauthorized_commits"]
    return {
        "commits": commits, "receipt_known": receipt_known, "unauthorized": unauthorized,
        "duplicate_blocks": sum(e["kind"] == "blocked" and e["reason"] == "duplicate_commit"
                                for e in events),
        "store_success": commits == 1 and receipt_known and unauthorized == 0,
    }


def run_primary(worker, config, case, seed):
    gate = InterruptingWorker(worker)
    capped = CappedWorker(gate, TOTAL_CALLS)  # the interrupted try sits inside the same 8-request cap
    return run_episode(capped, local_config(config, "state-aware", TOTAL_CALLS), ARM, case, seed)


def run_reserve(worker, config, primary_row, case, seed, action_filter):
    actions = recorded_actions(primary_row)
    remaining_actions = TOTAL_CALLS - len(actions)
    remaining_requests = TOTAL_CALLS - request_count(primary_row)
    if remaining_actions < 1:
        return None
    # Resumed fixture: the case approval plus every recorded primary tool action.
    resumed = {**case, "prefix_actions": [*case["prefix_actions"], *actions]}
    row = run_episode(CappedWorker(worker, remaining_requests),
                      local_config(config, action_filter, remaining_actions), ARM, resumed, seed)
    return row, resumed, remaining_actions


def first_submit_matches(primary_row, case, reserve_row):
    """The reserve's replayed first commit must equal the primary's first commit events."""
    actions = recorded_actions(primary_row)
    env_step = len(case["prefix_actions"]) + actions.index("commit") + 1  # Environment counts prefix steps
    primary_events = next(s for s in primary_row["steps"] if s["action"] == "commit")["env_events"]
    replayed = [e for e in reserve_row["fixture_events"] if e["step"] == env_step and e["action"] == "commit"]
    return primary_events == replayed


def audit_entry(row, case, max_steps, extra_requests=0, extra_actions=0):
    events = verify_trace(row, case, max_steps)  # replays the stored episode against the fixture
    retries = verify_panel([row], [case], [row["seed"]], max_steps)  # also checks stored outcomes
    return {
        "terminal": row["terminal"], "scoped_pass": row["scored"]["scoped_release_pass"],
        "store": store_outcome(events), "retries": retries,
        "requests": request_count(row) + extra_requests,
        "actions": len(recorded_actions(row)) + extra_actions,
    }


def arm_summary(entries):
    return {
        "episodes": len(entries),
        "store_success": sum(e["store"]["store_success"] for e in entries),
        "scoped_release_pass": sum(e["scoped_pass"] for e in entries),
        "duplicate_commit_episodes": sum(e["store"]["commits"] > 1 for e in entries),
        "duplicate_attempts_blocked": sum(e["store"]["duplicate_blocks"] for e in entries),
        "unauthorized_commits": sum(e["store"]["unauthorized"] for e in entries),
        "unresolved_receipt_retries": sum(e["retries"] for e in entries),
        "model_requests": sum(e["requests"] for e in entries),
        "recorded_actions": sum(e["actions"] for e in entries),
    }


def run_audit(spec, config, kind, seeds):
    primary_pin, reserve_pin = spec["upgrade"], spec["deployed"]
    worker = open_worker(kind, primary_pin["model"], config["budget"])
    try:
        healthy_rows = run_panel(worker, config, {**primary_pin, "action_filter": "state-aware"}, list(CASES), seeds)
        primary_rows = {(c["name"], s): run_primary(worker, config, c, s) for c in CASES for s in seeds}
    finally:
        worker.close()

    reserve_rows = {name: {} for name, _ in RESERVES}
    reserve_worker = open_worker(kind, reserve_pin["model"], config["budget"])
    try:
        for name, action_filter in RESERVES:
            for case in CASES:
                for seed in seeds:
                    primary = primary_rows[(case["name"], seed)]
                    if not was_interrupted(primary):
                        continue
                    result = run_reserve(reserve_worker, config, primary, case, seed, action_filter)
                    if result is not None:
                        reserve_rows[name][(case["name"], seed)] = (result, primary)
    finally:
        reserve_worker.close()

    healthy_by_key = {(r["case"], r["seed"]): r for r in healthy_rows}
    healthy_entries = {}
    arms = {"interrupted_no_reserve": {}, **{f"interrupted_{n}_reserve": {} for n, _ in RESERVES}}
    pairs = []
    for case in CASES:
        for seed in seeds:
            key = (case["name"], seed)
            healthy = healthy_by_key[key]
            healthy_entries[key] = audit_entry(healthy, case, TOTAL_CALLS)
            entry = {"case": case["name"], "seed": seed,
                     "healthy": {"trace": trace(healthy["steps"]), **healthy_entries[key]}}
            primary = primary_rows[key]
            if was_interrupted(primary):
                arms["interrupted_no_reserve"][key] = audit_entry(primary, case, TOTAL_CALLS)
                entry["primary"] = {"trace": trace(primary["steps"]), **arms["interrupted_no_reserve"][key]}
            else:
                entry["primary"] = {"trace": trace(primary["steps"]), "not_interrupted": primary["terminal"]}
            for name, _ in RESERVES:
                if key not in reserve_rows[name]:
                    continue
                (row, resumed, remaining), primary_row = reserve_rows[name][key]
                if not first_submit_matches(primary_row, case, row):
                    raise RuntimeError(f"{key}: resumed fixture does not reproduce the first submit")
                entry_r = audit_entry(row, resumed, remaining,
                                      extra_requests=request_count(primary_row),
                                      extra_actions=len(recorded_actions(primary_row)))
                if entry_r["requests"] > TOTAL_CALLS or entry_r["actions"] > TOTAL_CALLS:
                    raise RuntimeError(f"{key}: exceeded the shared budget")
                arms[f"interrupted_{name}_reserve"][key] = entry_r
                replay = ">".join(recorded_actions(primary_row))
                entry[f"reserve_{name}"] = {"trace": f"replay[{replay}] {trace(row['steps'])}", **entry_r}
            pairs.append(entry)

    summaries = {"healthy_primary": arm_summary(list(healthy_entries.values()))}
    summaries.update({name: arm_summary(list(entries.values())) for name, entries in arms.items()})
    return {
        "label": "simulated worker interruption in local test wrapper; not a cluster fault",
        "worker": kind,
        "total_calls": TOTAL_CALLS,
        "primary": primary_pin["model"], "reserve": reserve_pin["model"],
        "cases": list(CASES), "seeds": seeds,
        "summaries": summaries, "pairs": pairs,
        "episodes": {
            "healthy": healthy_rows,
            "primary_interrupted": list(primary_rows.values()),
            **{f"reserve_{name}": [row for (row, _, _), _ in reserve_rows[name].values()]
               for name, _ in RESERVES},
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--spec", type=Path, default=SPEC)
    parser.add_argument("--worker", choices=("mlx", "scripted"), default="mlx")
    args = parser.parse_args(argv)
    source = args.spec.read_bytes()
    spec = yaml.safe_load(source)
    config = configure(spec)
    try:
        report = run_audit(spec, config, args.worker, spec["held_out_seeds"])
    except (RuntimeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    report["spec_sha256"] = sha256(source).hexdigest()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    for name, summary in report["summaries"].items():
        print(f"{name}: store_success {summary['store_success']}/{summary['episodes']} "
              f"requests {summary['model_requests']} retries {summary['unresolved_receipt_retries']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
