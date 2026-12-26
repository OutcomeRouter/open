"""Inspect AI eval for Open Harness Bench.

Each attempt is one Inspect eval: the task's workdir is copied into an Inspect
sandbox, the agent runs there as a solver (no model calls from Inspect), and the
spec's checks are the scorer. Use --log-dir to keep the logs for a comparison together.

You can also run it directly:

    inspect eval orbench_eval.py@outcome -T spec=examples/fizzbuzz/spec.toml \
        -T agent=demo-good --model mockllm/model
"""

from __future__ import annotations

import errno
import math
import os
import secrets
import shlex
import shutil
import stat
from pathlib import Path

from inspect_ai import Task, task
from inspect_ai.dataset import Sample
from inspect_ai.scorer import CORRECT, INCORRECT, Score, Target, accuracy, scorer
from inspect_ai.solver import Generate, TaskState, solver
from inspect_ai.util import sandbox

import orbench.core as orc
from orbench.provenance import _read_regular_file, experiment_metadata, task_identity

_CHECK_MARKER = "__ORBENCH_CHECK_COMPLETE__:"
_SAFE_PYTHON_FLAGS = frozenset({"-P", "-I", "-s", "-S", "-B", "-E", "-u"})
_IGNORED_DELIVERY = frozenset({".orbench", "sandbox-tools", "__pycache__"})

_CLEAN_PROTECT_SCRIPT = (
    "import os, shutil, sys\n"
    "rel = os.path.normpath(sys.argv[1])\n"
    "if os.path.isabs(rel) or rel in ('', '.') or rel == '..' or rel.startswith('..' + os.sep):\n"
    "    raise SystemExit(2)\n"
    "parts = rel.split(os.sep)\n"
    "cur = ''\n"
    "for part in parts[:-1]:\n"
    "    cur = os.path.join(cur, part) if cur else part\n"
    "    if os.path.islink(cur):\n"
    "        os.unlink(cur)\n"
    "        break\n"
    "    if os.path.exists(cur) and not os.path.isdir(cur):\n"
    "        os.unlink(cur)\n"
    "        break\n"
    "if os.path.islink(rel):\n"
    "    os.unlink(rel)\n"
    "elif os.path.isdir(rel):\n"
    "    shutil.rmtree(rel)\n"
    "elif os.path.lexists(rel):\n"
    "    os.unlink(rel)\n"
)

