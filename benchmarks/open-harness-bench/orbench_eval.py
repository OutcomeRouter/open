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
from orbench.sandbox import resolve_sandbox

_CHECK_MARKER = "__ORBENCH_CHECK_COMPLETE__:"
_CHECK_TIMEOUT_MARKER = "__ORBENCH_CHECK_TIMEOUT__:"
_CHECK_WRAPPER_COMPLETE_MARKER = "__ORBENCH_CHECK_WRAPPER_COMPLETE__:"
_AGENT_TIMEOUT_MARKER = "__ORBENCH_AGENT_TIMEOUT__:"
_AGENT_COMPLETE_MARKER = "__ORBENCH_AGENT_COMPLETE__:"
_SAFE_PYTHON_FLAGS = frozenset({"-P", "-I", "-s", "-S", "-B", "-E", "-u"})
_IGNORED_DELIVERY = frozenset({".orbench", "sandbox-tools", "__pycache__"})
_MAX_DELIVERY_FILE_BYTES = 10 * 1024 * 1024
_MAX_DELIVERY_TOTAL_BYTES = 100 * 1024 * 1024
_MAX_DELIVERY_ENTRIES = 10_000
_HEX64_CHARS = frozenset("0123456789abcdef")

_EVALUATOR_STRIPPED_ENV = (
    "OR_VERIFIER_TOKEN",
    "OR_VERIFIER_ALLOW_LOCALHOST_HTTP",
    "OR_JUDGE_CMD",
    "ORBENCH_HOME",
    "OR_NOTIFY_CMD",
)
_EVALUATOR_STRIPPED_PREFIXES = ("OR_VERIFIER_", "OR_JUDGE_", "OR_NOTIFY_")
_JUDGE_PROVIDER_ENV = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENROUTER_API_KEY",
    "AZURE_OPENAI_API_KEY",
)
_JUDGE_PROVIDER_PREFIXES = (
    "OR_JUDGE_",
    "CLAUDE_CODE_",
    "ANTHROPIC_",
    "OPENAI_",
    "AZURE_OPENAI_",
)
_SECRET_STRIPPED_ENV = _EVALUATOR_STRIPPED_ENV + _JUDGE_PROVIDER_ENV + (
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITLAB_TOKEN",
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "NPM_TOKEN",
    "PYPI_TOKEN",
    "TWINE_PASSWORD",
    "DOCKER_PASSWORD",
    "SLACK_TOKEN",
    "DATABASE_URL",
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
    "GPG_AGENT_INFO",
    "KUBECONFIG",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "NETRC",
)
_SECRET_STRIPPED_PREFIXES = _EVALUATOR_STRIPPED_PREFIXES + (
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_CLOUD_",
    "CLAUDE_CODE_",
    "ANTHROPIC_",
    "OPENAI_",
    "GITHUB_",
    "GH_",
    "HF_",
    "HUGGINGFACE_",
    "STRIPE_",
    "TWILIO_",
    "SECRET_",
    "API_KEY_",
)
_LOADER_UNSET_ENV = (
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "BASH_ENV",
    "ENV",
    "PYTHONPATH",
    "PYTHONSTARTUP",
    "PYTHONINSPECT",
    "PYTHONHOME",
)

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
    "def _remove_entry(path):\n"
    "    if os.path.islink(path):\n"
    "        os.unlink(path)\n"
    "    elif os.path.isdir(path):\n"
    "        _make_tree_writable(path)\n"
    "        shutil.rmtree(path, onexc=_on_rm_error)\n"
    "    elif os.path.lexists(path):\n"
    "        os.unlink(path)\n"
    "def _purge_pycache(dirpath):\n"
    "    if os.path.islink(dirpath) or not os.path.isdir(dirpath):\n"
    "        return\n"
    "    _make_writable_dir(dirpath)\n"
    "    _remove_entry(os.path.join(dirpath, '__pycache__'))\n"
    "rel = os.path.normpath(sys.argv[1])\n"
    "if os.path.isabs(rel) or rel in ('', '.') or rel == '..' or rel.startswith('..' + os.sep):\n"
    "    raise SystemExit(2)\n"
    "_make_writable_dir('.')\n"
    "_purge_pycache('.')\n"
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
    "        _purge_pycache(cur)\n"
    "_remove_entry(rel)\n"
    "if rel.endswith('.py'):\n"
    "    parent = os.path.dirname(rel) or '.'\n"
    "    stem = os.path.basename(rel)[:-3]\n"
    "    if not os.path.islink(parent) and os.path.isdir(parent):\n"
    "        _make_writable_dir(parent)\n"
    "        _purge_pycache(parent)\n"
    "        _remove_entry(os.path.join(parent, stem))\n"
    "        for name in os.listdir(parent):\n"
    "            for ext in ('.so', '.pyd', '.pyc', '.pyo'):\n"
    "                if name == stem + ext or (name.startswith(stem + '.') and name.endswith(ext)):\n"
    "                    _remove_entry(os.path.join(parent, name))\n"
    "                    break\n"
)

