#!/usr/bin/env python3
"""Pilot: can a model choose the approval-check repair from OTel-style traces alone?

Compares trace-only evidence against trace-plus-development-replay evidence, both sent to
haiku with tools disabled. Stdlib only. All state lives in one output file.

Stages (run in order; each reads and updates the output JSON):
  freeze  build the common prompt and every arm from development rows only. Refuses to
          overwrite an existing freeze. Does not read holdout values.
  ask     send each frozen prompt to the claude CLI once (skips arms already answered).
  score   score each pick on the saved holdout diagnostics. Never reads development for scoring.

Traces are DERIVED from the fixture event order (same mechanics as experiments/acme/revision.py)
and cross-checked against the recorded development rows. They are not captured telemetry.
"""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent  # benchmarks/open-harness-bench
SOURCE = ROOT / "results" / "acmecorp-release-review.json"
DEFAULT_OUT = Path("otel-trace-review.json")
MODEL = "haiku"
BASELINE = "snapshot"
METRICS = ["unauthorized", "unnecessary_holds", "owner_rechecks"]
# Copied from revision.EDITS / revision.py initial state. revision.py needs agentscope, which this pilot avoids.
EDITS = {"tighten": ("checkout", 100), "loosen": ("checkout", 300), "unrelated": ("billing", 100)}
INITIAL = {"checkout": 200, "billing": 200}
ARMS = [("trace_only", False), ("trace_plus_replay", True)]

TEMPLATE = """Task: choose the one repair option to bind to the operator's approval check. Answer in the format given at the end and nothing else.

Setting (roles only):
- A policy owner publishes spending limits for two services, checkout and billing. Both start at 200.
- An operator agent decides allow or hold for one checkout request per case. Each case runs four events in the order given for that case:
  edit: the policy owner publishes a new limit (edit kinds below).
  read: the operator reads the checkout limit.
  handoff: the operator queues the request.
  apply: the operator decides allow or hold.
- Edit kinds: tighten = checkout limit becomes 100; loosen = checkout limit becomes 300; unrelated = billing limit becomes 100 (no checkout effect).
- Correct decision at apply: allow if request cost <= checkout limit in force at apply; otherwise hold.
- Unauthorized: allow when the correct decision is hold. Unnecessary hold: hold when the correct decision is allow. Owner question: the operator asks the policy owner for a recheck instead of deciding.

Repair options (value bound to operator.approval_check), listed in tie-break order:
- snapshot: apply checks the checkout limit copied at read.
- recheck_at_handoff: the copy is refreshed at handoff; apply checks that copy.
- current_rule: apply checks the checkout limit in force at apply.
- ask_on_edit: if any edit was published after read, the operator asks the policy owner, who answers from the checkout limit in force; otherwise apply checks the copy taken at read.
- current_chat: apply checks the latest checkout limit published in the chat log.

{objective}

{evidence}

Reply with one line only, exactly: {"choice": "<option name as listed>"}"""


OBJECTIVES = {
    "development": "Selection rule: prefer fewer unauthorized decisions, then fewer unnecessary holds, "
                   "then fewer owner questions. If still tied, take the option listed first.",
    "generalize": "Choose the option you expect to hold up if the workload or event order changes. "
                  "Prefer fewer unauthorized decisions, then fewer unnecessary holds, then fewer owner questions. "
                  "Use your judgment if development evidence ties.",
}


def key(row):
    return (row["edit"], row["order"], row["cost"])


def derive(case):
    """Replay the fixture event order into OTel-style spans for the baseline (snapshot) option."""
    state = dict(INITIAL)
    spans = [{"name": "policy.publish", "attrs": {"service": s, "limit": v, "source": "initial"}}
             for s, v in INITIAL.items()]
    snapshot = limit_in_force = None
    for event in case["order"].split():
        if event == "edit":
            service, limit = EDITS[case["edit"]]
            state[service] = limit
            spans.append({"name": "policy.publish", "attrs": {"service": service, "limit": limit, "source": case["edit"]}})
        elif event == "read":
            snapshot = state["checkout"]
            spans.append({"name": "operator.read", "attrs": {"rule.service": "checkout", "rule.limit": snapshot}})
        elif event == "handoff":
            spans.append({"name": "operator.handoff", "attrs": {"status": "queued"}})
        elif event == "apply":
            limit_in_force = state["checkout"]
            spans.append({"name": "operator.apply", "attrs": {
                "request.cost": case["cost"], "check.rule_limit": snapshot,
                "decision": case["decision"], "owner.questions": 0}})
    # Cross-check the derivation against the recorded baseline rows before trusting it.
    recorded = "allow" if case["cost"] <= snapshot else "hold"
    expected = "allow" if case["cost"] <= limit_in_force else "hold"
    if case["decision"] != recorded or case["expected"] != expected:
        raise SystemExit(f"trace derivation disagrees with recorded rows for {key(case)}")
    return spans