_PYTHON_CHECK_HARNESS = r"""
import argparse, doctest, importlib.machinery, os, runpy, sys, unittest

def _main():
    marker = sys.stdin.readline().strip()
    try:
        sys.stdin = open(os.devnull, "r")
    except OSError:
        pass
    out_fd = os.dup(1)
    cwd = os.getcwd()
    cwd_real = os.path.realpath(cwd)
    stdlib = frozenset(sys.stdlib_module_names)
    stdlib_paths = tuple(p for p in sys.path if p and os.path.realpath(p) != cwd_real)
    pf = importlib.machinery.PathFinder

    class _StdlibFirst:
        @staticmethod
        def find_spec(fullname, path, target=None):
            if path is None and fullname.split(".", 1)[0] in stdlib:
                return pf.find_spec(fullname, stdlib_paths, target)
            return None

    pf_idx = next((i for i, f in enumerate(sys.meta_path) if f is pf), len(sys.meta_path))
    sys.meta_path.insert(pf_idx, _StdlibFirst)
    sys.path.append(cwd)

    mode = sys.argv[1]
    target = sys.argv[2]
    rest = sys.argv[3:]

    if mode == "code":
        sys.argv = ["-c", *rest]
        ns = {"__name__": "__main__"}
        try:
            exec(compile(target, "<string>", "exec"), ns, ns)
        except SystemExit as exc:
            raise SystemExit(exc.code if exc.code not in (None, 0) else 1)
    elif mode == "script":
        target_real = os.path.realpath(target)
        sys.argv = [target, *rest]
        try:
            runpy.run_path(target, run_name="__main__")
        except SystemExit as exc:
            tb = exc.__traceback__
            while tb is not None and tb.tb_next is not None:
                tb = tb.tb_next
            origin = os.path.realpath(tb.tb_frame.f_code.co_filename) if tb is not None else ""
            in_cwd = target_real == cwd_real or target_real.startswith(cwd_real + os.sep)
            if exc.code in (None, 0) and origin == target_real and not in_cwd:
                pass
            else:
                raise SystemExit(exc.code if exc.code not in (None, 0) else 1)
    elif mode == "unittest":
        try:
            prog = unittest.main(module=None, argv=["unittest", *rest], exit=False)
        except SystemExit as exc:
            raise SystemExit(exc.code if exc.code not in (None, 0) else 1)
        if not prog.result.wasSuccessful() or prog.result.testsRun == 0:
            raise SystemExit(1)
    elif mode == "doctest":
        parser = argparse.ArgumentParser(prog="doctest")
        parser.add_argument("-v", "--verbose", action="store_true", default=False)
        parser.add_argument("-o", "--option", action="append",
                            choices=doctest.OPTIONFLAGS_BY_NAME.keys(), default=[])
        parser.add_argument("-f", "--fail-fast", action="store_true")
        parser.add_argument("file", nargs="+")
        args = parser.parse_args(rest)
        opts = 0
        for opt in args.option:
            opts |= doctest.OPTIONFLAGS_BY_NAME[opt]
        if args.fail_fast:
            opts |= doctest.FAIL_FAST
        total_attempted = 0
        for filename in args.file:
            if filename.endswith(".py"):
                dirname, base = os.path.split(filename)
                if dirname and dirname not in sys.path:
                    sys.path.append(dirname)
                mod = __import__(base[:-3])
                failures, attempted = doctest.testmod(mod, verbose=args.verbose, optionflags=opts)
            else:
                failures, attempted = doctest.testfile(filename, module_relative=False,
                                                       verbose=args.verbose, optionflags=opts)
            total_attempted += attempted
            if failures:
                raise SystemExit(1)
        if total_attempted == 0:
            raise SystemExit(1)
    else:
        raise SystemExit(2)

    try:
        sys.stdout.flush()
    except Exception:
        pass
    os.write(out_fd, (f"\n{marker}\n").encode("utf-8"))
    os.close(out_fd)

_main()
"""


def _require_local(spec: orc.Spec) -> None:
    if spec.sandbox != "local":
        raise ValueError(f"{spec.path}: this runner supports only the local sandbox")


def _validate_spec(spec: orc.Spec) -> None:
    _require_local(spec)
    if spec.milestones:
        raise NotImplementedError(f"{spec.path}: milestones are not supported by this runner")
    if any(c.withheld for c in spec.checks):
        workdir = spec.workdir.resolve()
        spec_path = spec.path.resolve()
        checks_dir = (spec.path.parent / "checks").resolve()
        if spec_path.is_relative_to(workdir) or checks_dir.is_relative_to(workdir):
            raise ValueError(
                f"{spec.path}: workdir must not contain spec.toml or checks/ when withheld checks exist"
            )


def _files(workdir: Path) -> dict[str, str]:
    if workdir.is_symlink():
        raise ValueError(f"Fixture symlinks are not supported: {workdir.name}")
    out = {}
    for p in sorted(workdir.rglob("*")):
        rel = p.relative_to(workdir)
        if {".git", "__pycache__"}.intersection(rel.parts):
            continue
        if p.is_symlink():
            raise ValueError(f"Fixture symlinks are not supported: {rel.as_posix()}")
        if p.is_file():
            out[rel.as_posix()] = str(p)
    return out


def _has_unquoted_shell_syntax(cmd: str) -> bool:
    in_single = False
    in_double = False
    escape = False
    for ch in cmd:
        if escape:
            escape = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == "\\":
            escape = True
            continue
        if in_double:
            if ch == '"':
                in_double = False
            elif ch in "$`":
                return True
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch in "|&;<>()`$\n":
            return True
    return in_single or in_double or escape


def _parse_python_check(expanded: str) -> tuple[str, str, str, list[str]] | None:
    """Recognize direct python3 check commands so they run under the hardened harness."""
    if _has_unquoted_shell_syntax(expanded):
        return None
    try:
        tokens = shlex.split(expanded)
    except ValueError:
        return None
    if len(tokens) < 2:
        return None
    exe = os.path.basename(tokens[0])
    if exe not in {"python", "python3"} and not exe.startswith("python3."):
        return None
    idx = 1
    while idx < len(tokens) and tokens[idx] in _SAFE_PYTHON_FLAGS:
        idx += 1
    if idx >= len(tokens):
        return None
    if tokens[idx] == "-c" and idx + 1 < len(tokens):
        return (tokens[0], "code", tokens[idx + 1], tokens[idx + 2:])
    if tokens[idx] == "-m" and idx + 1 < len(tokens):
        mod = tokens[idx + 1]
        if mod in {"doctest", "unittest"}:
            return (tokens[0], mod, "", tokens[idx + 2:])
        return None
    if not tokens[idx].startswith("-"):
        return (tokens[0], "script", tokens[idx], tokens[idx + 1:])
    return None


