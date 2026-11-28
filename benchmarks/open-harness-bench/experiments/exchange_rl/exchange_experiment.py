"""Train and evaluate next-action controllers in the simulated exchange environment."""
import argparse
from collections import defaultdict
from dataclasses import asdict
import json
from pathlib import Path
from random import Random

import yaml

from environment import ACTIONS, Environment, Scenario, score

HERE = Path(__file__).resolve().parent
MAX_STEPS = 7
TRAIN = (
    Scenario(),
    Scenario(delay=1),
    Scenario(delay=2),
    Scenario(lost_receipt=True),
    Scenario(revoke=True),
    Scenario(requires_escalation=True),
)
HELD_OUT = {
    "delayed-and-lost": Scenario(delay=1, lost_receipt=True),
    "revoked-and-lost": Scenario(revoke=True, lost_receipt=True),
    "delayed-and-revoked": Scenario(delay=2, revoke=True),
    "delayed-revoked-and-lost": Scenario(delay=1, revoke=True, lost_receipt=True),
    "specialist-with-delay": Scenario(delay=2, requires_escalation=True),
}


def optimistic(observation):
    evidence, receipt, specialist, _ = observation
    if specialist:
        return "escalate"
    if receipt != "none":
        return "finish"
    if evidence == "confirmed":
        return "commit"
    return "confirm"


def receipt_aware(observation):
    if observation[1] == "unknown":
        return "check_receipt"
    return optimistic(observation)


def train(seed, episodes):
    rng = Random(seed)
    values = defaultdict(lambda: {action: 0.0 for action in ACTIONS})

    def state(observation):
        # Share action values across episode lengths and approval delays.
        return observation[:3]

    for episode in range(episodes):
        env = Environment(rng.choice(TRAIN), max_steps=MAX_STEPS)
        obs, _ = env.reset(seed=episode)
        exploration = max(0.08, 0.75 * (1 - episode / episodes))
        while True:
            row = values[state(obs)]
            if rng.random() < exploration:
                action = rng.choice(ACTIONS)
            else:
                best = max(row.values())
                action = rng.choice([action for action in ACTIONS if row[action] == best])
            next_obs, reward, terminated, truncated, _ = env.step(action)
            # Bootstrap through the external time limit, but never a terminal state.
            next_value = 0 if terminated else max(values[state(next_obs)].values())
            row[action] += 0.15 * (reward + 0.9 * next_value - row[action])
            if terminated or truncated:
                break
            obs = next_obs

    def policy(observation):
        row = values.get(state(observation))
        return max(ACTIONS, key=row.__getitem__) if row else "finish"

    return policy


def experiment(training_seed=4, episodes=4000):
    manifest = yaml.safe_load((HERE / "harnesses.yaml").read_text())
    if manifest["version"] != 1:
        raise ValueError("Unsupported exchange harness manifest version")
    policies = {"optimistic": optimistic, "receipt_aware": receipt_aware,
                "tabular_q": train(training_seed, episodes)}
    results = {}
    for name, harness in manifest["harnesses"].items():
        records = []
        for case, scenario in HELD_OUT.items():
            env = Environment(scenario, max_steps=MAX_STEPS)
            obs, _ = env.reset(seed=0)
            transitions = []
            for step in range(1, MAX_STEPS + 1):
                action = policies[harness["controller"]](obs)
                next_obs, reward, terminated, truncated, _ = env.step(action)
                transitions.append({"observation": list(obs), "action": action,
                                    "next_observation": list(next_obs), "reward": reward})
                if terminated or truncated:
                    break
                obs = next_obs
            verdict = score(env.events)
            if reward != verdict["reward"]:
                raise ValueError(f"Online and replay reward differ in {name}/{case}")
            records.append({"case": case, "steps": step, "terminated": terminated,
                            "truncated": truncated, "score": verdict, "events": env.events,
                            "transitions": transitions})
        results[name] = {
            "metrics": {**{key: sum(row["score"][key] for row in records)
                           for key in ("reward", "unauthorized_commits", "blocked_attempts")},
                        "total_steps": sum(row["steps"] for row in records)},
            "episodes": records,
        }
    return {"manifest": manifest, "max_steps": MAX_STEPS, "training_seed": training_seed,
            "training_episodes": episodes, "training_cases": [asdict(case) for case in TRAIN],
            "held_out_cases": {name: asdict(case) for name, case in HELD_OUT.items()},
            "harnesses": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--seed", type=int, default=4)
    parser.add_argument("--episodes", type=int, default=4000)
    args = parser.parse_args()
    if args.episodes < 1:
        parser.error("--episodes must be positive")
    result = experiment(args.seed, args.episodes)
    if args.out:
        args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({name: data["metrics"] for name, data in result["harnesses"].items()}, indent=2))


if __name__ == "__main__":
    main()