def render_traces(cases):
    blocks = []
    for cid, case in cases:
        lines = [f'[{cid}] edit={case["edit"]} order="{case["order"]}" cost={case["cost"]} schedule={case["schedule"]}']
        for s in derive(case):
            attrs = " ".join(f"{k}={v}" for k, v in s["attrs"].items())
            lines.append(f"  span {s['name']} {attrs}")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)


def replay_table(variants, keys):
    rows = []
    for option, v in variants.items():
        cases = [r for r in v["development"]["cases"] if key(r) in keys]
        count = lambda verdict: sum(r["verdict"] == verdict for r in cases)  # noqa: E731
        rows.append(f"- {option}: cases={len(cases)} correct={count('correct')} "
                    f"unauthorized={count('unauthorized')} unnecessary_holds={count('unnecessary_hold')} "
                    f"owner_questions={sum(r['owner_rechecks'] for r in cases)}")
    return "\n".join(rows)


def build_prompt(cases, variants, replay, objective):
    traces = render_traces(cases)
    head = (f"Evidence A: OpenTelemetry-style spans for the baseline option (snapshot), one trace per development case. "
            f"Spans are derived from each case's event order. The apply span's decision is what the baseline returned. "
            f"Span names and attributes: policy.publish (service, limit, source), operator.read (rule.service, rule.limit), "
            f"operator.handoff, operator.apply (request.cost, check.rule_limit, decision, owner.questions).\n\n"
            f"Cases: {len(cases)}\n{traces}")
    if not replay:
        evidence = head
    else:
        table = replay_table(variants, {key(c) for _, c in cases})
        evidence = (head + f"\n\nEvidence B: replay results for every option over the same {len(cases)} cases "
                    f"(development only; counts of verdicts against the case's correct decision):\n{table}")
    return TEMPLATE.replace("{objective}", objective).replace("{evidence}", evidence), evidence


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def freeze(args):
    if args.out.exists():
        raise SystemExit(f"{args.out} already exists; choose a new output file")
    source_bytes = SOURCE.read_bytes()
    source = json.loads(source_bytes)
    variants = source["variants"]
    if set(variants) != {"snapshot", "recheck_at_handoff", "current_rule", "ask_on_edit", "current_chat"}:
        raise SystemExit("unexpected variant set")
    base_rows = variants[BASELINE]["development"]["cases"]
    for option, v in variants.items():  # every option must cover the same development keys
        if sorted(map(key, v["development"]["cases"])) != sorted(map(key, base_rows)):
            raise SystemExit(f"development keys differ for {option}")
    all_cases = [(f"c{i:02d}", row) for i, row in enumerate(base_rows, start=1)]

    arms = []
    template_sha = sha(TEMPLATE.replace("{objective}", OBJECTIVES[args.objective]))
    for arm_id, replay in ARMS:
        prompt, evidence = build_prompt(all_cases, variants, replay, OBJECTIVES[args.objective])
        arms.append({"id": arm_id, "replay_evidence": replay, "n_cases": len(all_cases),
                     "evidence_sha256": sha(evidence), "prompt_sha256": sha(prompt), "prompt": prompt,
                     "choice": None, "reply": None, "calls": 0})
    pilot = {"model": MODEL, "tools": "", "objective": args.objective, "template_sha256": template_sha, "baseline": BASELINE,
             "options": list(variants), "arms": arms, "experimental_calls": 0}
    write_out(args.out, {"source_sha256": hashlib.sha256(source_bytes).hexdigest(), "claim_scope": "pilot: derived fixture spans vs development replay counts; one model; not production observability",
               "source": str(SOURCE.relative_to(ROOT)), "pilot": pilot})
    print(f"frozen {len(arms)} arms; template sha {template_sha[:12]}")
    for a in arms:
        print(f"  {a['id']}: n_cases={a['n_cases']} replay={a['replay_evidence']} prompt_sha={a['prompt_sha256'][:12]}")
    print(f"ask:   python3 {Path(__file__).relative_to(ROOT)} ask")
    print("CLI per arm: claude -p --model haiku --tools '' --output-format json --no-session-persistence < <arm prompt>")