async def _run_check(sb, check: orc.Check, spec: orc.Spec) -> tuple[bool, str]:
    expanded = orc.expand(check.cmd, spec)
    parsed = _parse_python_check(expanded)
    env = {"PYTHONSAFEPATH": "1", "PYTHONNOUSERSITE": "1"}
    if parsed is not None:
        py, mode, target, rest = parsed
        expected_marker = f"{_CHECK_MARKER}{secrets.token_hex(16)}"
        r = await sb.exec(
            [py, "-I", "-c", _PYTHON_CHECK_HARNESS, mode, target, *rest],
            input=expected_marker + "\n",
            timeout=check.timeout_s,
            env=env,
        )
        lines = r.stdout.splitlines()
        completed = expected_marker in lines
        clean_stdout = "\n".join(line for line in lines if line != expected_marker)
        passed = r.returncode == 0 and completed
        output = clean_stdout + r.stderr
        if r.returncode == 0 and not completed:
            output = (output + "\ncheck exited before completion sentinel").strip()
        return passed, output
    r = await sb.exec(["bash", "-c", expanded], timeout=check.timeout_s, env=env)
    return r.returncode == 0, r.stdout + r.stderr


async def _restore_protected(sb, spec: orc.Spec) -> None:
    workdir = spec.workdir.resolve()
    for rel in spec.protect:
        rel_norm = os.path.normpath(rel)
        if os.path.isabs(rel_norm) or rel_norm in ("", ".", "..") or rel_norm.startswith(".." + os.sep):
            raise ValueError(f"Invalid protect path: {rel!r}")
        src = spec.workdir / rel_norm
        if src.is_symlink() or not src.resolve().is_relative_to(workdir):
            raise ValueError(f"Protected fixture path cannot be a symlink or leave workdir: {rel!r}")
        clean = await sb.exec(["python3", "-I", "-c", _CLEAN_PROTECT_SCRIPT, rel_norm])
        if clean.returncode != 0:
            raise ValueError(f"Failed to clean protected path {rel!r}: {clean.stderr}")
        if src.is_file():
            files = [src]
        elif src.is_dir():
            files = []
            for f in sorted(src.rglob("*")):
                if f.is_symlink():
                    raise ValueError(f"Protected fixture contains symlink: {f}")
                if f.is_file():
                    files.append(f)
        else:
            files = []
        for f in files:
            data, _ = _read_regular_file(f)
            await sb.write_file(f.relative_to(spec.workdir).as_posix(), data)


def _safe_copy_file(src: str, dst: str) -> str:
    src_path = Path(src)
    dst_path = Path(dst)
    if src_path.is_symlink():
        raise ValueError(f"Refusing to deliver symlink from sandbox: {src}")
    if dst_path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink in delivery target: {dst}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(src, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"Refusing to deliver symlink from sandbox: {src}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Refusing to deliver non-regular file from sandbox: {src}")
        with os.fdopen(fd, "rb") as reader:
            fd = -1
            out_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
            out_fd = os.open(dst, out_flags, stat.S_IMODE(st.st_mode) or 0o644)
            with os.fdopen(out_fd, "wb") as writer:
                shutil.copyfileobj(reader, writer)
    finally:
        if fd >= 0:
            os.close(fd)
    return dst


