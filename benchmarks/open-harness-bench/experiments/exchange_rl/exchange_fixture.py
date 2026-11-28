"""Start exchange episodes with an optional fixed, external prefix.

``prefix_actions`` are nonterminal external actions (confirm, check_receipt,
commit) replayed in the Environment before any candidate acts. They do not
count against the candidate's ``max_actions`` budget: the Environment is built
with ``max_steps = max_actions + len(prefix)``, so the first observation shows
``max_actions`` remaining steps. Prefix events stay in ``env.events``; the
caller records the authoritative prefix and scoring includes it.

Stdlib only.
"""

from collections.abc import Mapping

from environment import ACTIONS, Environment, Scenario

SCENARIO_FIELDS = ("delay", "lost_receipt", "timeout_before_commit", "revoke")
PREFIX_ACTIONS = ("confirm", "check_receipt", "commit")
TERMINAL_ACTIONS = tuple(action for action in ACTIONS if action not in PREFIX_ACTIONS)


def _validate_prefix(prefix):
    if not isinstance(prefix, (list, tuple)):
        raise ValueError(f"prefix_actions must be a list, got {type(prefix).__name__}")
    for action in prefix:
        if not isinstance(action, str):
            raise ValueError(f"prefix action must be a string, got {action!r}")
        if action in TERMINAL_ACTIONS:
            raise ValueError(f"prefix action {action!r} is terminal; prefix must be nonterminal")
        if action not in PREFIX_ACTIONS:
            raise ValueError(f"unknown prefix action: {action!r}")
    return tuple(prefix)


def _validate_max_actions(max_actions):
    if isinstance(max_actions, bool) or not isinstance(max_actions, int) or max_actions < 1:
        raise ValueError(f"max_actions must be an int >= 1, got {max_actions!r}")


def build_scenario(case):
    return Scenario(**{field: case.get(field, 0 if field == "delay" else False)
                       for field in SCENARIO_FIELDS})


def start_episode(case, seed, max_actions, *, prefix_history=None):
    """Return ``(env, observation)`` for ``case`` after replaying its prefix.

    ``case`` is a mapping with optional ``delay``, ``lost_receipt``,
    ``timeout_before_commit``, ``revoke`` and ``prefix_actions`` keys.

    If ``prefix_history`` is a list, each replayed prefix action appends
    ``{'action': action, 'observation': list(observation)}`` after its step.
    """
    if not isinstance(case, Mapping):
        raise ValueError(f"case must be a mapping, got {type(case).__name__}")
    if prefix_history is not None and not isinstance(prefix_history, list):
        raise ValueError(f"prefix_history must be a list or None, got {type(prefix_history).__name__}")
    _validate_max_actions(max_actions)
    prefix = _validate_prefix(case.get("prefix_actions", ()))

    env = Environment(build_scenario(case), max_steps=max_actions + len(prefix))
    observation, _ = env.reset(seed=seed)
    for action in prefix:
        observation, _, terminated, truncated, _ = env.step(action)
        if terminated or truncated:
            raise RuntimeError(f"prefix action {action!r} ended the episode")
        if prefix_history is not None:
            prefix_history.append({"action": action, "observation": list(observation)})
    return env, observation
