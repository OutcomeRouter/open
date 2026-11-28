"""GEPA 0.1.4 optimize_anything baseline for skill text.

Only the skill string varies. The caller's ``evaluate`` is the same capped
evaluator the repair arm uses, so it owns the strict decoder, the development
panel, and the budget. GEPA is imported lazily so this module imports without it.
"""

import hashlib
import math
from collections.abc import Callable
from typing import Any

SUMMARY_CHARS = 400


def optimize_skill(
    seed_skill: str,
    evaluate: Callable[[str], tuple[float, dict[str, Any]]],
    reflect: Callable[[str], str],
    max_evaluations: int,
) -> dict[str, Any]:
    """Run GEPA on one skill string, in memory only.

    Returns a dict with:
      best_skill: GEPA's best candidate (its own Pareto/aggregate choice).
      evaluations: one summarized record per evaluate call, in call order.
      reflection_calls: number of reflect calls GEPA actually made.
      gepa_total_metric_calls: GEPA's own metric-call count, for cross-checking.
    """
    if max_evaluations < 2:
        raise ValueError("max_evaluations must be at least 2: the seed evaluation plus one proposal")

    from gepa.optimize_anything import EngineConfig, GEPAConfig, ReflectionConfig, optimize_anything

    records: list[dict[str, Any]] = []
    reflection_calls = 0

    def gepa_evaluator(candidate: str) -> tuple[float, dict[str, Any]]:
        score, side_info = evaluate(candidate)
        score = float(score)
        if not math.isfinite(score):
            raise ValueError(f"evaluate returned a non-finite score: {score!r}")
        side_info = dict(side_info or {})
        records.append(
            {
                "index": len(records) + 1,
                "score": score,
                "skill_sha256": hashlib.sha256(candidate.encode()).hexdigest(),
                "skill_chars": len(candidate),
                "side_info": _summarize(side_info),
            }
        )
        return score, side_info

    def reflection_lm(prompt: str | list[dict[str, Any]]) -> str:
        nonlocal reflection_calls
        reflection_calls += 1
        output = reflect(_serialize_prompt(prompt))
        if not isinstance(output, str):
            raise TypeError(f"reflect must return str, got {type(output).__name__}")
        if not output.strip():
            raise ValueError("reflect returned an empty response; refusing to propose an empty skill")
        return output

    config = GEPAConfig(
        engine=EngineConfig(
            # GEPA separately scores parent, proposal and accepted proposal.
            # The caller caches repeats and caps distinct candidate panels.
            max_metric_calls=1 + 3 * (max_evaluations - 1),
            max_candidate_proposals=max_evaluations - 1,
            parallel=False,
            use_cloudpickle=False,
        ),
        reflection=ReflectionConfig(reflection_lm=reflection_lm),
    )
    result = optimize_anything(seed_candidate=seed_skill, evaluator=gepa_evaluator, config=config)

    best_skill = result.best_candidate
    if not isinstance(best_skill, str):
        raise TypeError(f"expected a str best candidate, got {type(best_skill).__name__}")
    return {
        "best_skill": best_skill,
        "evaluations": records,
        "reflection_calls": reflection_calls,
        "gepa_total_metric_calls": result.total_metric_calls,
    }


def _serialize_prompt(prompt: str | list[dict[str, Any]]) -> str:
    """Flatten GEPA's prompt into the single string reflect() accepts."""
    if isinstance(prompt, str):
        return prompt
    parts = []
    for message in prompt:
        content = message.get("content", "")
        if isinstance(content, list):
            content = "\n".join(
                part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"
            )
        parts.append(f"[{message.get('role', 'user')}]\n{content}")
    return "\n\n".join(parts)


def _summarize(value: Any, limit: int = SUMMARY_CHARS) -> Any:
    """Bound the size of side info kept in each evaluation record."""
    if isinstance(value, dict):
        return {str(key): _summarize(item, limit) for key, item in list(value.items())[:20]}
    if isinstance(value, list | tuple):
        return [_summarize(item, limit) for item in list(value)[:10]]
    if value is None or isinstance(value, bool | int | float):
        return value
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else text[:limit] + "..."