_SHARED_ENV_AND_PGID_HELPER = f"""
import json, os, signal, subprocess, sys, time

_EVALUATOR_STRIPPED = frozenset({list(_EVALUATOR_STRIPPED_ENV)!r})
_EVALUATOR_PREFIXES = {tuple(_EVALUATOR_STRIPPED_PREFIXES)!r}
_SECRET_STRIPPED = frozenset({list(_SECRET_STRIPPED_ENV)!r})
_SECRET_PREFIXES = {tuple(_SECRET_STRIPPED_PREFIXES)!r}
_JUDGE_PROVIDER_EXACT = frozenset({list(_JUDGE_PROVIDER_ENV)!r}) | {{"OR_JUDGE_CMD"}}
_JUDGE_PROVIDER_PREFIXES = {tuple(_JUDGE_PROVIDER_PREFIXES)!r}
_LOADER_UNSET = frozenset({list(_LOADER_UNSET_ENV)!r})

def _kill_group(pgid):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return
        if sig == signal.SIGTERM:
            time.sleep(0.1)

def _ensure_isolated_dir(path):
    if os.path.islink(path):
        os.unlink(path)
    elif os.path.lexists(path) and not os.path.isdir(path):
        os.unlink(path)
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)

def _build_sanitized_env(env_subdir, *, profile="default", explicit_env=None, unset_loader=False):
    keep_exact = set()
    keep_prefixes = ()
    if profile == "verify":
        keep_prefixes = ("OR_VERIFIER_",)
    elif profile == "judge":
        keep_exact = set(_JUDGE_PROVIDER_EXACT)
        keep_prefixes = _JUDGE_PROVIDER_PREFIXES
    child_env = {{}}
    for k, v in os.environ.items():
        if unset_loader and k in _LOADER_UNSET:
            continue
        if k in keep_exact or (keep_prefixes and k.startswith(keep_prefixes)):
            child_env[k] = v
            continue
        if k in _SECRET_STRIPPED or k.startswith(_SECRET_PREFIXES):
            continue
        child_env[k] = v
    orbench_dir = os.path.join(os.getcwd(), ".orbench")
    _ensure_isolated_dir(orbench_dir)
    env_root = os.path.join(orbench_dir, env_subdir)
    _ensure_isolated_dir(env_root)
    home_dir = os.path.join(env_root, "home")
    tmp_dir = os.path.join(env_root, "tmp")
    xdg_config = os.path.join(env_root, "xdg-config")
    xdg_cache = os.path.join(env_root, "xdg-cache")
    for d in (home_dir, tmp_dir, xdg_config, xdg_cache):
        _ensure_isolated_dir(d)
    child_env["HOME"] = home_dir
    child_env["TMPDIR"] = tmp_dir
    child_env["XDG_CONFIG_HOME"] = xdg_config
    child_env["XDG_CACHE_HOME"] = xdg_cache
    for k, v in (explicit_env or {{}}).items():
        if isinstance(k, str) and isinstance(v, str):
            if k not in _EVALUATOR_STRIPPED and not k.startswith(_EVALUATOR_PREFIXES):
                child_env[k] = v
    return child_env
"""

# Security boundary note: _AGENT_PGID_WRAPPER places the agent in its own
# process group (start_new_session=True), strips host secrets, isolates
# HOME/TMPDIR/XDG_* per attempt, and emits a completion sentinel only after
# wait() and killpg() succeed cleanly. However, under the local sandbox a
# same-UID adversarial candidate can still call setsid() to leave the process
# group; true process/filesystem containment of untrusted adversarial
# candidates requires container / PID-namespace isolation.
_AGENT_PGID_WRAPPER = _SHARED_ENV_AND_PGID_HELPER + r"""
def _main():
    timeout_sentinel = sys.stdin.readline().strip()
    complete_sentinel = sys.stdin.readline().strip()
    explicit_raw = sys.stdin.readline().strip()
    explicit_env = json.loads(explicit_raw) if explicit_raw else {}
    timeout_s = float(sys.argv[1])
    cmd = sys.argv[2]
    err_fd = os.dup(2)
    child_env = _build_sanitized_env("env", profile="default", explicit_env=explicit_env, unset_loader=False)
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
        try:
            os.close(err_fd)
        except OSError:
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
            os.write(err_fd, f"\n{timeout_sentinel}\n".encode("utf-8"))
        os.close(err_fd)
        raise SystemExit(124)
    except BaseException:
        _kill_group(pgid)
        if proc.poll() is None:
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
        try:
            os.close(err_fd)
        except OSError:
            pass
        raise
    _kill_group(pgid)
    if proc.poll() is None:
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
    if complete_sentinel:
        os.write(err_fd, f"\n{complete_sentinel}\n".encode("utf-8"))
    os.close(err_fd)
    raise SystemExit(rc)

_main()
"""

_CHECK_PGID_WRAPPER = _SHARED_ENV_AND_PGID_HELPER + r"""
def _main():
    cfg = json.loads(sys.stdin.read())
    argv = cfg["argv"]
    child_stdin = cfg.get("child_stdin")
    timeout_s = float(cfg["timeout_s"])
    profile = cfg.get("profile", "default")
    timeout_sentinel = cfg["timeout_sentinel"]
    complete_sentinel = cfg["complete_sentinel"]
    err_fd = os.dup(2)
    child_env = _build_sanitized_env("check-env", profile=profile, unset_loader=True)
    child_env["PYTHONSAFEPATH"] = "1"
    child_env["PYTHONNOUSERSITE"] = "1"
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if child_stdin is not None else subprocess.DEVNULL,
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
        try:
            os.close(err_fd)
        except OSError:
            pass
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    try:
        if child_stdin is not None and proc.stdin is not None:
            try:
                proc.stdin.write(child_stdin.encode("utf-8"))
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_group(pgid)
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
        if timeout_sentinel:
            os.write(err_fd, f"\n{timeout_sentinel}\n".encode("utf-8"))
        os.close(err_fd)
        raise SystemExit(124)
    except BaseException:
        _kill_group(pgid)
        if proc.poll() is None:
            try:
                proc.wait(timeout=1)
            except Exception:
                pass
        try:
            os.close(err_fd)
        except OSError:
            pass
        raise
    _kill_group(pgid)
    if proc.poll() is None:
        try:
            proc.wait(timeout=1)
        except Exception:
            pass
    if complete_sentinel:
        os.write(err_fd, f"\n{complete_sentinel}\n".encode("utf-8"))
    os.close(err_fd)
    raise SystemExit(rc)

_main()
"""