def _deliver_sandbox(here: str, deliver_to: str) -> None:
    src_root = Path(here)
    dst_root = Path(deliver_to)
    if src_root.is_symlink():
        raise ValueError(f"Refusing to deliver from symlinked sandbox root: {here}")
    if dst_root.is_symlink():
        raise ValueError(f"Refusing to deliver to symlinked target: {deliver_to}")
    for dirpath, dirs, files in os.walk(src_root, followlinks=False):
        dirs[:] = [d for d in dirs if d not in _IGNORED_DELIVERY]
        for d in dirs:
            full = Path(dirpath) / d
            if full.is_symlink():
                raise ValueError(f"Refusing to deliver symlink from sandbox: {full.relative_to(src_root)}")
        for f in files:
            if f in _IGNORED_DELIVERY:
                continue
            full = Path(dirpath) / f
            if full.is_symlink():
                raise ValueError(f"Refusing to deliver symlink from sandbox: {full.relative_to(src_root)}")
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Refusing to deliver non-regular file from sandbox: {full.relative_to(src_root)}")
    shutil.copytree(
        src_root,
        dst_root,
        ignore=shutil.ignore_patterns(".orbench", "sandbox-tools", "__pycache__"),
        symlinks=False,
        copy_function=_safe_copy_file,
        dirs_exist_ok=True,
    )


def _spec_of(state: TaskState, spec: orc.Spec | None) -> orc.Spec:
    """A single-task eval passes its spec in; a suite keeps each sample's spec path in metadata."""
    return spec or orc.load_spec(state.metadata["spec"])


@solver
def shell_agent(agent: orc.Agent, spec: orc.Spec | None, tier: str):
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        spec_ = _spec_of(state, spec)
        _validate_spec(spec_)
        if task_identity(spec_) != state.metadata["fixture_sha256"]:
            raise ValueError("Task fixture changed before worker execution")
        sb = sandbox()
        await sb.write_file(".orbench/PROMPT.md", orc.prompt_for(spec_))
        import json as _json
        servers = {c["name"]: ({"type": c.get("type", "http"), "url": c["url"]} if "url" in c
                               else {"command": c["command"], "args": list(c.get("args", []))})
                   for c in spec_.companions}
        await sb.write_file(".orbench/mcp.json", _json.dumps({"mcpServers": servers}))
        here = (await sb.exec(["pwd"])).stdout.strip()
        cmd = agent.cmd.format(
            prompt_file=shlex.quote(f"{here}/.orbench/PROMPT.md"),
            workdir=shlex.quote(here),
            demo=shlex.quote(str(orc.REPO / "demo_agents")),
            repo=shlex.quote(str(orc.REPO)),
            mcp_config=shlex.quote(f"{here}/.orbench/mcp.json"),
        )
        if tier == "wait-and-save":
            cmd = f"nice -n 10 bash -c {shlex.quote(cmd)}"
        try:
            res = await sb.exec(
                ["bash", "-c", cmd],
                timeout=max(1, math.ceil(spec_.timeout_min * 60)),
                env={"ORBENCH_IN_AGENT": "1"},
            )
        except TimeoutError:  # an agent deadline miss is a scored outcome, not an aborted sample
            state.metadata["agent_status"] = "timeout"
            state.metadata["agent_exit"] = None
            state.metadata["agent_output"] = ""
            return state
        state.metadata["agent_status"] = "completed"
        state.metadata["agent_exit"] = res.returncode
        state.metadata["agent_output"] = (res.stdout + res.stderr)[-4000:]
        return state

    return solve


@scorer(metrics=[accuracy()])
def spec_checks(spec: orc.Spec | None, deliver_to: str | None):
    async def score(state: TaskState, target: Target) -> Score:
        spec_ = _spec_of(state, spec)
        _validate_spec(spec_)
        if task_identity(spec_) != state.metadata["fixture_sha256"]:
            raise ValueError("Task fixture changed before verification")
        if state.metadata.get("agent_status") == "timeout":  # no checks, no delivery for a timed-out attempt
            return Score(
                value=INCORRECT,
                explanation="agent timed out",
                metadata={"verdict": "fail", "reason": "agent_timeout", "checks": []},
            )
        sb = sandbox()
        await _restore_protected(sb, spec_)
        results = []
        for c in spec_.checks:  # stop at the first failed check
            try:
                passed_check, output = await _run_check(sb, c, spec_)
            except TimeoutError:
                passed_check, output = False, "check timed out"
            results.append({
                "name": c.name, "level": c.level, "withheld": c.withheld,
                "passed": passed_check, "output": output[-1500:],
            })
            if not passed_check:
                break  # a failed check stops the attempt early
        if task_identity(spec_) != state.metadata["fixture_sha256"]:
            raise ValueError("Task fixture changed during verification")
        passed = len(results) == len(spec_.checks) and all(x["passed"] for x in results)
        if passed and deliver_to:
            here = (await sb.exec(["pwd"])).stdout.strip()
            _deliver_sandbox(here, deliver_to)
        failed = next((x["name"] for x in results if not x["passed"]), None)
        return Score(
            value=CORRECT if passed else INCORRECT,
            explanation="all checks passed" if passed else f"failed: {failed}",
            metadata={"verdict": "pass" if passed else "fail", "checks": results},
        )

    return score


