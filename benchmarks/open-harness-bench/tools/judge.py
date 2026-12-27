#!/usr/bin/env python3
"""A judged check: a model scores files against a rubric. Exit 0 = pass, 1 = fail, 2 = no verdict.

    python3 tools/judge.py --rubric "Every claim cites a source that supports it" report.md

The judge command reads the prompt on stdin and must print JSON {"pass": bool, "reason": str}.
Default: Claude Haiku with no tools and no MCP servers, executed in an isolated temp directory.
Override with OR_JUDGE_CMD, ideally a model from a different family than the agent that did the work.
"""
import argparse
import errno
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading

DEFAULT = (
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 claude -p --model haiku "
    "--tools \"\" --disable-slash-commands --strict-mcp-config "
    "--mcp-config '{\"mcpServers\":{}}' "
    "--setting-sources local --no-session-persistence --permission-mode dontAsk"
)
MAX = 60_000
MAX_TOTAL = 200_000
MAX_OUTPUT = 1_000_000
_STRIPPED_ENV_EXACT = frozenset({
    "OR_VERIFIER_TOKEN",
    "OR_VERIFIER_ALLOW_LOCALHOST_HTTP",
    "OR_NOTIFY_CMD",
})
_STRIPPED_ENV_PREFIXES = ("OR_VERIFIER_", "OR_NOTIFY_")


def _split_workspace_relpath(path: str) -> list[str]:
    if not isinstance(path, str) or not path or "\x00" in path:
        raise ValueError("invalid artifact path")
    if os.path.isabs(path) or path.startswith("/") or (os.altsep and path.startswith(os.altsep)):
        raise ValueError(f"absolute artifact path is not allowed: {path}")
    if path.endswith("/") or (os.altsep and path.endswith(os.altsep)):
        raise ValueError(f"artifact path must name a regular file: {path}")
    raw_parts = path.replace(os.altsep, "/").split("/") if os.altsep else path.split("/")
    if any(part == ".." for part in raw_parts):
        raise ValueError(f"parent traversal is not allowed in artifact path: {path}")
    parts = [part for part in raw_parts if part not in ("", ".")]
    if not parts:
        raise ValueError(f"artifact path must name a regular file: {path}")
    return parts


def read_regular_text(path: str, max_bytes: int = MAX) -> str:
    parts = _split_workspace_relpath(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | nofollow
    file_flags = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
    cur_fd = os.open(".", dir_flags)
    fd = -1
    try:
        for seg in parts[:-1]:
            next_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            old_fd = cur_fd
            cur_fd = next_fd
            os.close(old_fd)
        fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
    finally:
        os.close(cur_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", path)
        if st.st_nlink != 1:
            raise ValueError(f"refusing hardlinked artifact: {path}")
        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"artifact exceeds {max_bytes} bytes: {path}")
        return b"".join(chunks).decode("utf-8", errors="replace")
    finally:
        os.close(fd)


def _reject_json_constant(token: str):
    raise ValueError(f"non-standard JSON constant: {token}")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key!r}")
        obj[key] = value
    return obj


def parse_verdict(stdout: str) -> dict | None:
    stripped = stdout.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        parsed = json.loads(
            stripped,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(parsed, dict) and type(parsed.get("pass")) is bool:
        return parsed
    return None


def _kill_process_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        if sig == signal.SIGTERM:
            try:
                proc.wait(timeout=0.5)
                break
            except subprocess.TimeoutExpired:
                pass
    if proc.poll() is None:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def _run_judge_command(
    cmd: str,
    prompt: str,
    cwd: str,
    *,
    timeout: int = 300,
    max_output_bytes: int | None = None,
) -> tuple[int | None, str, bool]:
    """Run judge command in its own process group with sanitized env and bounded output."""
    limit = MAX_OUTPUT if max_output_bytes is None else max_output_bytes
    child_env = {
        k: v for k, v in os.environ.items()
        if k not in _STRIPPED_ENV_EXACT and not k.startswith(_STRIPPED_ENV_PREFIXES)
    }
    proc = subprocess.Popen(
        ["bash", "-c", cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=child_env,
        start_new_session=True,
    )
    stdout_chunks: list[bytes] = []
    overflow = {"stdout": False, "stderr": False}

    def _write_stdin():
        try:
            if proc.stdin is not None:
                proc.stdin.write(prompt.encode("utf-8"))
                proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

    def _read_bounded(stream, sink: list[bytes] | None, key: str):
        total = 0
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    overflow[key] = True
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    break
                if sink is not None:
                    sink.append(chunk)
        except OSError:
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    writer = threading.Thread(target=_write_stdin, daemon=True)
    out_reader = threading.Thread(target=_read_bounded, args=(proc.stdout, stdout_chunks, "stdout"), daemon=True)
    err_reader = threading.Thread(target=_read_bounded, args=(proc.stderr, None, "stderr"), daemon=True)
    writer.start()
    out_reader.start()
    err_reader.start()
    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_group(proc)
    finally:
        _kill_process_group(proc)
        writer.join(timeout=2)
        out_reader.join(timeout=2)
        err_reader.join(timeout=2)
    if out_reader.is_alive() or err_reader.is_alive():
        return None, "", False
    if timed_out:
        return None, "", False
    if overflow["stdout"] or overflow["stderr"]:
        return proc.returncode, "", True
    return proc.returncode, b"".join(stdout_chunks).decode("utf-8", errors="replace"), False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rubric", required=True)
    ap.add_argument("files", nargs="+")
    a = ap.parse_args(argv)
    parts = []
    total_bytes = 0
    for f in a.files:
        remaining = MAX_TOTAL - total_bytes
        if remaining < 0:
            print(f"judge: refusing oversized total artifact input exceeding {MAX_TOTAL} bytes")
            return 1
        try:
            text = read_regular_text(f, min(MAX, remaining))
        except FileNotFoundError:
            print(f"judge: missing file {f}")
            return 1
        except (OSError, ValueError):
            print(f"judge: refusing unreadable, oversized, or non-regular file {f}")
            return 1
        total_bytes += len(text.encode("utf-8"))
        if total_bytes > MAX_TOTAL:
            print(f"judge: refusing oversized total artifact input exceeding {MAX_TOTAL} bytes")
            return 1
        parts.append(f"--- {f} ---\n{text}")
    prompt = (
        "You are a strict reviewer. Decide whether the work below meets the rubric. "
        "Judge only what is in the files.\n\n"
        f"Rubric: {a.rubric}\n\n" + "\n\n".join(parts) +
        '\n\nReply with only one line of JSON: {"pass": true or false, "reason": "one sentence"}'
    )
    with tempfile.TemporaryDirectory(prefix="ohb-judge-") as clean_cwd:
        rc, stdout, overflowed = _run_judge_command(
            os.environ.get("OR_JUDGE_CMD", DEFAULT),
            prompt,
            clean_cwd,
        )
    if rc is None:
        print("judge: no verdict (timeout)")
        return 2
    if overflowed:
        print("judge: no verdict (output too large)")
        return 2
    if rc != 0:
        print(f"judge: no verdict (exit {rc})")
        return 2
    v = parse_verdict(stdout)
    if v is None:
        print(f"judge: no verdict (exit {rc})")
        return 2
    print(f"judge: {'pass' if v['pass'] else 'fail'}: {v.get('reason', '')}")
    return 0 if v["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
