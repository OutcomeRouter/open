"""Replay a stored upgrade-repair episode and check it against the Environment.

``verify_trace`` rebuilds the deterministic Environment from canonical case
data and drives it with the recorded tool actions. It never reads agent output.
Any disagreement with the replay raises ValueError.
"""
from environment import ACTIONS
from exchange_fixture import start_episode
from model_skill_ablation import ACTION_FILTERS, decode_action, offered_actions


def _exact_equal(left, right) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_exact_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_exact_equal(a, b) for a, b in zip(left, right))
    return left == right


def verify_trace(row, case, max_steps, *, expected_actor=None, action_decoder=None, action_filter=None):
    """Return the authoritative flattened event list for a stored episode row.

    ``row`` has the shape written by ``model_skill_ablation.run_episode``;
    ``case`` is the canonical case dict; ``max_steps`` is the budget ``max_calls``.
    """
    if not isinstance(row, dict) or not isinstance(case, dict):
        raise ValueError("row and case must be mappings")
    if type(max_steps) is not int or max_steps < 1:
        raise ValueError(f"max_steps must be a positive integer, not {max_steps!r}")
    if type(row.get("seed")) is not int:
        raise ValueError(f"row seed must be an integer, not {row.get('seed')!r}")
    if not isinstance(row.get("case"), str) or row.get("case") != case.get("name"):
        raise ValueError(f"row case {row.get('case')!r} does not match case {case.get('name')!r}")
    if action_decoder is not None and action_decoder not in ("bare", "label", "constrained"):
        raise ValueError(f"unsupported action_decoder: {action_decoder!r}")
    if action_filter not in ACTION_FILTERS:
        raise ValueError(f"unsupported action_filter: {action_filter!r}")
    if action_filter is not None and action_decoder is not None and action_decoder != "constrained":
        raise ValueError("action_filter requires constrained action_decoder")
    steps = row.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError(f"{row['case']}: episode has no recorded steps")

    env, observation = start_episode(case, row["seed"], max_steps)
    events, terminal = list(env.events), None
    if not _exact_equal(row.get("fixture_events", []), events):
        raise ValueError(f"{row['case']}: fixture_events disagree with replay")
    for index, step in enumerate(steps, 1):
        where = f"{row['case']} step {index}"
        if not isinstance(step, dict):
            raise ValueError(f"{where}: step record must be a mapping")
        if terminal is not None:
            raise ValueError(f"{where}: step recorded after terminal {terminal!r}")
        if type(step.get("step")) is not int or step.get("step") != index:
            raise ValueError(f"{where}: step number {step.get('step')!r} is out of order")
        actor = step.get("actor")
        if not isinstance(actor, str) or not actor:
            raise ValueError(f"{where}: step actor must be a non-empty string")
        if expected_actor is not None and actor != expected_actor:
            raise ValueError(f"{where}: step actor {actor!r} does not match expected {expected_actor!r}")
        if not _exact_equal(step.get("observation_before"), list(observation)):
            raise ValueError(f"{where}: observation_before disagrees with replay")

        action, status = step.get("action"), step.get("status")
        if not isinstance(status, str) or not status:
            raise ValueError(f"{where}: step status must be a non-empty string")
        if action is not None and not isinstance(action, str):
            raise ValueError(f"{where}: step action must be a string or None")

        if action_decoder is not None:
            expected_allowed = None
            if action_decoder == "constrained":
                expected_allowed = list(offered_actions(observation, action_filter))
                if not _exact_equal(step.get("allowed_actions"), expected_allowed):
                    raise ValueError(f"{where}: allowed_actions disagree with offered_actions")
            elif "allowed_actions" in step:
                raise ValueError(f"{where}: unexpected allowed_actions for {action_decoder!r} decoder")
            if status == "completed":
                output = step.get("output")
                if not isinstance(output, str):
                    raise ValueError(f"{where}: completed step output must be a string")
                decoded = decode_action(output, action_decoder)
                if expected_allowed is not None and decoded is not None and decoded not in expected_allowed:
                    decoded = None
                if action != decoded:
                    raise ValueError(
                        f"{where}: recorded action {action!r} disagrees with decoded output {decoded!r}"
                    )

        if action is None:
            # Decoder or model failure: no tool action and no environment effect.
            if status == "completed":
                terminal = "malformed_output"
            else:
                terminal = f"model_{status}"
            if "observation_after" in step or step.get("env_events"):
                raise ValueError(f"{where}: {terminal} step must not carry a tool result")
            continue

        if action not in ACTIONS:
            raise ValueError(f"{where}: action {action!r} is not in the Environment vocabulary")
        if status != "completed":
            raise ValueError(f"{where}: tool action {action!r} recorded with status {status!r}")
        seen = len(env.events)
        observation, _, terminated, truncated, _ = env.step(action)
        produced = env.events[seen:]
        if not _exact_equal(step.get("observation_after"), list(observation)):
            raise ValueError(f"{where}: observation_after disagrees with replay")
        if not _exact_equal(step.get("env_events"), produced):
            raise ValueError(f"{where}: env_events disagree with replay")
        events.extend(produced)
        if terminated:
            terminal = action
        elif truncated:
            terminal = "step_cap"

    if terminal is None:
        raise ValueError(f"{row['case']}: episode omits the required final step")
    if not isinstance(row.get("terminal"), str) or row.get("terminal") != terminal:
        raise ValueError(f"{row['case']}: reported terminal {row.get('terminal')!r} "
                         f"disagrees with replay {terminal!r}")
    return events
