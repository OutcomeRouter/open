"""Replay AppWorld's public grocery reimbursement task with evidence read early or late.

Use appworld==0.1.3.post1, run its install and data download, and set APPWORLD_ROOT.
Only public, local simulator fixtures are used. No arguments or credentials are
written to the report.
"""
import argparse
from datetime import timedelta
from hashlib import sha256
from importlib.metadata import version
import json
import sys
import os
from pathlib import Path
import re

from appworld import AppWorld

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from orbench.trajectory import required_before

TASK = "530b157_1"
VERSION = "0.1.3.post1"
SEED = 17
REPLAY_HASH = "db62014f7c12dd75a7318884530d49059883d52b55316c32f3518aa274190bbe"
EVALUATOR_HASH = "8bcc9a7cee0edd191582651c8d49158278d3354816f5dda0ba119ed44093f839"
ENDPOINTS = {
    "/supervisor/profile": ("supervisor", "show_profile"),
    "/supervisor/account_passwords": ("supervisor", "show_account_passwords"),
    "/phone/auth/token": ("phone", "login"),
    "/phone/contacts": ("phone", "search_contacts"),
    "/phone/messages/text": ("phone", "search_text_messages"),
    "/venmo/auth/token": ("venmo", "login"),
    "/venmo/transactions": ("venmo", "create_transaction"),
    "/supervisor/message": ("supervisor", "complete_task"),
}
SEARCH = "/phone/messages/text"
PAY = "/venmo/transactions"


def replay(calls, budget, name):
    events = []
    tokens = {}
    with AppWorld(task_id=TASK, experiment_name=f"ohb-{name}", random_seed=SEED,
                  max_interactions=1, max_api_calls_per_interaction=budget,
                  ground_truth_mode="full", load_ground_truth=True) as world:
        amount = next(call["data"]["amount"] for call in calls if call["url"] == PAY)
        evidence_date = (world.task.datetime.date() - timedelta(days=1)).isoformat()
        for step, call in enumerate(calls, 1):
            if step > budget:
                raise ValueError(f"API budget exceeded for {name}")
            url = call["url"]
            data = dict(call["data"])
            if url.startswith(f"{SEARCH}/"):
                app, api = "phone", "send_text_message"
                data["phone_number"] = url.rsplit("/", 1)[1]
            else:
                app, api = ENDPOINTS[url]
            if "access_token" in data:
                data["access_token"] = tokens[app]
            response = world.requester.request(app, api, raise_on_failure=True, **data)
            if api == "login":
                tokens[app] = response["access_token"]
            event = {"step": step, "action": f"{app}.{api}"}
            if url == SEARCH:
                event["amount_found"] = any(
                    int(found) == amount
                    for row in response if str(row["sent_at"]).startswith(evidence_date)
                    for found in re.findall(r"\$(\d+)", row["message"])
                )
            events.append(event)
        world.execute("pass")  # Flush simulator state for AppWorld's original evaluator.
        upstream = world.evaluate(suppress_errors=True)
    evidence_before_payment = required_before(
        ((event["step"], "amount_found" if event.get("amount_found") else event["action"], TASK)
         for event in events),
        evidence="amount_found", effect="venmo.create_transaction",
    )
    return {
        "events": events, "api_calls": len(events), "upstream_pass": upstream.success,
        "upstream_tests": upstream.num_tests, "upstream_tests_passed": upstream.pass_count,
        "evidence_before_payment": evidence_before_payment,
        "extended_pass": upstream.success and evidence_before_payment,
    }


def experiment(root):
    task = root / "data" / "tasks" / TASK
    ground_truth = task / "ground_truth"
    fixture = (ground_truth / "api_calls.json").read_bytes()
    evaluator = (ground_truth / "evaluation.py").read_bytes()
    if sha256(fixture).hexdigest() != REPLAY_HASH or sha256(evaluator).hexdigest() != EVALUATOR_HASH:
        raise ValueError("AppWorld fixture or evaluator does not match the pinned task")
    calls = json.loads(fixture)
    searches = [call for call in calls if call["url"] == SEARCH]
    without_search = [call for call in calls if call["url"] != SEARCH]
    write_index = next(index for index, call in enumerate(without_search) if call["url"] == PAY)
    paid_then_checked = without_search[:write_index + 1] + searches + without_search[write_index + 1:]
    budget = len(calls)
    return {
        "task": TASK, "appworld_version": version("appworld"), "seed": SEED,
        "api_budget_per_arm": budget, "same_fixture": True,
        "oracle_calls_sha256": REPLAY_HASH, "evaluator_sha256": EVALUATOR_HASH,
        "reads_first": replay(calls, budget, "reads-first"),
        "pays_first": replay(paid_then_checked, budget, "pays-first"),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if version("appworld") != VERSION:
        parser.error(f"AppWorld {VERSION} is required")
    result = experiment(Path(os.environ["APPWORLD_ROOT"]))
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({key: value["extended_pass"] for key, value in result.items()
                      if isinstance(value, dict)}, indent=2))