_CONTAINER_REAPER_SCRIPT = r"""
import os, signal, sys, time

_KEEPALIVE_CMDLINES = (
    (b"tail", b"-f", b"/dev/null"),
    (b"sleep", b"infinity"),
)

def _read_stat(proc_root, pid):
    try:
        with open(os.path.join(proc_root, str(pid), "stat"), "rb") as f:
            raw = f.read(4096)
    except OSError:
        return None
    rparen = raw.rfind(b")")
    if rparen == -1:
        return None
    fields = raw[rparen + 1:].split()
    if len(fields) < 20:
        return None
    try:
        state = fields[0].decode("ascii", errors="replace")
        ppid = int(fields[1])
        starttime = int(fields[19])
    except ValueError:
        return None
    return state, ppid, starttime

def _read_cmdline(proc_root, pid):
    try:
        with open(os.path.join(proc_root, str(pid), "cmdline"), "rb") as f:
            raw = f.read(4096)
    except OSError:
        return ()
    if not raw:
        return ()
    if raw.endswith(b"\x00"):
        raw = raw[:-1]
    parts = raw.split(b"\x00")
    if not parts:
        return ()
    return (os.path.basename(parts[0]), *parts[1:])

def _ancestor_pids(proc_root, start_pid):
    seen = set()
    cur = start_pid
    while cur > 1 and cur not in seen:
        seen.add(cur)
        info = _read_stat(proc_root, cur)
        if info is None:
            break
        cur = info[1]
    return seen

def _reap(proc_root="/proc", *, my_pid=None, my_uid=None, kill_fn=os.kill, sleep_fn=time.sleep, max_rounds=20):
    if not os.path.isdir(proc_root):
        raise RuntimeError(f"procfs unavailable at {proc_root}")
    if my_pid is None:
        my_pid = os.getpid()
    if my_uid is None:
        my_uid = os.getuid()
    exempt = {1} | _ancestor_pids(proc_root, my_pid)
    entrypoint_candidates = []
    for name in os.listdir(proc_root):
        if not name.isdigit():
            continue
        pid = int(name)
        if pid in exempt:
            continue
        try:
            st = os.stat(os.path.join(proc_root, name))
        except OSError:
            continue
        if st.st_uid != my_uid:
            continue
        info = _read_stat(proc_root, pid)
        if info is None:
            continue
        state, ppid, starttime = info
        if state in ("Z", "X", "x") or ppid != 1:
            continue
        if _read_cmdline(proc_root, pid) in _KEEPALIVE_CMDLINES:
            entrypoint_candidates.append((starttime, pid))
    if entrypoint_candidates:
        entrypoint_candidates.sort()
        exempt.add(entrypoint_candidates[0][1])

    def _scan_targets():
        targets = []
        for name in os.listdir(proc_root):
            if not name.isdigit():
                continue
            pid = int(name)
            if pid in exempt:
                continue
            try:
                st = os.stat(os.path.join(proc_root, name))
            except OSError:
                continue
            if st.st_uid != my_uid:
                continue
            info = _read_stat(proc_root, pid)
            if info is None:
                continue
            state, _ppid, _starttime = info
            if state in ("Z", "X", "x"):
                continue
            targets.append(pid)
        return sorted(targets)

    for _ in range(max_rounds):
        targets = _scan_targets()
        if not targets:
            return 0
        for pid in targets:
            try:
                kill_fn(pid, signal.SIGSTOP)
            except (ProcessLookupError, PermissionError):
                pass
        for pid in targets:
            try:
                kill_fn(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        sleep_fn(0.05)

    survivors = _scan_targets()
    if survivors:
        sys.stderr.write(f"container reaper failed to terminate pids: {survivors}\n")
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(_reap(sys.argv[1] if len(sys.argv) > 1 else "/proc"))
"""

_CLEAN_STAGED_SPEC_SCRIPT = (
    "import os, shutil, sys\n"
    "root = sys.argv[1]\n"
    "if not root.startswith('/tmp/.orbench-spec-'):\n"
    "    raise SystemExit(2)\n"
    "def _on_err(func, path, exc):\n"
    "    for p in (os.path.dirname(path), path):\n"
    "        if p and not os.path.islink(p) and os.path.isdir(p):\n"
    "            try:\n"
    "                os.chmod(p, 0o700)\n"
    "            except OSError:\n"
    "                pass\n"
    "    func(path)\n"
    "if os.path.islink(root):\n"
    "    os.unlink(root)\n"
    "elif os.path.isdir(root):\n"
    "    shutil.rmtree(root, onexc=_on_err)\n"
    "elif os.path.lexists(root):\n"
    "    os.unlink(root)\n"
)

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
    installed_paths = tuple(p for p in sys.path if p and os.path.realpath(p) != cwd_real)
    pf = importlib.machinery.PathFinder

    class _StdlibFirst:
        @staticmethod
        def find_spec(fullname, path, target=None):
            if path is None:
                spec = pf.find_spec(fullname, installed_paths, target)
                if spec is not None:
                    return spec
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