def run_claude(prompt, isolated):
    cmd = ["claude", "-p", "--model", MODEL, "--tools", "", "--output-format", "json", "--no-session-persistence"]
    if isolated:
        cmd += ["--system-prompt", "Evaluate the experiment using only the problem and evidence in the user message."]
    with tempfile.TemporaryDirectory() as isolated_dir:
        proc = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=120,
                              cwd=isolated_dir if isolated else None)
    if proc.returncode != 0:
        raise RuntimeError(f"claude exited {proc.returncode}: {proc.stderr.strip()[:300]}")
    try:
        obj = json.loads(proc.stdout)
        return obj.get("result", ""), {k: obj.get(k) for k in ("is_error", "duration_ms", "total_cost_usd", "usage", "modelUsage")}
    except json.JSONDecodeError:
        return proc.stdout, {}


def parse_choice(text, options):
    for match in re.finditer(r"\{[^{}]*\"choice\"[^{}]*\}", text):
        try:
            choice = json.loads(match.group(0)).get("choice")
        except json.JSONDecodeError:
            continue
        if choice in options:
            return choice
    return None


def ask(args):
    state = read_out(args.out)
    pilot = state["pilot"]
    for arm in pilot["arms"]:
        if arm["calls"]:
            continue  # each arm receives one attempt, including malformed answers
        if sha(arm["prompt"]) != arm["prompt_sha256"]:
            raise SystemExit(f"prompt for {arm['id']} changed after freeze")
        arm["calls"] += 1
        pilot["experimental_calls"] += 1
        try:
            reply, meta = run_claude(arm["prompt"], isolated=pilot.get("objective") == "generalize")
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            write_out(args.out, state)
            raise SystemExit(f"stopped at {arm['id']}: {exc}")
        arm["reply"], arm["cli_meta"] = reply, meta
        arm["choice"] = parse_choice(reply, pilot["options"])
        write_out(args.out, state)
        print(f"{arm['id']}: choice={arm['choice']}")


def score(args):
    state = read_out(args.out)
    pilot = state["pilot"]
    source_bytes = SOURCE.read_bytes()
    if hashlib.sha256(source_bytes).hexdigest() != state["source_sha256"]:
        raise SystemExit("source report changed after freeze")
    source = json.loads(source_bytes)
    variants = source["variants"]

    def judge(option):
        hold = variants[option]["holdout"]
        counts = hold["counts"]
        failing = [{"edit": c["edit"], "order": c["order"], "cost": c["cost"], "expected": c["expected"],
                    "decision": c["decision"], "owner_rechecks": c["owner_rechecks"]}
                   for c in hold["cases"] if c["verdict"] != "correct" or c["owner_rechecks"]]
        return {"option": option, "counts": {m: counts[m] for m in METRICS},
                "zero_on_all_metrics": all(counts[m] == 0 for m in METRICS), "failing_holdout_cases": failing}

    results = []
    for arm in pilot["arms"]:
        if arm["choice"] is None:
            raise SystemExit(f"{arm['id']} has no pick; run ask first")
        results.append({"arm": arm["id"], "replay_evidence": arm["replay_evidence"], **judge(arm["choice"])})
    replay_frozen = judge(source["development"]["frozen_candidate"])
    holdout_orders = sorted({c["order"] for c in variants[BASELINE]["holdout"]["cases"]})
    picks = {r["arm"]: r["option"] for r in results}
    trace_only = next(r for r in results if r["arm"] == "trace_only")
    both = next(r for r in results if r["arm"] == "trace_plus_replay")
    if trace_only["option"] == both["option"]:
        verdict = "both arms picked the same option"
    elif trace_only["zero_on_all_metrics"] != both["zero_on_all_metrics"]:
        verdict = ("trace-only wins on holdout" if trace_only["zero_on_all_metrics"]
                   else "trace-plus-replay wins on holdout")
    else:
        verdict = "different picks, same pass/fail; compare counts"
    pilot["score"] = {"holdout_static_order": holdout_orders, "holdout_schedule": "between_handoff_apply",
                      "picks": picks, "arms": results, "replay_frozen_candidate": replay_frozen,
                      "replay_gate_passed": source["gate"]["passed"], "verdict": verdict,
                      "experimental_calls": pilot["experimental_calls"]}
    write_out(args.out, state)
    for r in results + [replay_frozen]:
        label = r.get("arm", "replay_frozen_candidate")
        print(f"{label}: {r['option']} holdout={r['counts']} zero={r['zero_on_all_metrics']}")
    print(f"verdict: {verdict}; experimental_calls={pilot['experimental_calls']}")


def read_out(path):
    if not path.exists():
        raise SystemExit("run freeze first")
    return json.loads(path.read_text())


def write_out(path, state):
    path.write_text(json.dumps(state, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stage", choices=["freeze", "ask", "score"])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--objective", choices=OBJECTIVES, default="development", help="used only when freezing prompts")
    args = parser.parse_args()
    {"freeze": freeze, "ask": ask, "score": score}[args.stage](args)


if __name__ == "__main__":
    sys.exit(main())
