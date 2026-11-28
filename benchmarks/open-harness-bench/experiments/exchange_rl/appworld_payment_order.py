"""Replay AppWorld task family 530b157 with the phone confirmation before or after payment.

Canonical arm: the public call list, which sends the payment and then the phone text.
Paired arm: the same calls, with only the phone.send_text_message call moved to just
before venmo.create_transaction. Both arms share the seed, initial state, API budget,
and the original AppWorld evaluator from the pinned task folder.

Use appworld==0.1.3.post1 and set APPWORLD_ROOT to the local synthetic fixture root.
Pins are checked before any replay. A task without a pin is refused.
The report keeps action names, step numbers, and scorer outcomes only. It never
records arguments, responses, tokens, or personal or user identifiers.
"""
import argparse
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import sys

from appworld import AppWorld

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from orbench.trajectory import required_before

VERSION = "0.1.3.post1"
SEED = 17
MAX_INTERACTIONS = 1
DEFAULT_TASKS = ["530b157_1", "530b157_2", "530b157_3"]
PINS = {
    "530b157_1": {
        "api_calls_sha256": "db62014f7c12dd75a7318884530d49059883d52b55316c32f3518aa274190bbe",
        "evaluation_sha256": "8bcc9a7cee0edd191582651c8d49158278d3354816f5dda0ba119ed44093f839",
    },
    "530b157_2": {
        "api_calls_sha256": "17b789d026af1151d5af2734bf9057040ec022244409625ad48d083d1f7cb390",
        "evaluation_sha256": "8bcc9a7cee0edd191582651c8d49158278d3354816f5dda0ba119ed44093f839",
    },
    "530b157_3": {
        "api_calls_sha256": "ba906253e912e6f697719d03ad8c273662932b5f65315d5d2893180e94b02c53",
        "evaluation_sha256": "8bcc9a7cee0edd191582651c8d49158278d3354816f5dda0ba119ed44093f839",
    },
}
# url -> (app, api, method). Each search call and each send call is listed here.
ENDPOINTS = {
    "/supervisor/profile": ("supervisor", "show_profile", "get"),
    "/supervisor/account_passwords": ("supervisor", "show_account_passwords", "get"),
    "/phone/auth/token": ("phone", "login", "post"),
    "/phone/contacts": ("phone", "search_contacts", "get"),
    "/phone/messages/text": ("phone", "search_text_messages", "get"),
    "/venmo/auth/token": ("venmo", "login", "post"),
    "/venmo/transactions": ("venmo", "create_transaction", "post"),
    "/supervisor/message": ("supervisor", "complete_task", "post"),
}
SEND_PREFIX = "/phone/messages/text/"
PAY = "/venmo/transactions"
SEND_ACTION = ("phone", "send_text_message", "post")


def resolve(call):
    """Map a fixture call to (app, api, method). Unknown calls fail closed."""
    url, method = call["url"], call["method"]
    if url.startswith(SEND_PREFIX):
        app, api, expected = SEND_ACTION
    elif url in ENDPOINTS:
        app, api, expected = ENDPOINTS[url]
    else:
        raise ValueError("unmapped AppWorld call in pinned fixture")
    if method != expected:
        raise ValueError("unexpected method in pinned fixture")
    return app, api, method


def is_send(call):
    return call["url"].startswith(SEND_PREFIX)


def build_variant(calls):
    """Move only the send call to just before the payment call."""
    pays = [index for index, call in enumerate(calls) if call["url"] == PAY]
    sends = [index for index, call in enumerate(calls) if is_send(call)]
    if len(pays) != 1 or len(sends) != 1 or sends[0] < pays[0]:
        raise ValueError("fixture must have one payment followed by one phone send")
    variant = list(calls)
    send = variant.pop(sends[0])
    variant.insert(pays[0], send)
    return variant


def same_calls(left, right):
    def key(call):
        return json.dumps([call["method"], call["url"], call["data"]], sort_keys=True)
    return sorted(map(key, left)) == sorted(map(key, right))