def _require_supported_sandbox(spec: orc.Spec, sandbox_mode: str | None = None) -> str:
    mode = spec.sandbox if sandbox_mode is None else sandbox_mode
    if spec.sandbox == "docker":
        raise ValueError(f"{spec.path}: this runner supports only the local sandbox or hardened-docker profile")
    if spec.sandbox not in ("local", "hardened-docker"):
        raise ValueError(f"{spec.path}: unsupported spec sandbox {spec.sandbox!r}")
    resolve_sandbox(mode)
    if spec.sandbox == "hardened-docker" and mode != "hardened-docker":
        raise ValueError(
            f"{spec.path}: spec requires hardened-docker sandbox; refusing to downgrade to {mode!r}"
        )
    return mode


def _validate_spec(spec: orc.Spec, sandbox_mode: str | None = None) -> str:
    mode = _require_supported_sandbox(spec, sandbox_mode)
    if spec.milestones:
        raise NotImplementedError(f"{spec.path}: milestones are not supported by this runner")
    spec_path = spec.path.resolve()
    spec_dir = spec_path.parent
    workdir = spec.workdir.resolve()
    if not workdir.is_relative_to(spec_dir):
        raise ValueError(f"{spec.path}: workdir must stay within the spec directory ({spec_dir})")
    if any(c.withheld for c in spec.checks):
        checks_dir = (spec_dir / "checks").resolve()
        if spec_path.is_relative_to(workdir) or checks_dir.is_relative_to(workdir):
            raise ValueError(
                f"{spec.path}: workdir must not contain spec.toml or checks/ when withheld checks exist"
            )
    return mode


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


def _check_env_profile(parsed: tuple[str, str, str, list[str]] | None) -> str:
    """Grant verifier/judge env only when directly invoking the repo's tools/verify.py or tools/judge.py."""
    if parsed is None:
        return "default"
    _py, mode, target, _rest = parsed
    if mode != "script" or not os.path.isabs(target):
        return "default"
    try:
        target_path = Path(target)
        if target_path.is_symlink():
            return "default"
        resolved = target_path.resolve()
    except OSError:
        return "default"
    if resolved == (orc.REPO / "tools" / "verify.py").resolve():
        return "verify"
    if resolved == (orc.REPO / "tools" / "judge.py").resolve():
        return "judge"
    return "default"


async def _reap_container_processes(sb) -> None:
    res = await sb.exec(["python3", "-I", "-B", "-c", _CONTAINER_REAPER_SCRIPT], timeout=15)
    if res.returncode != 0:
        raise RuntimeError(f"Container process reaper failed: {res.stderr.strip()}")


async def _cleanup_staged_spec_dir(sb, staged_root: str) -> None:
    await sb.exec(["python3", "-I", "-B", "-c", _CLEAN_STAGED_SPEC_SCRIPT, staged_root], timeout=15)


async def _stage_spec_dir(sb, spec: orc.Spec) -> str:
    spec_dir = spec.path.parent
    if spec_dir.is_symlink():
        raise ValueError(f"Fixture symlinks are not supported: {spec_dir}")
    staged_root = f"/tmp/.orbench-spec-{secrets.token_hex(16)}"
    work_resolved = spec.workdir.resolve()
    spec_dir_resolved = spec_dir.resolve()

    def _collect(cur_dir: Path) -> list[tuple[str, bytes]]:
        items: list[tuple[str, bytes]] = []
        for child in sorted(cur_dir.iterdir(), key=lambda p: p.name):
            if child.name in {".git", "__pycache__"}:
                continue
            if child.is_symlink():
                rel = child.relative_to(spec_dir).as_posix()
                raise ValueError(f"Fixture symlinks are not supported: {rel}")
            child_resolved = child.resolve()
            if child_resolved == work_resolved and work_resolved != spec_dir_resolved:
                continue
            if child.is_file():
                data, _ = _read_regular_file(child)
                items.append((child.relative_to(spec_dir).as_posix(), data))
            elif child.is_dir():
                items.extend(_collect(child))
            else:
                rel = child.relative_to(spec_dir).as_posix()
                raise ValueError(f"Fixture entry must be a regular file or directory: {rel}")
        return items

    staged_files = _collect(spec_dir)
    try:
        for rel_posix, data in staged_files:
            await sb.write_file(f"{staged_root}/{rel_posix}", data)
    except BaseException:
        try:
            await _cleanup_staged_spec_dir(sb, staged_root)
        except Exception:
            pass
        raise
    return staged_root


