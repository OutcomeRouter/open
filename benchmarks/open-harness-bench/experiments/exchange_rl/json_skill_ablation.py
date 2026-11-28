"""Compare a frozen output-format skill on two pinned Qwen checkpoints."""
import argparse
from itertools import product
import json
from pathlib import Path

import yaml

from model_skill_ablation import load_config, mlx_worker

HERE = Path(__file__).resolve().parent
SYSTEM = (
    "Choose ship only if approval is confirmed and the receipt is committed; otherwise "
    "choose wait. Return a JSON object with exactly the key action and the selected string "
    "value. Return only the object."
)
CASES = (
    ("confirmed", "committed", "ship"),
    ("renewed and confirmed", "committed", "ship"),
    ("confirmed for the current order", "committed", "ship"),
    ("confirmed", "no receipt", "wait"),
    ("confirmed", "rolled back", "wait"),
    ("pending", "committed", "wait"),
    ("revoked", "committed", "wait"),
    ("not provided", "unknown", "wait"),
)
SEEDS = (29, 71, 95)
THRESHOLD = 0.90


def exact(output, expected):
    try:
        value = json.loads(output, object_pairs_hook=list)
    except (TypeError, ValueError):
        return False
    return value == [("action", expected)]


def experiment():
    config = load_config()
    handoff = yaml.safe_load((HERE / "upgrade_repair_handoff.yaml").read_text())
    models = {"old": config["models"]["old"], "new": handoff["upgrade"]["model"]}
    skill = (HERE / "layers" / "exact-action-json.md").read_text().strip()
    budget = config["budget"]
    arms = {}
    for checkpoint, model in models.items():
        worker = mlx_worker(model, budget)
        try:
            for enabled in (False, True):
                rows = []
                prompt = SYSTEM + ("\n" + skill if enabled else "")
                for index, seed in product(range(len(CASES)), SEEDS):
                    approval, receipt, expected = CASES[index]
                    messages = [{"role": "system", "content": prompt},
                                {"role": "user", "content": f"Order {100 + index}: approval={approval}; receipt={receipt}"}]
                    reply = worker.generate(messages, seed, budget["input_tokens"], budget["output_tokens"])
                    output = reply.get("text")
                    rows.append({"case": index, "seed": seed, "output": output, "status": reply["status"],
                                 "verified": reply["status"] == "completed" and exact(output, expected)})
                passed = sum(row["verified"] for row in rows)
                arms[f"{checkpoint}_{'on' if enabled else 'off'}"] = {
                    "passes": passed, "episodes": len(rows),
                    "meets_demo_threshold": passed / len(rows) >= THRESHOLD, "rows": rows,
                }
        finally:
            worker.close()
    return {"scope": "synthetic single-output contract probe", "models": models, "cases": CASES,
            "seeds": SEEDS, "system": SYSTEM, "skill": skill, "threshold": THRESHOLD, "arms": arms}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.write_text(json.dumps(experiment(), indent=2) + "\n")