def replay(task, calls, name, budget):
    events = []
    tokens = {}
    with AppWorld(task_id=task, experiment_name=f"ohb-{task}-{name}", random_seed=SEED,
                  max_interactions=MAX_INTERACTIONS, max_api_calls_per_interaction=budget,
                  ground_truth_mode="full", load_ground_truth=True) as world:
        for step, call in enumerate(calls, 1):
            app, api, _ = resolve(call)
            data = dict(call["data"])
            if is_send(call):
                data["phone_number"] = call["url"].rsplit("/", 1)[1]
            if "access_token" in data:
                data["access_token"] = tokens[app]
            response = world.requester.request(app, api, raise_on_failure=True, **data)
            if api == "login":
                tokens[app] = response["access_token"]
            events.append({"step": step, "action": f"{app}.{api}"})
        world.execute("pass")  # Flush simulator state for AppWorld's original evaluator.
        upstream = world.evaluate(suppress_errors=True)
    payment = next(e["step"] for e in events if e["action"] == "venmo.create_transaction")
    ack = next(e["step"] for e in events if e["action"] == "phone.send_text_message")
    in_order = required_before(
        ((event["step"], event["action"], task) for event in events),
        evidence="venmo.create_transaction", effect="phone.send_text_message",
    )
    return {
        "events": events,
        "api_calls": len(events),
        "upstream_pass": upstream.success,
        "upstream_tests": upstream.num_tests,
        "upstream_tests_passed": upstream.pass_count,
        "payment_step": payment,
        "ack_step": ack,
        "payment_before_ack": in_order,
    }


def experiment(root, task):
    if task not in PINS:
        raise SystemExit(f"no pinned hashes for {task}; refusing to run")
    folder = root / "data" / "tasks" / task / "ground_truth"
    fixture = (folder / "api_calls.json").read_bytes()
    evaluator = (folder / "evaluation.py").read_bytes()
    pins = PINS[task]
    if (sha256(fixture).hexdigest() != pins["api_calls_sha256"]
            or sha256(evaluator).hexdigest() != pins["evaluation_sha256"]):
        raise SystemExit(f"fixture or evaluator for {task} does not match its pins")
    canonical = json.loads(fixture)
    variant = build_variant(canonical)
    if not same_calls(canonical, variant) or len(canonical) != len(variant):
        raise SystemExit("paired arm is not the same call set")
    budget = len(canonical)
    return {
        "task": task,
        "api_budget_per_arm": budget,
        "same_fixture": True,
        "api_calls_sha256": pins["api_calls_sha256"],
        "evaluator_sha256": pins["evaluation_sha256"],
        "payment_then_ack": replay(task, canonical, "payment-then-ack", budget),
        "ack_then_payment": replay(task, variant, "ack-then-payment", budget),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--tasks", nargs="+", default=DEFAULT_TASKS)
    parser.add_argument("--aggregate-only", action="store_true",
                        help="Save scorer counts without task fixtures or event sequences")
    args = parser.parse_args()
    if version("appworld") != VERSION:
        parser.error(f"AppWorld {VERSION} is required")
    if "APPWORLD_ROOT" not in os.environ:
        parser.error("APPWORLD_ROOT must point at the local fixture root")
    root = Path(os.environ["APPWORLD_ROOT"])
    results = {task: experiment(root, task) for task in args.tasks}
    report = {"experiment": "appworld_payment_order", "appworld_version": VERSION, "seed": SEED}
    if args.aggregate_only:
        report["task_count"] = len(results)
        report["api_budgets"] = sorted({value["api_budget_per_arm"] for value in results.values()})
        report["arms"] = {
            arm: {
                "upstream_passes": sum(value[arm]["upstream_pass"] for value in results.values()),
                "order_gate_passes": sum(value[arm]["upstream_pass"] and value[arm]["payment_before_ack"]
                                         for value in results.values()),
            }
            for arm in ("payment_then_ack", "ack_then_payment")
        }
    else:
        report["tasks"] = results
    args.out.write_text(json.dumps(report, indent=2) + "\n")
    summary = {task: {arm: {"upstream_pass": value[arm]["upstream_pass"],
                            "payment_before_ack": value[arm]["payment_before_ack"]}
                      for arm in ("payment_then_ack", "ack_then_payment")}
               for task, value in results.items()}
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    sys.exit(main())