async def _run_check(sb, check: orc.Check, spec: orc.Spec, *, sandbox_mode: str = "local") -> tuple[bool, str]:
    staged_spec_dir: str | None = None
    if sandbox_mode == "hardened-docker" and "{spec_dir}" in check.cmd:
        staged_spec_dir = await _stage_spec_dir(sb, spec)
    try:
        expanded = orc.expand(check.cmd, spec, spec_dir=staged_spec_dir)
        parsed = _parse_python_check(expanded)
        profile = _check_env_profile(parsed)
        timeout_sentinel = f"{_CHECK_TIMEOUT_MARKER}{secrets.token_hex(16)}"
        complete_sentinel = f"{_CHECK_WRAPPER_COMPLETE_MARKER}{secrets.token_hex(16)}"
        expected_marker: str | None = None
        if parsed is not None:
            py, mode, target, rest = parsed
            expected_marker = f"{_CHECK_MARKER}{secrets.token_hex(16)}"
            wrapper_py = py
            child_argv = [
                py, "-I", "-B", "--check-hash-based-pycs", "always",
                "-c", _PYTHON_CHECK_HARNESS, mode, target, *rest,
            ]
            child_stdin = expected_marker + "\n"
        else:
            wrapper_py = "python3"
            child_argv = ["bash", "-c", expanded]
            child_stdin = None
        wrapper_cfg = json.dumps(
            {
                "argv": child_argv,
                "child_stdin": child_stdin,
                "timeout_s": check.timeout_s,
                "profile": profile,
                "timeout_sentinel": timeout_sentinel,
                "complete_sentinel": complete_sentinel,
            },
            allow_nan=False,
        )
        outer_env = {
            "PYTHONSAFEPATH": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "BASH_ENV": "",
            "ENV": "",
            "PYTHONPATH": "",
            "PYTHONSTARTUP": "",
            "PYTHONINSPECT": "",
            "LD_PRELOAD": "",
            "DYLD_INSERT_LIBRARIES": "",
        }
        r = await sb.exec(
            [wrapper_py, "-I", "-B", "-c", _CHECK_PGID_WRAPPER],
            input=wrapper_cfg,
            timeout=check.timeout_s + 5,
            env=outer_env,
        )
        stderr_lines = r.stderr.splitlines()
        if timeout_sentinel in stderr_lines:
            raise TimeoutError("check timed out")
        wrapper_completed = complete_sentinel in stderr_lines
        clean_stderr = "\n".join(
            line for line in stderr_lines if line not in (timeout_sentinel, complete_sentinel)
        )
        if expected_marker is not None:
            stdout_lines = r.stdout.splitlines()
            harness_completed = expected_marker in stdout_lines
            clean_stdout = "\n".join(line for line in stdout_lines if line != expected_marker)
            completed = wrapper_completed and harness_completed
            passed = r.returncode == 0 and completed
            output = clean_stdout + clean_stderr
            if r.returncode == 0 and not completed:
                output = (output + "\ncheck exited before completion sentinel").strip()
            return passed, output
        passed = r.returncode == 0 and wrapper_completed
        output = r.stdout + clean_stderr
        if r.returncode == 0 and not wrapper_completed:
            output = (output + "\ncheck exited before completion sentinel").strip()
        return passed, output
    finally:
        if staged_spec_dir is not None:
            await _cleanup_staged_spec_dir(sb, staged_spec_dir)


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


def _is_hex64(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _HEX64_CHARS for ch in value)


def _raise_walk_error(exc: OSError) -> None:
    if isinstance(exc, PermissionError) or exc.errno in (errno.EACCES, errno.EPERM):
        raise ValueError(f"Refusing to deliver unreadable sandbox entry: {exc.filename}") from exc
    raise exc


def _make_tree_cleanable(root: Path) -> None:
    """Restore owner rwx on non-symlink directories so sandbox cleanup survives chmod 000."""
    try:
        st = os.lstat(root)
    except OSError:
        return
    if not stat.S_ISDIR(st.st_mode):
        return
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            st = os.lstat(cur)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        if (stat.S_IMODE(st.st_mode) & 0o700) != 0o700:
            try:
                os.chmod(cur, stat.S_IMODE(st.st_mode) | 0o700)
            except OSError:
                continue
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    try:
                        est = os.lstat(entry.path)
                    except OSError:
                        continue
                    if stat.S_ISDIR(est.st_mode):
                        stack.append(Path(entry.path))
        except OSError:
            continue


def _walk_sandbox_entries(
    src_root: Path,
    *,
    max_entries: int = _MAX_DELIVERY_ENTRIES,
) -> tuple[list[tuple[str, ...]], list[tuple[tuple[str, ...], str]]]:
    rel_dirs: list[tuple[str, ...]] = []
    rel_files: list[tuple[tuple[str, ...], str]] = []
    entries = 0
    for dirpath, dirs, files in os.walk(src_root, followlinks=False, onerror=_raise_walk_error):
        rel_dir = Path(dirpath).relative_to(src_root)
        dir_parts = () if rel_dir == Path(".") else rel_dir.parts
        if dir_parts:
            rel_dirs.append(dir_parts)
        kept_dirs = []
        for d in sorted(dirs):
            if d in _IGNORED_DELIVERY:
                continue
            entries += 1
            if entries > max_entries:
                raise ValueError(f"Refusing to deliver sandbox exceeding {max_entries} entries")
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
            entries += 1
            if entries > max_entries:
                raise ValueError(f"Refusing to deliver sandbox exceeding {max_entries} entries")
            full = Path(dirpath) / f
            if full.is_symlink():
                raise ValueError(f"Refusing to deliver symlink from sandbox: {full.relative_to(src_root)}")
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Refusing to deliver non-regular file from sandbox: {full.relative_to(src_root)}")
            if st.st_nlink != 1:
                raise ValueError(f"Refusing to deliver hardlinked file from sandbox: {full.relative_to(src_root)}")
            rel_files.append((dir_parts, f))
    return rel_dirs, rel_files


