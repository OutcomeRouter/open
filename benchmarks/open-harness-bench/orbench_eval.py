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
import hashlib
import json
import math
import os
import secrets
import shlex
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
_AGENT_TIMEOUT_MARKER = "__ORBENCH_AGENT_TIMEOUT__:"
_SAFE_PYTHON_FLAGS = frozenset({"-P", "-I", "-s", "-S", "-B", "-E", "-u"})
_IGNORED_DELIVERY = frozenset({".orbench", "sandbox-tools", "__pycache__"})
_MAX_DELIVERY_FILE_BYTES = 10 * 1024 * 1024
_MAX_DELIVERY_TOTAL_BYTES = 100 * 1024 * 1024

_CLEAN_PROTECT_SCRIPT = (
    "import os, shutil, stat, sys\n"
    "def _make_writable_dir(p):\n"
    "    try:\n"
    "        st = os.lstat(p)\n"
    "    except FileNotFoundError:\n"
    "        return\n"
    "    if stat.S_ISDIR(st.st_mode):\n"
    "        os.chmod(p, 0o700)\n"
    "def _make_tree_writable(root):\n"
    "    _make_writable_dir(root)\n"
    "    for dirpath, dirs, _ in os.walk(root, topdown=True, followlinks=False):\n"
    "        _make_writable_dir(dirpath)\n"
    "        keep = []\n"
    "        for d in dirs:\n"
    "            full = os.path.join(dirpath, d)\n"
    "            try:\n"
    "                st = os.lstat(full)\n"
    "            except FileNotFoundError:\n"
    "                continue\n"
    "            if stat.S_ISDIR(st.st_mode):\n"
    "                os.chmod(full, 0o700)\n"
    "                keep.append(d)\n"
    "        dirs[:] = keep\n"
    "def _on_rm_error(func, path, exc):\n"
    "    parent = os.path.dirname(path)\n"
    "    if parent:\n"
    "        _make_writable_dir(parent)\n"
    "    _make_writable_dir(path)\n"
    "    func(path)\n"
    "rel = os.path.normpath(sys.argv[1])\n"
    "if os.path.isabs(rel) or rel in ('', '.') or rel == '..' or rel.startswith('..' + os.sep):\n"
    "    raise SystemExit(2)\n"
    "_make_writable_dir('.')\n"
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
    "    if os.path.isdir(cur):\n"
    "        _make_writable_dir(cur)\n"
    "if os.path.islink(rel):\n"
    "    os.unlink(rel)\n"
    "elif os.path.isdir(rel):\n"
    "    _make_tree_writable(rel)\n"
    "    shutil.rmtree(rel, onexc=_on_rm_error)\n"
    "elif os.path.lexists(rel):\n"
    "    os.unlink(rel)\n"
)

_AGENT_PGID_WRAPPER = r"""
import os, signal, subprocess, sys, time

def _kill_group(pgid):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return
        if sig == signal.SIGTERM:
            time.sleep(0.1)

def _main():
    timeout_sentinel = sys.stdin.readline().strip()
    timeout_s = float(sys.argv[1])
    cmd = sys.argv[2]
    stripped = {
        "OR_VERIFIER_TOKEN",
        "OR_VERIFIER_ALLOW_LOCALHOST_HTTP",
        "OR_JUDGE_CMD",
        "ORBENCH_HOME",
        "OR_NOTIFY_CMD",
    }
    prefixes = ("OR_VERIFIER_", "OR_JUDGE_", "OR_NOTIFY_")
    child_env = {
        k: v for k, v in os.environ.items()
        if k not in stripped and not k.startswith(prefixes)
    }
    child_env["ORBENCH_IN_AGENT"] = "1"
    proc = subprocess.Popen(
        ["bash", "-c", cmd],
        stdin=subprocess.DEVNULL,
        start_new_session=True,
        env=child_env,
    )
    pgid = proc.pid

    def _on_signal(signum, _frame):
        _kill_group(pgid)
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    try:
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_group(pgid)
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
        if timeout_sentinel:
            sys.stderr.write(f"\n{timeout_sentinel}\n")
            sys.stderr.flush()
        raise SystemExit(124)
    finally:
        _kill_group(pgid)
        if proc.poll() is None:
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
    raise SystemExit(rc)

_main()
"""

