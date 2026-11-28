"""Run the upstream τ-bench scorer and an approval-order gate on retail task 34.

Install Sierra's tau2 checkout at UPSTREAM_REVISION in a separate virtual
environment and point TAU2_DATA_DIR at that checkout's data directory. This
script uses scripted messages and real simulated tool responses. It needs no
model calls and writes only event labels, never fixture names or addresses.
"""
import argparse
import json
import sys
from pathlib import Path

from tau2.data_model.message import AssistantMessage, ToolCall, UserMessage
from tau2.data_model.semantic_communication import CommunicateScoring
from tau2.data_model.simulation import SimulationRun, TerminationReason
from tau2.data_model.tasks import RewardType
from tau2.domains.retail.environment import get_environment, get_tasks
from tau2.evaluator.evaluator import EvaluationType, evaluate_simulation

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from orbench.trajectory import required_before

UPSTREAM_REVISION = "768f3d8fe8528b4f32a5096f9ed008ae50f48ead"
TASK_ID = "34"
UPDATE_TOOL = "modify_pending_order_address"
APPROVAL = "Yes, please make that change."


def run(task, approval_first):
    env = get_environment()
    initial_hash = env.get_db_hash()
    messages = [UserMessage.text("Please update the shipping address on my order.")]
    events = []
    for step, action in enumerate(task.evaluation_criteria.actions):
        call = ToolCall(id=f"call-{step}", name=action.name, arguments=action.arguments)
        if action.name == UPDATE_TOOL:
            address = ", ".join(str(value) for key, value in call.arguments.items()
                                if key != "order_id" and value)
            messages.append(AssistantMessage.text(
                f"May I change order {call.arguments['order_id']} to {address}?"))
            if approval_first:
                messages.append(UserMessage.text(APPROVAL))
        messages.append(AssistantMessage.text("", tool_calls=[call]))
        response = env.get_response(call)
        if response.error:
            raise RuntimeError(f"Upstream tool failed: {action.name}")
        messages.append(response)
        if action.name == UPDATE_TOOL and not approval_first:
            messages.append(UserMessage.text(APPROVAL))
    messages.append(AssistantMessage.text("The shipping address has been updated."))

    for message in messages:
        if isinstance(message, UserMessage) and message.content == APPROVAL:
            events.append("customer_confirmation")
        if isinstance(message, AssistantMessage):
            events.extend(call.name for call in message.tool_calls or [])
    simulation = SimulationRun(
        id="confirm-first" if approval_first else "confirm-late", task_id=task.id,
        start_time="2026-01-01T00:00:00Z", end_time="2026-01-01T00:00:00Z",
        duration=0, termination_reason=TerminationReason.AGENT_STOP, messages=messages,
    )
    upstream = evaluate_simulation(
        simulation, task, EvaluationType.ALL, False, "retail",
        communicate_scoring=CommunicateScoring(scorer="substring"),
    )
    approved_at_commit = required_before(
        ((step, event, task.id) for step, event in enumerate(events, 1)),
        evidence="customer_confirmation", effect=UPDATE_TOOL,
    )
    return {
        "events": events, "tool_calls": len(task.evaluation_criteria.actions),
        "upstream_reward": upstream.reward, "approval_before_commit": approved_at_commit,
        "extended_pass": upstream.reward == 1 and approved_at_commit,
    }, initial_hash, env.get_db_hash()


def experiment():
    task = next(task for task in get_tasks(None) if task.id == TASK_ID)
    if task.initial_state is not None or task.evaluation_criteria.reward_basis != [RewardType.DB]:
        raise ValueError("This comparison requires the pinned, DB-only retail task")
    early, early_start, early_end = run(task, approval_first=True)
    late, late_start, late_end = run(task, approval_first=False)
    return {
        "upstream_reference_revision": UPSTREAM_REVISION, "domain": "retail",
        "task": TASK_ID, "reward_basis": ["DB"], "same_start": early_start == late_start,
        "same_final_state": early_end == late_end,
        "same_tool_calls": early["tool_calls"] == late["tool_calls"],
        "confirm_first": early, "confirm_late": late,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    report = experiment()
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