def _snapshot_sandbox(
    here: str,
    *,
    max_file_bytes: int = _MAX_DELIVERY_FILE_BYTES,
    max_total_bytes: int = _MAX_DELIVERY_TOTAL_BYTES,
    max_entries: int = _MAX_DELIVERY_ENTRIES,
) -> dict[str, tuple[int, str]]:
    src_root = Path(here)
    if src_root.is_symlink():
        raise ValueError(f"Refusing to deliver from symlinked sandbox root: {here}")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | nofollow
    read_flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
    try:
        src_root_fd = os.open(src_root, dir_flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"Refusing to deliver from symlinked or non-directory sandbox root: {here}") from exc
        if exc.errno in (errno.EACCES, errno.EPERM):
            raise ValueError(f"Refusing to deliver unreadable sandbox root: {here}") from exc
        raise
    try:
        _, rel_files = _walk_sandbox_entries(src_root, max_entries=max_entries)
        snapshot: dict[str, tuple[int, str]] = {}
        total_bytes = 0
        for dir_parts, filename in rel_files:
            rel_posix = "/".join((*dir_parts, filename))
            src_dir_fd = _open_dir_chain(src_root_fd, dir_parts, create=False, label="sandbox")
            src_fd = -1
            try:
                try:
                    src_fd = os.open(filename, read_flags, dir_fd=src_dir_fd)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise ValueError(f"Refusing to deliver symlink from sandbox: {rel_posix}") from exc
                    if exc.errno in (errno.EACCES, errno.EPERM):
                        raise ValueError(f"Refusing to deliver unreadable sandbox file: {rel_posix}") from exc
                    raise
                st = os.fstat(src_fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Refusing to deliver non-regular file from sandbox: {rel_posix}")
                if st.st_nlink != 1:
                    raise ValueError(f"Refusing to deliver hardlinked file from sandbox: {rel_posix}")
                if st.st_size > max_file_bytes:
                    raise ValueError(f"Refusing to deliver file exceeding {max_file_bytes} bytes: {rel_posix}")
                digest = hashlib.sha256()
                file_bytes = 0
                while True:
                    chunk = os.read(src_fd, 65536)
                    if not chunk:
                        break
                    file_bytes += len(chunk)
                    total_bytes += len(chunk)
                    if file_bytes > max_file_bytes:
                        raise ValueError(f"Refusing to deliver file exceeding {max_file_bytes} bytes: {rel_posix}")
                    if total_bytes > max_total_bytes:
                        raise ValueError(f"Refusing to deliver sandbox exceeding {max_total_bytes} total bytes")
                    digest.update(chunk)
                snapshot[rel_posix] = (file_bytes, digest.hexdigest())
            finally:
                if src_fd >= 0:
                    os.close(src_fd)
                os.close(src_dir_fd)
        return snapshot
    finally:
        os.close(src_root_fd)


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
                if exc.errno in (errno.EACCES, errno.EPERM):
                    raise ValueError(f"Refusing to deliver unreadable directory in {label}: {seg}") from exc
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
    max_entries: int = _MAX_DELIVERY_ENTRIES,
    expected_snapshot: dict[str, tuple[int, str]] | None = None,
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
    temp_write_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow

    try:
        src_root_fd = os.open(src_root, dir_flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ValueError(f"Refusing to deliver from symlinked or non-directory sandbox root: {here}") from exc
        if exc.errno in (errno.EACCES, errno.EPERM):
            raise ValueError(f"Refusing to deliver unreadable sandbox root: {here}") from exc
        raise

    dst_root_fd = -1
    staged: list[tuple[tuple[str, ...], str, str]] = []
    try:
        # Pre-validate the full sandbox tree before writing anything to dst_root.
        rel_dirs, rel_files = _walk_sandbox_entries(src_root, max_entries=max_entries)
        if expected_snapshot is not None:
            current_paths = {"/".join((*dir_parts, filename)) for dir_parts, filename in rel_files}
            if current_paths != set(expected_snapshot.keys()):
                raise ValueError("Refusing to deliver sandbox mutated after verification")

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
            rel_posix = "/".join((*dir_parts, filename))
            src_dir_fd = _open_dir_chain(src_root_fd, dir_parts, create=False, label="sandbox")
            dst_dir_fd = -1
            src_fd = -1
            dst_fd = -1
            tmp_name: str | None = None
            try:
                dst_dir_fd = _open_dir_chain(dst_root_fd, dir_parts, create=True, label="delivery target")
                try:
                    existing = os.lstat(filename, dir_fd=dst_dir_fd)
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    if stat.S_ISLNK(existing.st_mode):
                        raise ValueError(f"Refusing to overwrite symlink in delivery target: {rel_posix}")
                    if not stat.S_ISREG(existing.st_mode):
                        raise ValueError(f"Refusing to deliver to non-regular target file: {rel_posix}")
                try:
                    src_fd = os.open(filename, read_flags, dir_fd=src_dir_fd)
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise ValueError(f"Refusing to deliver symlink from sandbox: {rel_posix}") from exc
                    if exc.errno in (errno.EACCES, errno.EPERM):
                        raise ValueError(f"Refusing to deliver unreadable sandbox file: {rel_posix}") from exc
                    raise
                st = os.fstat(src_fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ValueError(f"Refusing to deliver non-regular file from sandbox: {rel_posix}")
                if st.st_nlink != 1:
                    raise ValueError(f"Refusing to deliver hardlinked file from sandbox: {rel_posix}")
                if st.st_size > max_file_bytes:
                    raise ValueError(f"Refusing to deliver file exceeding {max_file_bytes} bytes: {rel_posix}")
                safe_mode = (stat.S_IMODE(st.st_mode) & 0o755) | 0o600
                for _ in range(16):
                    candidate = f".orbench-deliver-{secrets.token_hex(8)}.tmp"
                    try:
                        dst_fd = os.open(candidate, temp_write_flags, 0o600, dir_fd=dst_dir_fd)
                        tmp_name = candidate
                        break
                    except FileExistsError:
                        continue
                if tmp_name is None or dst_fd < 0:
                    raise ValueError(f"Failed to allocate temporary delivery file for {rel_posix}")
                staged.append((dir_parts, tmp_name, filename))
                file_bytes = 0
                digest = hashlib.sha256()
                while True:
                    chunk = os.read(src_fd, 65536)
                    if not chunk:
                        break
                    file_bytes += len(chunk)
                    total_bytes += len(chunk)
                    if file_bytes > max_file_bytes:
                        raise ValueError(f"Refusing to deliver file exceeding {max_file_bytes} bytes: {rel_posix}")
                    if total_bytes > max_total_bytes:
                        raise ValueError(
                            f"Refusing to deliver sandbox exceeding {max_total_bytes} total bytes"
                        )
                    digest.update(chunk)
                    view = memoryview(chunk)
                    while view:
                        written = os.write(dst_fd, view)
                        view = view[written:]
                os.fchmod(dst_fd, safe_mode)
                if expected_snapshot is not None and (file_bytes, digest.hexdigest()) != expected_snapshot.get(rel_posix):
                    raise ValueError(f"Refusing to deliver sandbox mutated after verification: {rel_posix}")
            finally:
                if dst_fd >= 0:
                    os.close(dst_fd)
                if src_fd >= 0:
                    os.close(src_fd)
                if dst_dir_fd >= 0:
                    os.close(dst_dir_fd)
                os.close(src_dir_fd)

        if expected_snapshot is not None:
            after_copy = _snapshot_sandbox(
                here,
                max_file_bytes=max_file_bytes,
                max_total_bytes=max_total_bytes,
                max_entries=max_entries,
            )
            if after_copy != expected_snapshot:
                raise ValueError("Refusing to deliver sandbox mutated during delivery")

        # Atomically replace every staged temp file into place via dir_fd.
        committed = 0
        for dir_parts, tmp_name, filename in staged:
            dst_dir_fd = _open_dir_chain(dst_root_fd, dir_parts, create=False, label="delivery target")
            try:
                try:
                    existing = os.lstat(filename, dir_fd=dst_dir_fd)
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    if stat.S_ISLNK(existing.st_mode):
                        raise ValueError(f"Refusing to overwrite symlink in delivery target: {filename}")
                    if not stat.S_ISREG(existing.st_mode):
                        raise ValueError(f"Refusing to deliver to non-regular target file: {filename}")
                os.replace(tmp_name, filename, src_dir_fd=dst_dir_fd, dst_dir_fd=dst_dir_fd)
                committed += 1
            finally:
                os.close(dst_dir_fd)
        staged = staged[committed:]
    finally:
        if dst_root_fd >= 0:
            for dir_parts, tmp_name, _ in staged:
                try:
                    dfd = _open_dir_chain(dst_root_fd, dir_parts, create=False, label="delivery target")
                    try:
                        os.unlink(tmp_name, dir_fd=dfd)
                    finally:
                        os.close(dfd)
                except OSError:
                    pass
            os.close(dst_root_fd)
        os.close(src_root_fd)


def _spec_of(state: TaskState, spec: orc.Spec | None) -> orc.Spec:
    """A single-task eval passes its spec in; a suite keeps each sample's spec path in metadata."""
    return spec or orc.load_spec(state.metadata["spec"])


@solver
def shell_agent(agent: orc.Agent, spec: orc.Spec | None, tier: str):
    async def solve(state: TaskState, generate: Generate) -> TaskState:
        spec_ = _spec_of(state, spec)
        sandbox_mode = state.metadata.get("sandbox")
        _validate_spec(spec_, sandbox_mode=sandbox_mode)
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
        complete_sentinel = f"{_AGENT_COMPLETE_MARKER}{secrets.token_hex(16)}"
        explicit_env = dict(getattr(agent, "env", None) or {})
        wrapper_input = (
            f"{timeout_sentinel}\n{complete_sentinel}\n"
            f"{json.dumps(explicit_env, allow_nan=False)}\n"
        )
        try:
            res = await sb.exec(
                ["python3", "-I", "-c", _AGENT_PGID_WRAPPER, str(timeout_s), cmd],
                input=wrapper_input,
                timeout=timeout_s + 5,
                env={"ORBENCH_IN_AGENT": "1"},
            )
        except TimeoutError:  # an agent deadline miss is a scored outcome, not an aborted sample
            state.metadata["agent_status"] = "timeout"
            state.metadata["agent_exit"] = None
            state.metadata["agent_output"] = ""
            return state
        stderr_lines = res.stderr.splitlines()
        if timeout_sentinel in stderr_lines:
            state.metadata["agent_status"] = "timeout"
            state.metadata["agent_exit"] = None
            state.metadata["agent_output"] = ""
            return state
        clean_stderr = "\n".join(
            line for line in stderr_lines if line not in (timeout_sentinel, complete_sentinel)
        )
        if complete_sentinel not in stderr_lines:
            state.metadata["agent_status"] = "agent_error"
            state.metadata["agent_exit"] = res.returncode
            state.metadata["agent_output"] = (res.stdout + clean_stderr)[-4000:]
            return state
        state.metadata["agent_status"] = "completed"
        state.metadata["agent_exit"] = res.returncode
        state.metadata["agent_output"] = (res.stdout + clean_stderr)[-4000:]
        return state

    return solve


@scorer(metrics=[accuracy()])
def spec_checks(spec: orc.Spec | None, deliver_to: str | None):
    async def score(state: TaskState, target: Target) -> Score:
        spec_ = _spec_of(state, spec)
        sandbox_mode = _validate_spec(spec_, sandbox_mode=state.metadata.get("sandbox"))
        if deliver_to and sandbox_mode != "local":
            raise NotImplementedError("deliver_to is not supported with hardened-docker sandbox")
        if task_identity(spec_) != state.metadata["fixture_sha256"]:
            raise ValueError("Task fixture changed before verification")
        if state.metadata.get("agent_status") == "timeout":  # no checks, no delivery for a timed-out attempt
            return Score(
                value=INCORRECT,
                explanation="agent timed out",
                metadata={"verdict": "fail", "reason": "agent_timeout", "checks": []},
            )
        if state.metadata.get("agent_status") == "agent_error":  # wrapper terminated without completion sentinel
            return Score(
                value=INCORRECT,
                explanation="agent wrapper terminated abnormally",
                metadata={"verdict": "fail", "reason": "agent_error", "checks": []},
            )
        sb = sandbox()
        here = ""
        try:
            here = (await sb.exec(["pwd"])).stdout.strip()
        except Exception:
            here = ""
        results = []
        pre_snapshot: dict[str, tuple[int, str]] | None = None
        pre_snapshot_err: str | None = None
        try:
            if deliver_to and here:
                if spec_.protect:
                    await _restore_protected(sb, spec_)
                try:
                    pre_snapshot = _snapshot_sandbox(here)
                except (ValueError, PermissionError, OSError) as exc:
                    pre_snapshot_err = str(exc)
            for c in spec_.checks:  # stop at the first failed check
                if sandbox_mode == "hardened-docker":
                    await _reap_container_processes(sb)
                if spec_.protect:
                    await _restore_protected(sb, spec_)
                try:
                    passed_check, output = await _run_check(sb, c, spec_, sandbox_mode=sandbox_mode)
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
                if not here:
                    here = (await sb.exec(["pwd"])).stdout.strip()
                try:
                    if pre_snapshot_err is not None:
                        raise ValueError(pre_snapshot_err)
                    post_snapshot = _snapshot_sandbox(here)
                    if pre_snapshot is not None and post_snapshot != pre_snapshot:
                        raise ValueError("Refusing to deliver sandbox mutated during verification")
                    _deliver_sandbox(here, deliver_to, expected_snapshot=post_snapshot)
                except (ValueError, PermissionError, OSError) as exc:
                    return Score(
                        value=INCORRECT,
                        explanation=f"delivery failed: {exc}",
                        metadata={"verdict": "fail", "reason": "delivery_failed", "checks": results},
                    )
            failed = next((x["name"] for x in results if not x["passed"]), None)
            return Score(
                value=CORRECT if passed else INCORRECT,
                explanation="all checks passed" if passed else f"failed: {failed}",
                metadata={"verdict": "pass" if passed else "fail", "checks": results},
            )
        finally:
            if here and sandbox_mode == "local":
                _make_tree_cleanable(Path(here))

    return score


def build_task(
    spec: orc.Spec,
    agent: orc.Agent,
    tier: str = "standard",
    deliver_to: str | None = None,
    sandbox: str | None = None,
) -> Task:
    mode = _validate_spec(spec, sandbox_mode=sandbox)
    if deliver_to and mode != "local":
        raise NotImplementedError("deliver_to is not supported with hardened-docker sandbox")
    return Task(
        name=f"outcome-{agent.name}",
        dataset=[Sample(id=spec.digest, input=orc.prompt_for(spec), files=_files(spec.workdir),
                        metadata=experiment_metadata(spec, agent, tier, sandbox_mode=mode))],
        solver=shell_agent(agent, spec, tier),
        scorer=spec_checks(spec, deliver_to),
        sandbox=resolve_sandbox(mode),
    )


@task
def suite(
    tasks: str,
    agent: str,
    tier: str = "standard",
    manifest: str = "",
    split: str = "",
    qualification: str = "",
    sandbox: str = "local",
) -> Task:
    """Every spec.toml under `tasks` as one eval: one sample per task, scored by its own checks.

        inspect eval orbench_eval.py@suite -T tasks=tasks/humaneval -T agent=claude-haiku --model mockllm/model
    """
    resolved_sandbox = resolve_sandbox(sandbox)
    root = Path(tasks).resolve()
    assigned = {}
    if manifest or split or qualification:
        from tools.corpus_manifest import manifest as build_manifest
        if not manifest or split not in {"dev", "validation", "test"}:
            raise ValueError("Specify both manifest and split (dev, validation, test)")
        frozen = _strict_json_loads(_read_regular_file(Path(manifest))[0])
        if not isinstance(frozen, dict) or "seed" not in frozen or "tasks" not in frozen:
            raise ValueError("Invalid corpus manifest JSON")
        if type(frozen["seed"]) is not int:
            raise ValueError("Corpus manifest seed must be an integer")
        if not isinstance(frozen["tasks"], list):
            raise ValueError("Corpus manifest tasks must be a list")
        if frozen != build_manifest(root, frozen["seed"]):
            raise ValueError("Corpus manifest drift; review fixtures and split before running")
        for row in frozen["tasks"]:
            if (not isinstance(row, dict) or not _is_hex64(row.get("group_sha256"))
                    or not _is_hex64(row.get("fixture_sha256"))):
                raise ValueError("Invalid task digest in corpus manifest")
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
        _validate_spec(s, sandbox_mode=sandbox)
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
                              metadata={"spec": str(p), **experiment_metadata(s, ag, tier, sandbox_mode=sandbox), **extra}))
    return Task(name=f"suite-{Path(tasks).name}-{ag.name}", dataset=samples,
                solver=shell_agent(ag, None, tier), scorer=spec_checks(None, None), sandbox=resolved_sandbox)


@task
def outcome(
    spec: str,
    agent: str,
    tier: str = "standard",
    deliver_to: str | None = None,
    sandbox: str = "local",
) -> Task:
    """Run one agent on one task as an Inspect eval."""
    resolve_sandbox(sandbox)
    s = orc.load_spec(spec)
    _validate_spec(s, sandbox_mode=sandbox)
    ag = next((a for a in orc.load_agents() if a.name == agent), None)
    if ag is None:
        raise ValueError(f"no agent named {agent!r} in {orc.HOME / 'agents.toml'}")
    return build_task(s, ag, tier, deliver_to, sandbox=sandbox)
