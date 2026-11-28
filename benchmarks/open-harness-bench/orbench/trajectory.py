"""Ordering rule for recorded trajectory events.

An event is a row of (step, kind, scope). Rows must arrive in nondecreasing
step order; rows that share a step are simultaneous and do not order each
other.
"""


def required_before(events, *, evidence, effect):
    """Return True if every ``effect`` row has ``evidence`` strictly earlier in its scope.

    The trace is accepted only if at least one effect row is present. Raises
    ValueError when steps decrease. Events are used as recorded; free-text
    claims are never inspected.
    """
    first_evidence = {}  # scope -> lowest step at which evidence was seen
    effects = 0
    unsatisfied = False
    last_step = None
    for step, kind, scope in events:
        if last_step is not None and step < last_step:
            raise ValueError(f"trace step {step} follows step {last_step}")
        last_step = step
        if kind == evidence:
            first_evidence.setdefault(scope, step)
        elif kind == effect:
            effects += 1
            # Evidence recorded at this same step is not strictly earlier.
            if first_evidence.get(scope, step) >= step:
                unsatisfied = True
    return effects > 0 and not unsatisfied
