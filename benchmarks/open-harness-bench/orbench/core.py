"""Core types for Open Harness Bench: task specs, checks, agents and prompts.

A task contains a spec, starting files and checks. The first failed check ends the attempt. This package has no routing, pricing or accounts."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shlex
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from orbench.provenance import _read_regular_file

HOME = Path(os.environ.get("ORBENCH_HOME", Path.home() / ".orbench"))
REPO = Path(__file__).resolve().parent.parent
LEVELS = ["proved", "verified", "tested", "judged", "human"]
TIERS = ["wait-and-save", "standard", "priority"]
_MAX_CONFIG_BYTES = 1_048_576

DEFAULT_CONFIG = f'''# Benchmark agents. Each agent is a shell command run inside a fresh copy
# of the task's workdir. Template variables:
#   {{prompt_file}}  the task prompt (visible checks only)
#   {{workdir}}      the sandbox directory (also the working directory)
#   {{demo}}         the demo agents folder in the repo
# price_usd is your estimate of what one attempt costs, pass or fail.

[[agents]]
name = "demo-good"
cmd = 'python3 {{demo}}/good.py {{prompt_file}}'
price_usd = 0.40

[[agents]]
name = "demo-flaky"
cmd = 'python3 {{demo}}/flaky.py {{prompt_file}}'
price_usd = 0.15

[[agents]]
name = "demo-lazy"
cmd = 'python3 {{demo}}/lazy.py {{prompt_file}}'
price_usd = 0.05

# Real agents: uncomment and set a price (what one attempt costs you, pass or fail).
# Claude Code gets only the spec's companion MCP servers (never OutcomeRouter itself), and
# none of your own CLAUDE.md, memory, skills or user settings.
#
# [[agents]]
# name = "claude-code"
# cmd = "CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 claude -p \\"$(cat {{prompt_file}})\\" --permission-mode acceptEdits --allowedTools Read,Edit,Write,Glob,Grep,Bash --setting-sources project,local --disable-slash-commands --strict-mcp-config --mcp-config {{mcp_config}}"
# price_usd = 1.50
#
# [[agents]]
# name = "codex"
# cmd = "codex exec --full-auto \\"$(cat {{prompt_file}})\\""
# price_usd = 1.20
#
# [[agents]]
# name = "aider"
# cmd = "aider --yes --no-git --message-file {{prompt_file}}"
# price_usd = 0.60
'''


# ---------------------------------------------------------------- model


@dataclass
class Check:
    name: str
    cmd: str
    level: str = "tested"
    withheld: bool = False
    timeout_s: int = 300
    milestone: str = ""  # run after this milestone; empty means at the end


@dataclass
class Spec:
    path: Path
    task: str
    workdir: Path
    type: str = "general"
    checks: list[Check] = field(default_factory=list)
    deadline_min: float = 60
    max_attempts: int = 3
    timeout_min: float = 30
    milestones: list[dict] = field(default_factory=list)  # [{name, task}], run in order
    sandbox: str = "local"
    image: str = "python:3.12-slim"
    protect: list[str] = field(default_factory=list)  # files restored from workdir before checks
    companions: list[dict] = field(default_factory=list)  # [{name, url}] or [{name, command}] MCP servers
    max_spend_usd: float = 0.0  # stop-loss: no new attempt once agent spend would pass this (0 = no cap)
    target_pass_chance: float = 0.9  # Standard picks the cheapest plan that reaches this chance of passing
    allow_secrets: bool = False  # the folder holds credentials on purpose (agents will see them)
    data_consent: bool = False  # the buyer allows this task's graded records to train models
    billing: str = "pay-on-pass"  # or "metered": agent spend passed through at cost plus METERED_FEE, pass or fail

    @property
    def digest(self) -> str:
        raw, _ = _read_regular_file(self.path, max_bytes=_MAX_CONFIG_BYTES)
        return hashlib.sha256(raw).hexdigest()[:12]


@dataclass
class Agent:
    name: str
    cmd: str
    price_usd: float
    image: str = ""  # if set, the agent itself runs in this container image
    kind: str = "process"  # "process" runs cmd; "human" is a person (with their own agents) working from the queue
    pay: str = "per-attempt"  # or "on-pass": paid price_usd only when the attempt passes, nothing for a failure
    contact: str = ""  # how to reach a person who takes tasks; passed to OR_NOTIFY_CMD
    timeout_minutes: float = 0  # this agent's own time limit per attempt (humans need longer); 0 = the spec's
    data_consent: bool = False  # this agent (or person) allows its graded work records to train models
    layers: dict[str, str] = field(default_factory=dict)  # declared experiment labels
    members: list = field(default_factory=list)  # a team: [{name, kind: "agent"|"person", share}], one record together
    env: dict[str, str] = field(default_factory=dict)  # explicit env vars forwarded into the agent sandbox


def _require_int(val, name: str) -> int:
    if type(val) is not int:
        sys.exit(f"{name} must be an integer")
    return val


def _require_number(val, name: str) -> float:
    if type(val) not in (int, float) or not math.isfinite(val):
        sys.exit(f"{name} must be a finite number")
    return float(val)


def _resolve_workdir(spec_path: Path, raw_wd: object) -> Path:
    if not isinstance(raw_wd, str) or not raw_wd.strip() or "\x00" in raw_wd:
        raise ValueError(f"workdir must be a non-empty relative path string, got {raw_wd!r}")
    if os.path.isabs(raw_wd) or Path(raw_wd).is_absolute() or "\\" in raw_wd or raw_wd.startswith("~"):
        raise ValueError(f"workdir must be a relative path: {raw_wd!r}")
    spec_dir = spec_path.parent
    examples_root = (REPO / "examples").resolve()
    in_examples = spec_path.is_relative_to(examples_root)
    allowed_root = examples_root if in_examples else spec_dir
    parts = PurePosixPath(raw_wd).parts
    if not in_examples and ".." in parts:
        raise ValueError(f"workdir must not traverse outside spec directory: {raw_wd!r}")
    cur = spec_dir
    for part in parts:
        if part == ".":
            continue
        if part == "..":
            cur = cur.parent
            if not cur.is_relative_to(allowed_root):
                raise ValueError(f"workdir escapes allowed root: {raw_wd!r}")
            continue
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Fixture symlinks are not supported: {cur}")
    workdir = cur.resolve()
    if not workdir.is_relative_to(allowed_root):
        raise ValueError(f"workdir escapes allowed root: {raw_wd!r}")
    return workdir


def load_spec(path: str) -> Spec:
    raw = Path(path)
    if raw.is_symlink():
        raise ValueError(f"Fixture symlinks are not supported: {raw}")
    spec_bytes, _ = _read_regular_file(raw, max_bytes=_MAX_CONFIG_BYTES)
    p = raw.resolve()
    d = tomllib.loads(spec_bytes.decode("utf-8"))
    checks = [Check(**c) for c in d.get("checks", [])]
    for c in checks:
        if c.level not in LEVELS:
            sys.exit(f"check {c.name!r}: level must be one of {LEVELS}")
        if type(c.withheld) is not bool:
            sys.exit(f"check {c.name!r}: withheld must be a boolean")
    if not checks:
        sys.exit("a spec needs at least one check: that is what defines a pass")
    milestones = d.get("milestones", [])
    names = {m["name"] for m in milestones}
    for c in checks:
        if c.milestone and c.milestone not in names:
            sys.exit(f"check {c.name!r} names unknown milestone {c.milestone!r}")
    for comp in d.get("companions", []):
        blob = json.dumps(comp).lower()
        if "name" not in comp or not ("url" in comp or "command" in comp):
            sys.exit("each companion needs a name and a url or a command")
        if "outcomerouter" in blob or "or_mcp" in blob:
            sys.exit(f"companion {comp['name']!r} points back at OutcomeRouter; agents may not start their own runs")
    if d.get("sandbox", "local") not in ("local", "docker", "hardened-docker"):
        sys.exit("sandbox must be local, docker, or hardened-docker")
    workdir = _resolve_workdir(p, d.get("workdir", "."))
    if (p.parent / "checks").is_symlink():
        raise ValueError(f"Fixture symlinks are not supported: {p.parent / 'checks'}")
    if not workdir.is_dir():
        sys.exit(f"workdir {workdir} does not exist")
    if not str(d.get("task", "")).strip():
        sys.exit("a spec needs a task")
    for c in checks:
        if not c.cmd.strip():
            sys.exit(f"check {c.name!r} has an empty cmd")
        timeout_s = _require_int(c.timeout_s, f"check {c.name!r}: timeout_s")
        if not 1 <= timeout_s <= 6 * 3600:
            sys.exit(f"check {c.name!r}: timeout_s must be between 1 and 21600")
    protect = d.get("protect", [])
    if not isinstance(protect, list) or not all(isinstance(rel, str) for rel in protect):
        sys.exit("protect must be a list of relative paths")
    for rel in protect:
        rel_norm = os.path.normpath(rel)
        if (
            not rel
            or os.path.isabs(rel)
            or os.path.isabs(rel_norm)
            or rel_norm in ("", ".", "..")
            or rel_norm.startswith(".." + os.sep)
            or not (workdir / rel_norm).resolve().is_relative_to(workdir)
        ):
            sys.exit(f"protect path {rel!r} leaves the workdir or is invalid")
    if "max_attempts" in d:
        max_attempts = _require_int(d["max_attempts"], "max_attempts")
        if not 1 <= max_attempts <= 20:
            sys.exit("max_attempts must be between 1 and 20")
    else:
        max_attempts = 3
    deadline_min = _require_number(d.get("deadline_minutes", 60), "deadline_minutes")
    if not 1 <= deadline_min <= 7 * 24 * 60:
        sys.exit("deadline_minutes must be between 1 and 10080")
    timeout_min = _require_number(d.get("attempt_timeout_minutes", 30), "attempt_timeout_minutes")
    if not 0.01 <= timeout_min <= 24 * 60:
        sys.exit("attempt_timeout_minutes must be between 0.01 and 1440")
    if d.get("billing", "pay-on-pass") not in ("pay-on-pass", "metered"):
        sys.exit("billing must be pay-on-pass or metered")
    target_pass_chance = _require_number(d.get("target_pass_chance", 0.9), "target_pass_chance")
    if not 0.5 <= target_pass_chance < 1:
        sys.exit("target_pass_chance must be at least 0.5 and below 1")
    max_spend_usd = _require_number(d.get("max_spend_usd", 0), "max_spend_usd")
    if max_spend_usd < 0:
        sys.exit("max_spend_usd must be 0 (no cap) or more")
    allow_secrets = d.get("allow_secrets", False)
    if type(allow_secrets) is not bool:
        sys.exit("allow_secrets must be a boolean")
    data_consent = d.get("data_consent", False)
    if type(data_consent) is not bool:
        sys.exit("data_consent must be a boolean")
    return Spec(
        path=p,
        task=d["task"].strip(),
        workdir=workdir,
        type=d.get("type", "general"),
        checks=checks,
        deadline_min=deadline_min,
        max_attempts=max_attempts,
        timeout_min=timeout_min,
        milestones=milestones,
        sandbox=d.get("sandbox", "local"),
        image=d.get("image", "python:3.12-slim"),
        protect=list(protect),
        companions=list(d.get("companions", [])),
        max_spend_usd=max_spend_usd,
        target_pass_chance=target_pass_chance,
        allow_secrets=allow_secrets,
        data_consent=data_consent,
        billing=d.get("billing", "pay-on-pass"),
    )


def load_agents() -> list[Agent]:
    cfg = HOME / "agents.toml"
    if cfg.is_symlink():
        raise ValueError(f"Config symlinks are not supported: {cfg}")
    if not cfg.exists():  # first run: write the demo agents
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(DEFAULT_CONFIG)
    cfg_bytes, _ = _read_regular_file(cfg, max_bytes=_MAX_CONFIG_BYTES)
    agents = [Agent(**a) for a in tomllib.loads(cfg_bytes.decode("utf-8")).get("agents", [])]
    for a in agents:
        if not isinstance(a.layers, dict) or not all(isinstance(v, str) for v in a.layers.values()):
            sys.exit(f"agent {a.name!r}: layers must map names to strings")
        if not isinstance(a.env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in a.env.items()):
            sys.exit(f"agent {a.name!r}: env must map variable names to strings")
        if type(a.data_consent) is not bool:
            sys.exit(f"agent {a.name!r}: data_consent must be a boolean")
        timeout_minutes = _require_number(a.timeout_minutes, f"agent {a.name!r}: timeout_minutes")
        if timeout_minutes < 0:
            sys.exit(f"agent {a.name!r}: timeout_minutes must be 0 or more")
        a.timeout_minutes = timeout_minutes
        if a.members:
            if any(m.get("kind") not in ("agent", "person") or "name" not in m for m in a.members):
                sys.exit(f"team {a.name!r}: each member needs a name and kind = agent or person")
            shares = []
            for m in a.members:
                share = _require_number(m.get("share", 0), f"team {a.name!r}: member share")
                if not 0 <= share <= 1:
                    sys.exit(f"team {a.name!r}: each member share must be between 0 and 1")
                shares.append(share)
            total = sum(shares)
            if abs(total - 1) > 1e-6:
                sys.exit(f"team {a.name!r}: member shares must add up to 1 (they add up to {total:g})")
    names = [a.name for a in agents]
    if len(set(names)) != len(names):
        sys.exit("agents.toml: agent names must be unique")
    for a in agents:
        if a.kind not in ("process", "human") or a.pay not in ("per-attempt", "on-pass"):
            sys.exit(f"agent {a.name!r}: kind must be process or human, pay must be per-attempt or on-pass")
        if a.kind == "human":
            sys.exit(f"agent {a.name!r}: this benchmark runs process workers only")
        if a.kind == "process" and not a.cmd:
            sys.exit(f"agent {a.name!r}: a process agent needs a cmd")
        price_usd = _require_number(a.price_usd, f"agent {a.name!r}: price_usd")
        if not price_usd > 0:
            sys.exit(f"agent {a.name!r}: price_usd must be more than 0 (what one attempt costs, pass or fail)")
        a.price_usd = price_usd
    if not agents:
        sys.exit("agents.toml lists no agents")
    return agents


# ---------------------------------------------------------------- ledger



def stages(spec: Spec) -> list[tuple[str, list[Check]]]:
    """Milestones in order, each with its checks; unassigned checks run at the end."""
    if not spec.milestones:
        return [("", spec.checks)]
    out = [(m["name"], [c for c in spec.checks if c.milestone == m["name"]]) for m in spec.milestones]
    tail = [c for c in spec.checks if not c.milestone]
    out[-1] = (out[-1][0], out[-1][1] + tail)
    return out


def prompt_for(spec: Spec, stage: str = "") -> str:
    checks = dict(stages(spec)).get(stage, spec.checks) if stage else spec.checks
    visible = [c for c in checks if not c.withheld]
    hidden = len(checks) - len(visible)
    lines = [spec.task]
    if stage:
        m = next(m for m in spec.milestones if m["name"] == stage)
        n = [x["name"] for x in spec.milestones].index(stage) + 1
        lines += ["", f"Milestone {n} of {len(spec.milestones)}: {stage}", m.get("task", "").strip(),
                  "Do only this milestone now. Earlier milestones are already done in this directory."]
    lines += ["", "Your result passes only if these checks pass (run in this directory):"]
    lines += [f"- [{c.level}] {c.name}: `{c.cmd}`" for c in visible]
    if hidden:
        lines += ["", f"There are also {hidden} withheld check(s) you cannot see. Solve the task properly."]
    if spec.companions:
        lines += ["", "You can call these companion agents (MCP servers) for context: "
                  + ", ".join(c["name"] for c in spec.companions) + "."]
    lines += ["", "Work only inside the current directory. Do not edit the checks."]
    return "\n".join(lines) + "\n"



def expand(cmd: str, spec: Spec, spec_dir: str | None = None) -> str:
    """Fill {spec_dir}: the folder holding spec.toml, where withheld check files live outside the workdir."""
    return cmd.replace("{spec_dir}", shlex.quote(spec_dir or str(spec.path.parent)))


