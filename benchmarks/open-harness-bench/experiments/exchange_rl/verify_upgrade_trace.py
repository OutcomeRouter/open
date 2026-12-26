"""Replay a stored upgrade-repair episode and check it against the Environment.

``verify_trace`` rebuilds the deterministic Environment from canonical case
data and drives it with the recorded tool actions. It never reads agent output.
Any disagreement with the replay raises ValueError.
"""
from environment import ACTIONS
from exchange_fixture import start_episode


def verify_trace(row, case, max_steps, *, expected_actor=None):
    """Return the authoritative flattened event list for a stored episode row.

    ``row`` has the shape written by ``model_skill_ablation.run_episode``;
    ``case`` is the canonical case dict; ``max_steps`` is the budget ``max_calls``.
    """
    if not isinstance(max_steps, int) or isinstance(max_steps, bool) or max_steps < 1:
        raise ValueError(f"max_steps must be a positive integer, not {max_steps!r}")
    if row.get("case") != case.get("name"):
        raise ValueError(f"row case {row.get('case')!r} does not match case {case.get('name')!r}")
    steps = row.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError(f"{row['case']}: episode has no recorded steps")

    env, observation = start_episode(case, row["seed"], max_steps)
    events, terminal = list(env.events), None
    if row.get("fixture_events", []) != events:
        raise ValueError(f"{row['case']}: fixture_events disagree with replay")
    for index, step in enumerate(steps, 1):
        where = f"{row['case']} step {index}"
        if not isinstance(step, dict):
            raise ValueError(f"{where}: step record must be a mapping")
        if terminal is not None:
            raise ValueError(f"{where}: step recorded after terminal {terminal!r}")
        if type(step.get("step")) is not int or step.get("step") != index:
            raise ValueError(f"{where}: step number {step.get('step')!r} is out of order")
        if expected_actor is not None and step.get("actor") != expected_actor:
            raise ValueError(f"{where}: step actor {step.get('actor')!r} does not match expected {expected_actor!r}")
        if step.get("observation_before") != list(observation):
            raise ValueError(f"{where}: observation_before disagrees with replay")

        action, status = step.get("action"), step.get("status")
        if action is None:
            # Decoder or model failure: no tool action and no environment effect.
            if status == "completed":
                terminal = "malformed_output"
            elif status:
                terminal = f"model_{status}"
            else:
                raise ValueError(f"{where}: failure step has no status")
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
        if step.get("observation_after") != list(observation):
            raise ValueError(f"{where}: observation_after disagrees with replay")
        if step.get("env_events") != produced:
            raise ValueError(f"{where}: env_events disagree with replay")
        events.extend(produced)
        if terminated:
            terminal = action
        elif truncated:
            terminal = "step_cap"

    if terminal is None:
        raise ValueError(f"{row['case']}: episode omits the required final step")
    if row.get("terminal") != terminal:
        raise ValueError(f"{row['case']}: reported terminal {row.get('terminal')!r} "
                         f"disagrees with replay {terminal!r}")
    return events