# Security boundary note: _PYTHON_CHECK_HARNESS executes candidate Python code
# in-process to guard against accidental/simple early exits (sys.exit / os._exit)
# and stdlib module shadowing from the sandbox cwd. It is NOT a security boundary
# against adversarial untrusted candidates (which can still mutate in-process
# runtime state or spawn OS-level side effects); untrusted adversarial candidates
# require OS/container isolation.
_PYTHON_CHECK_HARNESS = r"""
'''In-process Python check harness.

Guards against accidental/simple exits and stdlib shadowing; adversarial
untrusted candidates require OS/container isolation.
'''
import argparse, doctest, importlib.machinery, importlib.util, os, runpy, sys, unittest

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
        unittest_main_real = os.path.realpath(sys.modules["unittest.main"].__file__)
        sys.argv = [target, *rest]
        try:
            runpy.run_path(target, run_name="__main__")
        except SystemExit as exc:
            frames = []
            tb = exc.__traceback__
            while tb is not None:
                frames.append((os.path.realpath(tb.tb_frame.f_code.co_filename), tb.tb_frame.f_code.co_name))
                tb = tb.tb_next
            origin = frames[-1][0] if frames else ""
            in_cwd = target_real == cwd_real or target_real.startswith(cwd_real + os.sep)
            is_direct_target_exit = origin == target_real
            is_direct_unittest_main = False
            if frames and frames[-1] == (unittest_main_real, "runTests"):
                idx = len(frames) - 1
                while idx >= 0 and frames[idx][0] == unittest_main_real:
                    idx -= 1
                if idx >= 0 and frames[idx][0] == target_real:
                    is_direct_unittest_main = True
            if exc.code in (None, 0) and not in_cwd and (is_direct_target_exit or is_direct_unittest_main):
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
        for idx, filename in enumerate(args.file):
            try:
                if filename.endswith(".py"):
                    mod_name = "_orbench_doctest_target" if idx == 0 else f"_orbench_doctest_target_{idx}"
                    spec = importlib.util.spec_from_file_location(mod_name, filename)
                    if spec is None or spec.loader is None:
                        raise SystemExit(1)
                    mod = importlib.util.module_from_spec(spec)
                    sys.modules[mod_name] = mod
                    spec.loader.exec_module(mod)
                    failures, attempted = doctest.testmod(mod, verbose=args.verbose, optionflags=opts)
                else:
                    failures, attempted = doctest.testfile(filename, module_relative=False,
                                                           verbose=args.verbose, optionflags=opts)
            except SystemExit as exc:
                raise SystemExit(exc.code if exc.code not in (None, 0) else 1)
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


def _reject_json_constant(token: str):
    raise ValueError(f"Non-standard JSON constant: {token}")


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def _strict_json_loads(data: bytes | str):
    return json.loads(
        data,
        parse_constant=_reject_json_constant,
        object_pairs_hook=_reject_duplicate_json_keys,
    )


def _raise_walk_error(exc: OSError) -> None:
    raise exc


def _open_dir_chain(root_fd: int, rel_parts: tuple[str, ...], *, create: bool, label: str) -> int:
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    cur_fd = os.dup(root_fd)
    try:
        for seg in rel_parts:
            if seg in ("", ".", ".."):
                raise ValueError(f"Invalid delivery path segment in {label}: {seg!r}")
            try:
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(seg, 0o755, dir_fd=cur_fd)
                next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError(
                        f"Refusing to deliver through symlink or non-directory in {label}: {seg}"
                    ) from exc
                raise
            old_fd = cur_fd
            cur_fd = next_fd
            os.close(old_fd)
        return cur_fd
    except Exception:
        os.close(cur_fd)
        raise


def _deliver_sandbox(
    here: str,
    deliver_to: str,
    *,
    max_file_bytes: int = _MAX_DELIVERY_FILE_BYTES,
    max_total_bytes: int = _MAX_DELIVERY_TOTAL_BYTES,
) -> None:
    src_root = Path(here)
    dst_root = Path(deliver_to)
    if src_root.is_symlink():
        raise ValueError(f"Refusing to deliver from symlinked sandbox root: {here}")
    if dst_root.is_symlink():
        raise ValueError(f"Refusing to deliver to symlinked target: {deliver_to}")

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | nofollow
    read_flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
    write_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | nofollow

    try:
        src_root_fd = os.open(src_root, dir_flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"Refusing to deliver from symlinked or non-directory sandbox root: {here}") from exc
        raise

    dst_root_fd = -1
    try:
        # Pre-validate the full sandbox tree before writing anything to dst_root.
        rel_dirs: list[tuple[str, ...]] = []
        rel_files: list[tuple[tuple[str, ...], str]] = []
        for dirpath, dirs, files in os.walk(src_root, followlinks=False, onerror=_raise_walk_error):
            rel_dir = Path(dirpath).relative_to(src_root)
            dir_parts = () if rel_dir == Path(".") else rel_dir.parts
            if dir_parts:
                rel_dirs.append(dir_parts)
            kept_dirs = []
            for d in sorted(dirs):
                if d in _IGNORED_DELIVERY:
                    continue
                full = Path(dirpath) / d
                if full.is_symlink():
                    raise ValueError(f"Refusing to deliver symlink from sandbox: {full.relative_to(src_root)}")
                st = os.lstat(full)
                if not stat.S_ISDIR(st.st_mode):
                    raise ValueError(f"Refusing to deliver non-directory entry from sandbox: {full.relative_to(src_root)}")
                kept_dirs.append(d)
            dirs[:] = kept_dirs
            for f in sorted(files):
                if f in _IGNORED_DELIVERY:
                    continue
                full = Path(dirpath) / f
                if full.is_symlink():
                    raise ValueError(f"Refusing to deliver symlink from sandbox: {full.relative_to(src_root)}")
                st = os.lstat(full)
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Refusing to deliver non-regular file from sandbox: {full.relative_to(src_root)}")
                rel_files.append((dir_parts, f))

        if dst_root.is_symlink():
            raise ValueError(f"Refusing to deliver to symlinked target: {deliver_to}")
        if not dst_root.exists():
            dst_root.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.mkdir(dst_root, 0o755)
            except FileExistsError:
                pass
        try:
            dst_root_fd = os.open(dst_root, dir_flags)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ValueError(f"Refusing to deliver to symlinked or non-directory target: {deliver_to}") from exc
            raise

        # Pin and create every subdirectory via O_DIRECTORY | O_NOFOLLOW on both trees.
        for dir_parts in rel_dirs:
            sfd = _open_dir_chain(src_root_fd, dir_parts, create=False, label="sandbox")
            os.close(sfd)
            dfd = _open_dir_chain(dst_root_fd, dir_parts, create=True, label="delivery target")
            os.close(dfd)

        total_bytes = 0
        for dir_parts, filename in rel_files:
            src_dir_fd = _open_dir_chain(src_root_fd, dir_parts, create=False, label="sandbox")
            dst_dir_fd = -1
            src_fd = -1
            dst_fd = -1
            try:
                dst_dir_fd = _open_dir_chain(dst_root_fd, dir_parts, create=True, label="delivery target")
                try:
                    src_fd = os.open(filename, read_flags, dir_fd=src_dir_fd)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise ValueError(f"Refusing to deliver symlink from sandbox: {filename}") from exc
                    raise
                st = os.fstat(src_fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Refusing to deliver non-regular file from sandbox: {filename}")
                if st.st_size > max_file_bytes:
                    raise ValueError(f"Refusing to deliver file exceeding {max_file_bytes} bytes: {filename}")
                mode = stat.S_IMODE(st.st_mode) or 0o644
                try:
                    dst_fd = os.open(filename, write_flags, mode, dir_fd=dst_dir_fd)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise ValueError(f"Refusing to overwrite symlink in delivery target: {filename}") from exc
                    raise
                dst_st = os.fstat(dst_fd)
                if not stat.S_ISREG(dst_st.st_mode):
                    raise ValueError(f"Refusing to deliver to non-regular target file: {filename}")
                file_bytes = 0
                while True:
                    chunk = os.read(src_fd, 65536)
                    if not chunk:
                        break
                    file_bytes += len(chunk)
                    total_bytes += len(chunk)
                    if file_bytes > max_file_bytes:
                        raise ValueError(f"Refusing to deliver file exceeding {max_file_bytes} bytes: {filename}")
                    if total_bytes > max_total_bytes:
                        raise ValueError(
                            f"Refusing to deliver sandbox exceeding {max_total_bytes} total bytes"
                        )
                    view = memoryview(chunk)
                    while view:
                        written = os.write(dst_fd, view)
                        view = view[written:]
            finally:
                if dst_fd >= 0:
                    os.close(dst_fd)
                if src_fd >= 0:
                    os.close(src_fd)
                if dst_dir_fd >= 0:
                    os.close(dst_dir_fd)
                os.close(src_dir_fd)
    finally:
        if dst_root_fd >= 0:
            os.close(dst_root_fd)
        os.close(src_root_fd)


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
        servers = {c["name"]: ({"type": c.get("type", "http"), "url": c["url"]} if "url" in c
                               else {"command": c["command"], "args": list(c.get("args", []))})
                   for c in spec_.companions}
        await sb.write_file(".orbench/mcp.json", json.dumps({"mcpServers": servers}, allow_nan=False))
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
        timeout_s = max(1, math.ceil(spec_.timeout_min * 60))
        timeout_sentinel = f"{_AGENT_TIMEOUT_MARKER}{secrets.token_hex(16)}"
        try:
            res = await sb.exec(
                ["python3", "-I", "-c", _AGENT_PGID_WRAPPER, str(timeout_s), cmd],
                input=timeout_sentinel + "\n",
                timeout=timeout_s + 5,
                env={"ORBENCH_IN_AGENT": "1"},
            )
        except TimeoutError:  # an agent deadline miss is a scored outcome, not an aborted sample
            state.metadata["agent_status"] = "timeout"
            state.metadata["agent_exit"] = None
            state.metadata["agent_output"] = ""
            return state
        if timeout_sentinel in res.stderr.splitlines():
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
        results = []
        for c in spec_.checks:  # stop at the first failed check
            if spec_.protect:
                await _restore_protected(sb, spec_)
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
        from tools.corpus_manifest import manifest as build_manifest
        if not manifest or split not in {"dev", "validation", "test"}:
            raise ValueError("Specify both manifest and split (dev, validation, test)")
        frozen = _strict_json_loads(_read_regular_file(Path(manifest))[0])
        if not isinstance(frozen, dict) or "seed" not in frozen or "tasks" not in frozen:
            raise ValueError("Invalid corpus manifest JSON")
        if frozen != build_manifest(root, frozen["seed"]):
            raise ValueError("Corpus manifest drift; review fixtures and split before running")
        assigned = {row["task_id"]: row for row in frozen["tasks"] if row["split"] == split}
        manifest_hash = hashlib.sha256(json.dumps(frozen, sort_keys=True, allow_nan=False).encode()).hexdigest()
        qualification_hash = None
        if qualification:
            from tools.qualify_corpus import qualified_task_ids
            report = _strict_json_loads(_read_regular_file(Path(qualification))[0])
            if not isinstance(report, dict):
                raise ValueError("Invalid qualification report JSON")
            eligible = qualified_task_ids(frozen, report)
            assigned = {key: row for key, row in assigned.items() if key in eligible}
            qualification_hash = hashlib.sha256(json.dumps(report, sort_keys=True, allow_nan=False).encode()).hexdigest()
        expected_ids_hash = hashlib.sha256(json.dumps(sorted(assigned), allow_nan=False).encode()).hexdigest()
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
