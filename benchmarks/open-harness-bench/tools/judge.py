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
import stat
import subprocess
import sys
import tempfile

DEFAULT = (
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 claude -p --model haiku "
    "--tools \"\" --disable-slash-commands --strict-mcp-config "
    "--mcp-config '{\"mcpServers\":{}}'"
)
MAX = 60_000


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


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rubric", required=True)
    ap.add_argument("files", nargs="+")
    a = ap.parse_args(argv)
    parts = []
    for f in a.files:
        try:
            text = read_regular_text(f, MAX)
        except FileNotFoundError:
            print(f"judge: missing file {f}")
            return 1
        except (OSError, ValueError):
            print(f"judge: refusing unreadable, oversized, or non-regular file {f}")
            return 1
        parts.append(f"--- {f} ---\n{text}")
    prompt = (
        "You are a strict reviewer. Decide whether the work below meets the rubric. "
        "Judge only what is in the files.\n\n"
        f"Rubric: {a.rubric}\n\n" + "\n\n".join(parts) +
        '\n\nReply with only one line of JSON: {"pass": true or false, "reason": "one sentence"}'
    )
    with tempfile.TemporaryDirectory(prefix="ohb-judge-") as clean_cwd:
        try:
            r = subprocess.run(
                ["bash", "-c", os.environ.get("OR_JUDGE_CMD", DEFAULT)],
                input=prompt,
                capture_output=True,
                text=True,
                timeout=300,
                cwd=clean_cwd,
            )
        except subprocess.TimeoutExpired:
            print("judge: no verdict (timeout)")
            return 2
    if r.returncode != 0:
        print(f"judge: no verdict (exit {r.returncode})")
        return 2
    v = parse_verdict(r.stdout)
    if v is None:
        print(f"judge: no verdict (exit {r.returncode})")
        return 2
    print(f"judge: {'pass' if v['pass'] else 'fail'}: {v.get('reason', '')}")
    return 0 if v["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
