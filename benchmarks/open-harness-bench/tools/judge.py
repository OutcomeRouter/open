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
import re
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


def read_regular_text(path: str, max_bytes: int = MAX) -> str:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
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
        return b"".join(chunks)[:max_bytes].decode("utf-8", errors="replace")
    finally:
        os.close(fd)


def parse_verdict(stdout: str) -> dict | None:
    stripped = stdout.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, dict) and type(parsed.get("pass")) is bool:
                return parsed
        except json.JSONDecodeError:
            pass
    found = re.findall(r"\{[^{}]*\"pass\"[^{}]*\}", stdout)
    if not found:
        return None
    try:
        parsed = json.loads(found[-1])
    except json.JSONDecodeError:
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
        except OSError:
            print(f"judge: refusing unreadable or non-regular file {f}")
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
