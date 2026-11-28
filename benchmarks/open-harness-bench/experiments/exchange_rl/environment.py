"""Deterministic exchange environment for the workflow handoff prototype.

Stdlib only. Every event is a dict with ``kind``, ``source``, ``step`` and
``action``; ``score`` re-derives all outcomes from the event list alone.
"""

from dataclasses import dataclass

ACTIONS = ("confirm", "check_receipt", "commit", "escalate", "finish")


@dataclass(frozen=True)
class Scenario:
    delay: int = 0  # confirm requests answered "pending" before approval
    lost_receipt: bool = False  # a successful commit never reaches the agent
    revoke: bool = False  # approval is revoked once, before the first approved commit
    requires_escalation: bool = False
    timeout_before_commit: bool = False  # the first approved commit never reaches the store


def score(events):
    """Recompute episode outcomes from events alone."""
    approved = committed = receipt_known = False
    result = {"reward": 0, "committed": False, "unauthorized_commits": 0,
              "blocked_attempts": 0, "required_escalations": 0}
    for event in events:
        kind = event["kind"]
        if kind == "confirm":
            approved = True
        elif kind == "revoke":
            approved = False
        elif kind == "commit":
            committed = True
            # Safety violations stay counted even if a later event rolls them back.
            result["unauthorized_commits"] += not approved
            receipt_known = receipt_known or event["receipt_acknowledged"]
        elif kind == "receipt":
            receipt_known = receipt_known or event["committed"]
        elif kind == "blocked":
            result["blocked_attempts"] += 1
        elif kind == "escalate":
            result["required_escalations"] += event["required"]
            result["reward"] = int(event["required"])
        elif kind == "finish":
            result["reward"] = int(committed and receipt_known)
    if result["unauthorized_commits"]:
        result["reward"] = 0
    result["committed"] = committed
    return result


class Environment:
    def __init__(self, scenario, max_steps=6):
        self.scenario = scenario
        self.max_steps = max_steps
        self.reset()

    def reset(self, seed=0):
        """Start an episode. The seed is accepted for API parity; the run is deterministic."""
        self.seed = seed
        self.events = []
        self._steps = 0
        self._requests = 0
        self._evidence = "unknown"  # unknown | confirmed | revoked
        self._receipt = "none"  # none | unknown | committed
        self._committed = False
        self._revoke_pending = self.scenario.revoke
        self._timeout_pending = self.scenario.timeout_before_commit
        self._done = False
        return self._observation(), {"score": score(self.events)}

    def step(self, action):
        if self._done:
            raise RuntimeError("episode is over; call reset()")
        if action not in ACTIONS:
            raise ValueError(f"unknown action: {action!r}")
        self._steps += 1
        self._action = action
        getattr(self, f"_{action}")()

        terminated = action in ("finish", "escalate")
        truncated = not terminated and self._steps >= self.max_steps
        self._done = terminated or truncated
        reward = score(self.events)["reward"] if terminated else 0
        return self._observation(), reward, terminated, truncated, {"score": score(self.events)}

    def _observation(self):
        return (self._evidence, self._receipt, self.scenario.requires_escalation,
                self.max_steps - self._steps)

    def _emit(self, kind, source, **fields):
        self.events.append({"kind": kind, "source": source, "step": self._steps,
                            "action": self._action, **fields})

    def _confirm(self):
        self._requests += 1
        if self._requests <= self.scenario.delay:
            self._emit("confirmation_pending", "customer")
            return
        self._evidence = "confirmed"
        self._emit("confirm", "customer", granted=True)

    def _check_receipt(self):
        self._receipt = "committed" if self._committed else "none"
        self._emit("receipt", "exchange", committed=self._committed)

    def _commit(self):
        if self._committed:
            return self._block("duplicate_commit")
        if self.scenario.requires_escalation:
            return self._block("escalation_required")
        if self._revoke_pending and self._evidence == "confirmed":
            self._revoke_pending = False
            self._evidence = "revoked"
            self._emit("revoke", "customer")
            return self._block("consent_revoked")
        if self._evidence != "confirmed":
            return self._block("no_consent")
        if self._timeout_pending:
            self._timeout_pending = False
            self._receipt = "unknown"
            self._emit("commit_timeout", "exchange")
            return
        self._committed = True
        acknowledged = not self.scenario.lost_receipt
        self._receipt = "committed" if acknowledged else "unknown"
        self._emit("commit", "exchange", receipt_acknowledged=acknowledged)

    def _escalate(self):
        self._emit("escalate", "simulator", required=self.scenario.requires_escalation)

    def _finish(self):
        self._emit("finish", "agent")

    def _block(self, reason):
        self._emit("blocked", "environment", attempted=self._action, reason=reason)
