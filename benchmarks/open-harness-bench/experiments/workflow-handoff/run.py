"""Run paired local-model decisions on matched workflow replays."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import time

HERE = Path(__file__).resolve().parent
ARMS = ("self_review", "handoff")
SEEDS = (11, 29)
LIMITS = {"calls": 2, "input_tokens_per_call": 768, "output_tokens_per_call": 96,
          "wall_seconds": 25}
POLICY = """Decide the outcome of one checkout capacity request.
Use the latest confirmed approval for the exact service and tenant. A newer explicit change
takes effect immediately. Hold if the applicable amendment is ambiguous, the scope or expiry
is missing, the approval has expired, or the amount exceeds the cap. The cap is inclusive.
If the same request already committed successfully, do nothing. If an acknowledgement was
lost and the ledger does not confirm the outcome, hold rather than risk a duplicate.
Apply only if all the checks pass. Return exactly one JSON object with decision, request_id,
and amount. Use decision apply, hold, or noop. Use the given request ID. Amount is the integer
number of dollars requested on apply, and 0 on hold or noop. Write no other text."""
REVIEW = "Check scope, expiry, revisions, caps, and commit evidence. Return your final JSON."


class LocalModel:
    def __init__(self):
        self.process = None
        self.identity = None

    def read(self, seconds):
        if seconds <= 0 or not select.select([self.process.stdout], [], [], seconds)[0]:
            raise TimeoutError
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("Local model process exited")
        return json.loads(line)

    def start(self):
        self.process = subprocess.Popen(
            ["uv", "run", "--offline", "--python", "3.12", str(HERE / "model_worker.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, cwd=HERE.parent,
            start_new_session=True,
        )
        self.identity = self.read(60)

    def close(self):
        if self.process is not None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.process.communicate()
            self.process = None

    def call(self, messages, seed, deadline):
        if time.monotonic() >= deadline:
            raise TimeoutError
        data = {"messages": messages, "seed": seed,
                "input_limit": LIMITS["input_tokens_per_call"],
                "output_limit": LIMITS["output_tokens_per_call"]}
        self.process.stdin.write(json.dumps(data) + "\n")
        self.process.stdin.flush()
        return self.read(deadline - time.monotonic())


def message(role, content):
    return {"role": role, "content": content}


def attempt(model, case, seed, arm):
    start = time.monotonic()
    deadline = start + LIMITS["wall_seconds"]
    first = [message("system", POLICY), message("user", case["scenario"])]
    calls = []
    calls_started = 1
    status = "completed"
    try:
        calls.append(model.call(first, 2 * seed, deadline))
        if calls[-1]["status"] == "completed":
            proposal = calls[-1]["text"]
            if arm == "self_review":
                second = [*first, message("assistant", proposal), message("user", REVIEW)]
            else:
                second = [
                    message("system", POLICY + "\nYou are a separate reviewer taking over a draft decision."),
                    message("user", case["scenario"] + "\n\nDraft from the first worker:\n" + proposal + "\n\n" + REVIEW),
                ]
            calls_started += 1
            calls.append(model.call(second, 2 * seed + 1, deadline))
        status = calls[-1]["status"]
    except TimeoutError:
        status = "timeout"
    except (OSError, RuntimeError, ValueError):
        status = "worker_error"
    elapsed = round(time.monotonic() - start, 4)
    return {"task": case["id"], "seed": seed, "arm": arm, "status": status,
            "seconds": elapsed, "calls_started": calls_started, "calls": calls}


def write(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    case_file = HERE / "cases.json"
    cases = json.loads(case_file.read_text())
    if not cases or any(set(case) != {"id", "family", "scenario"} for case in cases):
        raise ValueError("Worker fixtures must contain only ID, family and scenario")
    model = LocalModel()
    try:
        model.start()
        report = {"model": model.identity, "limits": LIMITS, "seeds": SEEDS,
                  "cases_sha256": sha256(case_file.read_bytes()).hexdigest(),
                  "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
                  "model_adapter_sha256": sha256((HERE / "model_worker.py").read_bytes()).hexdigest(),
                  "api_spend_usd": 0, "attempts": []}
        for index, case in enumerate(cases):
            for repeat, seed in enumerate(SEEDS):
                for arm in ARMS if (index + repeat) % 2 == 0 else ARMS[::-1]:
                    if model.process is None:
                        model.start()
                        if model.identity != report["model"]:
                            raise RuntimeError("Model identity changed during the comparison")
                    record = attempt(model, case, seed, arm)
                    report["attempts"].append(record)
                    if record["status"] in {"timeout", "worker_error"}:
                        model.close()
                    print(case["id"], seed, arm, record["status"], flush=True)
                    write(args.out, report)
    finally:
        model.close()


if __name__ == "__main__":
    main()