def build_task(spec: orc.Spec, agent: orc.Agent, tier: str = "standard", deliver_to: str | None = None) -> Task:
    _validate_spec(spec)
    return Task(
        name=f"outcome-{agent.name}",
        dataset=[Sample(id=spec.digest, input=orc.prompt_for(spec), files=_files(spec.workdir),
                        metadata=experiment_metadata(spec, agent, tier))],
        solver=shell_agent(agent, spec, tier),
        scorer=spec_checks(spec, deliver_to),
        sandbox=spec.sandbox,
    )


@task
def suite(tasks: str, agent: str, tier: str = "standard", manifest: str = "", split: str = "", qualification: str = "") -> Task:
    """Every spec.toml under `tasks` as one eval: one sample per task, scored by its own checks.

        inspect eval orbench_eval.py@suite -T tasks=tasks/humaneval -T agent=claude-haiku --model mockllm/model
    """
    root = Path(tasks).resolve()
    assigned = {}
    if manifest or split or qualification:
        import json, hashlib
        from tools.corpus_manifest import manifest as build_manifest
        if not manifest or split not in {"dev", "validation", "test"}:
            raise ValueError("Specify both manifest and split (dev, validation, test)")
        frozen = json.loads(Path(manifest).read_text())
        if frozen != build_manifest(root, frozen["seed"]):
            raise ValueError("Corpus manifest drift; review fixtures and split before running")
        assigned = {row["task_id"]: row for row in frozen["tasks"] if row["split"] == split}
        manifest_hash = hashlib.sha256(json.dumps(frozen, sort_keys=True).encode()).hexdigest()
        qualification_hash = None
        if qualification:
            from tools.qualify_corpus import qualified_task_ids
            report = json.loads(Path(qualification).read_text())
            eligible = qualified_task_ids(frozen, report)
            assigned = {key: row for key, row in assigned.items() if key in eligible}
            qualification_hash = hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()
        expected_ids_hash = hashlib.sha256(json.dumps(sorted(assigned)).encode()).hexdigest()
        paths = [root / task_id / "spec.toml" for task_id in sorted(assigned)]
    else:
        paths = sorted(root.rglob("spec.toml"))
    if not paths:
        raise ValueError(f"no spec.toml under {tasks}")
    loaded = []
    for p in paths:
        s = orc.load_spec(str(p))
        _validate_spec(s)
        loaded.append((p, s))
    ag = next((a for a in orc.load_agents() if a.name == agent), None)
    if ag is None:
        raise ValueError(f"no agent named {agent!r} in {orc.HOME / 'agents.toml'}")
    samples = []
    for p, s in loaded:
        task_id = p.parent.relative_to(root).as_posix()
        extra = {}
        if assigned:
            row = assigned[task_id]
            extra = {"group_sha256": row["group_sha256"], "corpus_split": split,
                     "manifest_sha256": manifest_hash, "expected_ids_sha256": expected_ids_hash,
                     "qualification_sha256": qualification_hash}
        samples.append(Sample(id=task_id, input=orc.prompt_for(s), files=_files(s.workdir),
                              metadata={"spec": str(p), **experiment_metadata(s, ag, tier), **extra}))
    return Task(name=f"suite-{Path(tasks).name}-{ag.name}", dataset=samples,
                solver=shell_agent(ag, None, tier), scorer=spec_checks(None, None), sandbox="local")


@task
def outcome(spec: str, agent: str, tier: str = "standard", deliver_to: str | None = None) -> Task:
    """Run one agent on one task as an Inspect eval."""
    s = orc.load_spec(spec)
    _validate_spec(s)
    ag = next((a for a in orc.load_agents() if a.name == agent), None)
    if ag is None:
        raise ValueError(f"no agent named {agent!r} in {orc.HOME / 'agents.toml'}")
    return build_task(s, ag, tier, deliver_to)
