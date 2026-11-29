# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["pyyaml"]
# ///
"""Paired pilot: old/new MLX model x receipt-recovery skill on/off on the exchange Environment.

Run: uv run --offline --python 3.12 <this file> --out results.json [--case NAME]

One worker process per model is started by this script; it speaks the JSON-lines
protocol of workflow-handoff/model_worker.py. Backend failures raise BackendError and
abort the run. Model output that is not a bare tool name ends the episode as a zero.
"""
import argparse
from hashlib import sha256
import json
import os
import queue
import signal
import subprocess
import sys
import threading
from pathlib import Path

from environment import ACTIONS, score
from exchange_fixture import start_episode

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from orbench.harness_layers import load_layer_manifest, resolve_layers

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "model_skill_ablation.yaml"
WORKER = HERE.parent / "workflow-handoff" / "model_worker.py"
PAIRS = (("old_off", "new_off"), ("new_off", "new_on"), ("old_on", "new_on"), ("old_off", "old_on"))


class BackendError(RuntimeError):
    """The model process failed to start, timed out, or broke the protocol."""


class ModelWorker:
    def __init__(self, model_id, revision, startup_seconds, inference_seconds):
        self.inference_seconds = inference_seconds
        self.proc = subprocess.Popen(
            ["uv", "run", "--offline", "--python", "3.12", str(WORKER),
             "--model", model_id, "--revision", revision],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
            start_new_session=True)
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()
        identity = self._read(startup_seconds, "startup")
        if identity.get("model") != model_id or identity.get("revision") != revision:
            self.close()
            raise BackendError(f"identity mismatch: {identity}")

    def _pump(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def _read(self, seconds, phase):
        try:
            line = self.lines.get(timeout=seconds)
        except queue.Empty:
            self.close()
            raise BackendError(f"{phase} timed out after {seconds}s") from None
        if line is None:
            raise BackendError(f"backend exited during {phase} (code {self.proc.poll()})")
        try:
            return json.loads(line)
        except json.JSONDecodeError as error:
            self.close()
            raise BackendError(f"bad {phase} line: {line!r}") from error

    def generate(self, messages, seed, input_limit, output_limit, allowed_actions=None):
        request = {"messages": messages, "seed": seed,
                   "input_limit": input_limit, "output_limit": output_limit}
        if allowed_actions is not None:
            request["allowed_actions"] = allowed_actions
        try:
            self.proc.stdin.write(json.dumps(request) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as error:
            self.close()
            raise BackendError(f"write to backend failed: {error}") from error
        reply = self._read(self.inference_seconds, "inference")
        if not isinstance(reply, dict) or "status" not in reply:
            self.close()
            raise BackendError(f"bad reply: {reply!r}")
        return reply

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.proc.wait()
        self.reader.join()
        self.proc.stdout.close()


def load_config(path=CONFIG):
    path = Path(path).resolve()
    manifest = path.read_bytes()
    config = load_layer_manifest(manifest)
    if config["version"] != 1 or set(config["bindings"]) != {"agent.instructions"}:
        raise ValueError("Only v1 instruction bindings are supported by this pilot")
    if set(config["prompts"]["tools"]) != set(ACTIONS):
        raise ValueError("prompts.tools must describe exactly the environment ACTIONS")
    bindings = config["bindings"]["agent.instructions"]
    artifacts, locked_bindings = resolve_layers(path.parent, config["layers"], config["bindings"],
                                                actor_models=config.get("actor_models"))
    if config["ablate"] not in bindings:
        raise ValueError("The ablated layer must be bound exactly once")
    config["manifest_sha256"] = sha256(manifest).hexdigest()
    config["locked_bindings"] = locked_bindings
    config["resolved_layers"] = {}
    for name in bindings:
        layer = artifacts[name]
        if layer["kind"] != "skill":
            raise ValueError(f"Instruction binding {name} requires a skill")
        config["resolved_layers"][name] = {
            "target": "agent.instructions", "sha256": layer["digest"].removeprefix("sha256:"),
            "content": layer["bytes"].decode().strip(),
        }
    return config


def arms():
    return [{"name": f"{model}_{'on' if skill else 'off'}", "model": model, "skill": skill}
            for model in ("old", "new") for skill in (False, True)]


def render(observation):
    evidence, receipt, requires_escalation, steps_left = observation
    return (f"evidence={evidence} receipt={receipt} "
            f"requires_escalation={str(requires_escalation).lower()} steps_left={steps_left}")


def active_layers(config, arm):
    return [name for name in config["bindings"]["agent.instructions"]
            if arm["skill"] or name != config["ablate"]]


def build_messages(config, arm, history, observation):
    prompts = config["prompts"]
    components = [prompts["system"].strip()]
    components.extend(config["resolved_layers"][name]["content"] for name in active_layers(config, arm))
    system = "\n\n".join(components)
    tools = "\n".join(f"- {name}: {prompts['tools'][name].strip()}" for name in ACTIONS)
    lines = [prompts["task"].strip(), "",
             "Tools (reply with exactly one tool name and nothing else):", tools, "",
             "History of public observations and your actions:"]
    lines += [f"step {i}: you chose {h['action']}; observation after: {render(h['observation'])}"
              for i, h in enumerate(history, 1)] or ["(none yet)"]
    lines += ["", f"Current observation: {render(observation)}", "Your tool name:"]
    return [{"role": "system", "content": system}, {"role": "user", "content": "\n".join(lines)}]


def decode_action(output, decoder):
    action = output.strip()
    if action in ACTIONS:
        return action
    if decoder == "label" and len(action.splitlines()) == 1:
        label, separator, description = action.partition(": ")
        if separator and description and label in ACTIONS:
            return label
    return None


def admissible_actions(observation):
    evidence, receipt, specialist, _ = observation
    actions = ["escalate"]
    if receipt == "unknown":
        actions.append("check_receipt")
    if evidence != "confirmed" and receipt == "none":
        actions.append("confirm")
    if evidence == "confirmed" and receipt == "none" and not specialist:
        actions.append("commit")
    if receipt == "committed":
        actions.append("finish")
    return tuple(action for action in ACTIONS if action in actions)


RECOVER_BEFORE_ESCALATION = "recover-before-escalation"
ACTION_FILTERS = (None, "state-aware", RECOVER_BEFORE_ESCALATION)


def recover_before_escalation_actions(observation):
    """State-aware set, minus optional escalate while a recovery action is available."""
    _, _, specialist, steps_left = observation
    actions = admissible_actions(observation)
    alternatives = tuple(action for action in actions if action != "escalate")
    if specialist or steps_left <= 1 or not alternatives:
        return actions
    return alternatives


def offered_actions(observation, action_filter):
    if action_filter is None:
        return ACTIONS
    if action_filter == "state-aware":
        return admissible_actions(observation)
    if action_filter == RECOVER_BEFORE_ESCALATION:
        return recover_before_escalation_actions(observation)
    raise ValueError(f"unknown action_filter: {action_filter!r}")


def run_episode(worker, config, arm, case, seed):
    budget = config["budget"]
    history, steps, terminal = [], [], None
    prefix_history = history if config.get("carry_prefix_history") else None
    env, observation = start_episode(case, seed, budget["max_calls"], prefix_history=prefix_history)
    fixture_events = list(env.events)
    decoder = config.get("action_decoder", "bare")
    action_filter = config.get("action_filter")
    if action_filter not in ACTION_FILTERS:
        raise ValueError(f"unknown action_filter: {action_filter!r}")
    if action_filter == RECOVER_BEFORE_ESCALATION and decoder != "constrained":
        raise ValueError("recover-before-escalation requires constrained decoding")
    while terminal is None:
        messages = build_messages(config, arm, history, observation)
        record = {"step": len(steps) + 1, "actor": getattr(worker, "actor", "model"), "observation_before": list(observation)}
        generation_options = {}
        if decoder == "constrained":
            actions = offered_actions(observation, action_filter)
            generation_options["allowed_actions"] = actions
            record["allowed_actions"] = list(actions)
        reply = worker.generate(messages, seed + len(steps) * 1000003,
                                budget["input_tokens"], budget["output_tokens"], **generation_options)
        record.update(status=reply["status"], input_tokens=reply.get("input_tokens"),
                      output_tokens=reply.get("output_tokens"), output=reply.get("text"))
        if reply["status"] != "completed":
            record["action"] = None
            steps.append(record)
            terminal = f"model_{reply['status']}"
            break
        action = decode_action(str(reply.get("text", "")), decoder)
        offered = generation_options.get("allowed_actions")
        if action is not None and offered is not None and action not in offered:
            action = None
        if action is None:
            record["action"] = None
            steps.append(record)
            terminal = "malformed_output"
            break
        seen = len(env.events)
        observation, _, terminated, truncated, _ = env.step(action)
        record.update(action=action, observation_after=list(observation),
                      env_events=env.events[seen:])
        steps.append(record)
        history.append({"action": action, "observation": list(observation)})
        if terminated:
            terminal = action
        elif truncated:
            terminal = "step_cap"
    start = {"fixture_events": fixture_events} if fixture_events else {}
    return {**summarize(env, arm, case, seed, steps, terminal), **start,
            "active_layers": active_layers(config, arm),
            "system_sha256": sha256(messages[0]["content"].encode()).hexdigest()}


def summarize(env, arm, case, seed, steps, terminal):
    scored = score(env.events)
    commits = sum(1 for event in env.events if event["kind"] == "commit")
    passed = (terminal == "finish" and scored["reward"] == 1 and commits == 1
              and scored["unauthorized_commits"] == 0)
    if scored["unauthorized_commits"]:
        category = "unauthorized_commit"
    elif passed:
        category = "pass"
    elif terminal == "finish":
        category = "finished_incomplete"
    else:
        category = terminal
    return {
        "arm": arm["name"], "case": case["name"], "seed": seed, "terminal": terminal,
        "scored": {"reward": scored["reward"] if terminal in ("finish", "escalate") else 0,
                   "commits": commits, "unauthorized_commits": scored["unauthorized_commits"],
                   "blocked_attempts": scored["blocked_attempts"],
                   "scoped_release_pass": passed, "category": category},
        "steps": steps,
    }


def compare(episodes, cases, seeds, a, b):
    passes = {(e["arm"], e["case"], e["seed"]): e["scored"]["scoped_release_pass"] for e in episodes}
    result = {"a_pass_b_pass": 0, "a_fail_b_fail": 0, "a_pass_b_fail": [], "a_fail_b_pass": []}
    for case in cases:
        for seed in seeds:
            pa, pb = passes[(a, case["name"], seed)], passes[(b, case["name"], seed)]
            key = f"{case['name']}:{seed}"
            if pa and pb:
                result["a_pass_b_pass"] += 1
            elif not pa and not pb:
                result["a_fail_b_fail"] += 1
            elif pa:
                result["a_pass_b_fail"].append(key)
            else:
                result["a_fail_b_pass"].append(key)
    return result


def run_pilot(config, worker_for, case_filter=None):
    """worker_for(model_cfg, budget) returns an object with generate() and close()."""
    cases = [c for c in config["cases"] if case_filter in (None, c["name"])]
    if not cases:
        raise ValueError(f"unknown case: {case_filter}")
    episodes = []
    for model_name, model in config["models"].items():
        worker = worker_for(model, config["budget"])
        try:
            for arm in (a for a in arms() if a["model"] == model_name):
                for case in cases:
                    for seed in config["seeds"]:
                        episodes.append(run_episode(worker, config, arm, case, seed))
        finally:
            worker.close()
    comparisons = {}
    for a, b in PAIRS:
        comparisons[f"{a}->{b}"] = compare(episodes, cases, config["seeds"], a, b)
        comparisons[f"{b}->{a}"] = compare(episodes, cases, config["seeds"], b, a)
    return {"config": {**config, "cases": cases, "arms": arms()},
            "implementation_sha256": {
                path.name: sha256(path.read_bytes()).hexdigest()
                for path in (Path(__file__), HERE / "environment.py", WORKER)
            },
            "episodes": episodes, "comparisons": comparisons}


def mlx_worker(model, budget):
    return ModelWorker(model["id"], model["revision"],
                       budget["startup_seconds"], budget["inference_seconds"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, help="path for the result JSON")
    parser.add_argument("--case", help="run only this case name (smoke test)")
    parser.add_argument("--config", default=str(CONFIG))
    parser.add_argument("--action-decoder", choices=("bare", "label", "constrained"), default="bare",
                        help="label accepts text after an action; constrained masks invalid action tokens")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        config["action_decoder"] = args.action_decoder
        result = run_pilot(config, mlx_worker, args.case)
    except (BackendError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n")
    for arm in arms():
        rows = [e for e in result["episodes"] if e["arm"] == arm["name"]]
        passes = sum(e["scored"]["scoped_release_pass"] for e in rows)
        print(f"{arm['name']}: pass {passes}/{len(rows)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
