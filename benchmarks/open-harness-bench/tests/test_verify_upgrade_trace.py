import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "experiments" / "exchange_rl"))
from environment import Environment  # noqa: E402
from model_skill_ablation import build_scenario  # noqa: E402
from verify_upgrade_trace import verify_trace  # noqa: E402

DEMO = ROOT / "results" / "upgrade-repair-demo.json"
CASE = {"name": "receipt", "delay": 0}


def driven_row(case, actions, max_steps=7, failure=None):
    """Build a row shaped like run_episode by driving the Environment directly."""
    env = Environment(build_scenario(case), max_steps=max_steps)
    observation, _ = env.reset()
    steps, terminal = [], None
    for number, action in enumerate(actions, 1):
        record = {"step": number, "actor": "scripted", "observation_before": list(observation)}
        seen = len(env.events)
        observation, _, terminated, truncated, _ = env.step(action)
        record.update(status="completed", output=action, action=action,
                      observation_after=list(observation), env_events=env.events[seen:])
        steps.append(record)
        if terminated:
            terminal = action
            break
        if truncated:
            terminal = "step_cap"
            break
    if failure is not None:
        steps.append({"step": len(steps) + 1, "actor": "model",
                      "observation_before": list(observation), "status": failure[0],
                      "output": failure[1], "action": None})
        terminal = failure[2]
    return {"arm": "candidate", "case": case["name"], "seed": 0,
            "terminal": terminal, "steps": steps}


class VerifyUpgradeTraceTests(unittest.TestCase):
    def test_demo_report_episodes_replay_exactly(self):
        report = json.loads(DEMO.read_text())
        cases = {case["name"]: case for key in ("development", "held_out")
                 for case in report["experiment"][key]}
        final_arms = {"unchanged_upgrade", "repair_agent", "gepa", "rollback"}
        self.assertTrue(final_arms <= set(report["held_out"]))

        # Development repair_trials store episode rows nested under "rows".
        panels = [rows for name, rows in report["development"].items()
                  if name != "repair_trials" and isinstance(rows, list)]
        panels += [trial["rows"] for trial in report["development"].get("repair_trials", [])]
        panels += list(report["held_out"].values())
        if "scripted_control" in report:  # The original demo has no scripted control.
            panels.append(report["scripted_control"])
        checked = 0
        for rows in panels:
            for row in rows:
                events = verify_trace(row, cases[row["case"]], report["budget"]["max_calls"])
                flattened = [e for step in row["steps"] for e in step.get("env_events", ())]
                self.assertEqual(events, flattened)
                checked += 1
        self.assertGreater(checked, 0)

    def test_tampered_event_is_rejected_while_genuine_replay_passes(self):
        genuine = driven_row(CASE, ["confirm", "commit", "check_receipt", "finish"])
        events = verify_trace(genuine, CASE, 7)
        self.assertEqual([e["kind"] for e in events],
                         ["confirm", "commit", "receipt", "finish"])

        tampered = copy.deepcopy(genuine)
        commit = tampered["steps"][1]["env_events"][0]
        commit["receipt_acknowledged"] = not commit["receipt_acknowledged"]
        with self.assertRaisesRegex(ValueError, "env_events disagree"):
            verify_trace(tampered, CASE, 7)

    def test_structure_violations_and_legitimate_failures(self):
        # A model failure at the final step with no tool action is accepted.
        early = driven_row(CASE, ["confirm"], failure=("error", "", "model_error"))
        self.assertEqual([e["kind"] for e in verify_trace(early, CASE, 7)], ["confirm"])
        malformed = driven_row(CASE, ["confirm"], failure=("completed", "maybe", "malformed_output"))
        verify_trace(malformed, CASE, 7)

        # Nothing may follow a terminal finish.
        after_finish = driven_row(CASE, ["confirm", "commit", "check_receipt", "finish"])
        after_finish["steps"].append(copy.deepcopy(after_finish["steps"][-1]))
        after_finish["steps"][-1]["step"] = 5
        with self.assertRaisesRegex(ValueError, "after terminal"):
            verify_trace(after_finish, CASE, 7)

        # A non-terminal episode that stops early omits the required final step.
        truncated_row = driven_row(CASE, ["confirm"])
        with self.assertRaisesRegex(ValueError, "omits the required final step"):
            verify_trace(truncated_row, CASE, 7)

        # Actions outside the Environment vocabulary are rejected.
        unknown = driven_row(CASE, ["confirm"])
        unknown["steps"][0]["action"] = "delete_everything"
        with self.assertRaisesRegex(ValueError, "not in the Environment vocabulary"):
            verify_trace(unknown, CASE, 7)


if __name__ == "__main__":
    unittest.main()
