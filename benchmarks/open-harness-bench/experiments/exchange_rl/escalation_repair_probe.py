"""Cross a recovery instruction and action filter on Qwen2.5 exchange cases."""

import argparse
from copy import deepcopy
from hashlib import sha256
from itertools import product
import json
from pathlib import Path

import yaml

from model_skill_ablation import mlx_worker
from prefix_interaction_probe import (MAX_CALLS, SEEDS, prefix_cases, reject_duplicate_keys,
                                      replay_episode, starts)
from upgrade_repair import ScriptedPolicy, run_panel, runtime_config, summarize, verify_panel

SPEC = Path(__file__).with_name("prefix_interaction_qwen25.yaml")
INSTRUCTION = (
    " When requires_escalation=false, continue through the valid recovery steps. "
    "Request confirmation again if approval was revoked. If an approved submission timed out, "
    "check the receipt. If the receipt check says none and approval still holds, submit again. "
    "Escalate if specialist handling is required or the workflow cannot progress."
)
PANELS = {
    "original": (list(prefix_cases()), SEEDS),
    "new_prefixes": (list(prefix_cases((0, 2))), [713, 887]),
}


def describe(row):
    steps = row["steps"]
    return {
        "case": row["case"], "seed": row["seed"], "start": steps[0]["observation_before"],
        "verdict": row["scored"]["scoped_release_pass"], "terminal": row["terminal"],
        "actions": [step["action"] for step in steps],
        "offered_action_counts": [len(step["allowed_actions"]) for step in steps],
        "observed_timeout": any(event["kind"] == "commit_timeout" for step in steps
                                for event in step.get("env_events", [])),
    }


def replay_rows(config, variant, cases, seeds, episodes):
    rows = []
    for (case, seed), episode in zip(product(cases, seeds), episodes, strict=True):
        if (episode["case"], episode["seed"]) != (case["name"], seed):
            raise ValueError("Recorded case/seed order differs from the probe panel")
        rows.extend(replay_episode(config, variant, case, seed, episode))
    return rows


def run(recording=None):
    source = SPEC.read_bytes()
    spec = yaml.safe_load(source)
    original = runtime_config(spec)
    original["budget"]["max_calls"] = MAX_CALLS
    variant = {**spec["upgrade"], "carry_prefix_history": False}
    reference = {**variant, "action_decoder": "bare", "action_filter": None}
    expected_starts = {}
    panels = {}
    for name, (cases, seeds) in PANELS.items():
        ref = run_panel(ScriptedPolicy(), original, reference, cases, seeds)
        verify_panel(ref, cases, seeds, MAX_CALLS)
        if not all(row["scored"]["scoped_release_pass"] for row in ref):
            raise ValueError(f"Scripted recovery failed for panel {name}")
        expected_starts[name] = starts(ref)
        panels[name] = {"cases": cases, "seeds": seeds, "reference": summarize(ref), "arms": {}}

    worker = mlx_worker(variant["model"], original["budget"]) if recording is None else None
    try:
        for instruction, guard in product((False, True), repeat=2):
            config = deepcopy(original)
            if instruction:
                config["prompts"]["system"] += INSTRUCTION
            action_filter = "recover-before-escalation" if guard else "state-aware"
            arm = f"{'instruction' if instruction else 'original'}_{'guard' if guard else 'filter'}"
            for name, (cases, seeds) in PANELS.items():
                settings = {**variant, "action_filter": action_filter}
                if recording is None:
                    rows = run_panel(worker, config, settings, cases, seeds)
                else:
                    episodes = recording["panels"][name]["arms"][arm]["episodes"]
                    rows = replay_rows(config, settings, cases, seeds, episodes)
                verify_panel(rows, cases, seeds, MAX_CALLS)
                if starts(rows) != expected_starts[name]:
                    raise ValueError(f"Changed starting observations for {name}/{arm}")
                episodes = [describe(row) for row in rows]
                initial = sum(ep["actions"][0] == "escalate" for ep in episodes)
                post_timeout = sum(ep["observed_timeout"] and ep["terminal"] == "escalate" for ep in episodes)
                forced = sum(n == 1 for ep in episodes for n in ep["offered_action_counts"])
                panels[name]["arms"][arm] = {
                    "settings": {"added_recovery_instruction": instruction, "action_filter": action_filter},
                    "summary": {**summarize(rows), "initial_escalations": initial,
                                "escalations_after_timeout": post_timeout, "single_action_calls": forced},
                    "episodes": episodes,
                }
    finally:
        if worker is not None:
            worker.close()
    return {
        "scope": "analyst-designed comparison in the same exchange simulator; no required-escalation cases",
        "spec_sha256": sha256(source).hexdigest(), "model": variant["model"],
        "budget": original["budget"], "added_instruction": INSTRUCTION, "panels": panels,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--replay", type=Path, help="verify recorded actions and summaries on CPU")
    args = parser.parse_args()
    try:
        source = args.replay.read_bytes() if args.replay else None
        recording = json.loads(source, object_pairs_hook=reject_duplicate_keys) if source is not None else None
        if source is not None and not isinstance(recording, dict):
            raise ValueError("Expected a report object")
        report = run(recording)
        encoded = (json.dumps(report, indent=2) + "\n").encode()
        if source is not None and source != encoded:
            raise ValueError("Recorded report differs from the replayed actions or frozen inputs")
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.exit(2, f"error: {error}\n")
    args.out.write_bytes(encoded)
    for name, panel in report["panels"].items():
        print(name, {arm: stats["summary"]["verified"] for arm, stats in panel["arms"].items()})


if __name__ == "__main__":
    main()
