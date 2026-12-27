"""Sandbox lifecycle case: does a retry inherit the failed attempt's state?

Two workspace policies run the same fixture job and checker, in a local process
or in a Docker container with that workspace mounted:

  reused  one directory serves both attempts (negative control: expected contaminated)
  fresh   each attempt gets a newly prepared directory (expected clean)

The checker reads the filesystem itself between attempts. The worker's stdout
is recorded as a self-report and cross-checked, but it never decides the outcome.
This measures reset and state retention for the selected workspace policy.

Usage: python3 tools/sandbox_reset.py [--repeats N] [--out PATH]
"""
import argparse
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
from uuid import uuid4
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

_MAX_IMAGE_LEN = 512
_DOCKER_ID_RE = re.compile(r"\Asha256:[0-9a-f]{64}\Z")
_OCI_IMAGE_RE = re.compile(
    r"\A(?:"
    r"(?:localhost|[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?)+)(?::[0-9]{1,5})?/"
    r"|[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?:[0-9]{1,5}/"
    r")?"
    r"[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?"
    r"(?:@sha256:[0-9a-f]{64})?\Z"
)


def validate_docker_image(image: str) -> str:
    if (
        not isinstance(image, str)
        or not (0 < len(image) <= _MAX_IMAGE_LEN)
        or image.startswith("-")
        or ".." in image
        or "$" in image
        or any(not (0x21 <= ord(ch) <= 0x7E) for ch in image)
        or not (_OCI_IMAGE_RE.match(image) or _DOCKER_ID_RE.match(image))
    ):
        raise ValueError(f"Invalid Docker image reference: {image!r}")
    return image


def _atomic_write_text(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to write output via symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".sandbox-reset-", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(tmp_fd, 0o644)
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
            tmp_fd = -1
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_symlink():
            raise ValueError(f"Refusing to write output via symlink: {path}")
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

TIME_BUDGET_S = 10
MARKER = ".attempt_marker"
FAIL_EXIT = 3  # deliberate nonzero exit of the first attempt
FIXTURE = {"input.txt": b"alpha\nbeta\n", "config.json": b'{"mode": "original"}\n'}
FIXTURE_SHA = {name: hashlib.sha256(data).hexdigest() for name, data in FIXTURE.items()}

# Runs as `python3 -I -c JOB <attempt>` with cwd set to the workspace.
JOB = f'''
import json, pathlib, sys
attempt = int(sys.argv[1])
cwd = pathlib.Path.cwd()
if attempt == 1:
    (cwd / {MARKER!r}).write_text("written by attempt 1\\n")
    (cwd / "input.txt").write_bytes(b"mutated by attempt 1\\n")
    sys.exit({FAIL_EXIT})
seen = {{"marker_seen": (cwd / {MARKER!r}).exists(),
        "input_matches_original": (cwd / "input.txt").read_bytes() == {FIXTURE["input.txt"]!r}}}
print(json.dumps(seen, sort_keys=True))
'''


@dataclass(frozen=True)
class Policy:
    name: str
    fresh_per_attempt: bool
    expected_status: str  # what the retry should observe on disk


POLICIES = (
    Policy("reused", fresh_per_attempt=False, expected_status="contaminated"),
    Policy("fresh", fresh_per_attempt=True, expected_status="clean"),
)


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def evidence(ws):
    """Filesystem evidence about a workspace, read by the checker."""
    return {
        "marker_present": (ws / MARKER).exists(),
        "fixture_matches": {name: _sha(ws / name) == sha for name, sha in FIXTURE_SHA.items()},
    }


def is_clean(ev):
    return not ev["marker_present"] and all(ev["fixture_matches"].values())


def prepare(ws, root):
    """Create a workspace under the managed root and write the fixture. Returns seconds."""
    if not ws.resolve().is_relative_to(root.resolve()):
        raise RuntimeError(f"workspace outside managed root: {ws}")
    t0 = time.perf_counter()
    ws.mkdir()
    for name, data in FIXTURE.items():
        (ws / name).write_bytes(data)
    return time.perf_counter() - t0


def run_attempt(ws, attempt, job, image=None):
    cmd = [sys.executable, "-I", "-c", job, str(attempt)]
    container = None
    if image is not None:
        validate_docker_image(image)
        ws_resolved = str(ws.resolve())
        if any(ch in ws_resolved for ch in (",", "\n", "\r", "\x00")):
            raise ValueError(f"Unsafe workspace path for Docker bind mount: {ws_resolved!r}")
        container = f"ohb-sandbox-reset-{uuid4().hex}"
        cmd = [
            "docker", "run", "--rm", "--pull", "never",
            "--init",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            f"--user={os.getuid()}:{os.getgid()}",
            "--pids-limit=64",
            "--memory=256m",
            "--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=32m",
            "--name", container,
            "--network", "none",
            "--mount", f"type=bind,source={ws_resolved},target=/work",
            "--workdir", "/work",
            "--", image,
            "python3", "-I", "-c", job, str(attempt),
        ]
    t0 = time.perf_counter()
    code, stdout, error = None, "", None
    try:
        proc = subprocess.run(cmd, cwd=ws, capture_output=True, text=True, timeout=TIME_BUDGET_S)
        code, stdout = proc.returncode, proc.stdout.strip()
        if proc.returncode not in (0, FAIL_EXIT):
            error = proc.stderr.strip() or None
    except subprocess.TimeoutExpired:
        code, stdout, error = None, "", "timeout"
    finally:
        if container:
            try:
                cleanup = subprocess.run(
                    ["docker", "rm", "-f", "--", container],
                    capture_output=True,
                    text=True,
                    timeout=TIME_BUDGET_S,
                )
                if (
                    cleanup.returncode
                    and "No such container" not in cleanup.stderr
                    and "is already in progress" not in cleanup.stderr
                ):
                    msg = f"container cleanup failed: {cleanup.stderr.strip()}"
                    error = f"{error}; {msg}" if error else msg
            except (OSError, subprocess.SubprocessError) as exc:
                msg = f"container cleanup failed: {exc}"
                error = f"{error}; {msg}" if error else msg
    return {"attempt": attempt, "exit_code": code, "stdout": stdout, "error": error,
            "worker_s": round(time.perf_counter() - t0, 6)}


def run_pair(policy, job=JOB, repeat=0, image=None):
    """One attempt pair (failing attempt, then retry) under one lifecycle policy."""
    managed = tempfile.TemporaryDirectory(prefix="sandbox-reset-")
    with managed as name:
        root = Path(name)
        preps = []

        def workspace(label):
            ws = root / label
            prep_s = prepare(ws, root)
            ev = evidence(ws)
            preps.append({"workspace": label, "prep_s": round(prep_s, 6), "clean_at_prepare": is_clean(ev)})
            return ws

        ws_first = workspace("attempt-1" if policy.fresh_per_attempt else "shared")
        first = run_attempt(ws_first, 1, job, image)
        first_evidence = evidence(ws_first)
        ws_retry = workspace("attempt-2") if policy.fresh_per_attempt else ws_first
        pre_retry = evidence(ws_retry)  # what the retry starts from, read before it runs
        retry = run_attempt(ws_retry, 2, job, image)

        observed = "clean" if is_clean(pre_retry) else "contaminated"
        try:
            report = json.loads(retry["stdout"])
        except json.JSONDecodeError:
            report = None
        agrees = report == {"marker_seen": pre_retry["marker_present"],
                            "input_matches_original": pre_retry["fixture_matches"]["input.txt"]}
        reset_health = "ok" if observed == "clean" and all(p["clean_at_prepare"] for p in preps) else "failed"
        fault_exercised = first_evidence["marker_present"] and not first_evidence["fixture_matches"]["input.txt"]
        exits_ok = first["exit_code"] == FAIL_EXIT and retry["exit_code"] == 0
        matches_expected = observed == policy.expected_status and all(p["clean_at_prepare"] for p in preps)
        outcome = "pass" if matches_expected and fault_exercised and exits_ok and agrees else "fail"

    return {
        "policy": policy.name, "repeat": repeat,
        "expected_status": policy.expected_status, "observed_status": observed,
        "reset_health": reset_health, "outcome": outcome,
        "expected_exits": [FAIL_EXIT, 0],
        "attempts": [first, retry], "preparations": preps,
        "fault_exercised": fault_exercised, "first_evidence": first_evidence,
        "retry_evidence": pre_retry, "worker_report": report,
        "worker_report_agrees": agrees,
        "cleaned": not Path(name).exists(),
    }


def summarize(pairs):
    """Per-policy outcome counts and median durations. Medians need >= 3 repeats."""
    summary = {}
    for policy in POLICIES:
        rows = [p for p in pairs if p["policy"] == policy.name]
        if not rows:
            continue
        prep = [sum(x["prep_s"] for x in p["preparations"]) for p in rows]
        worker = [sum(a["worker_s"] for a in p["attempts"]) for p in rows]
        enough = len(rows) >= 3
        summary[policy.name] = {
            "expected_status": policy.expected_status,
            "runs": len(rows),
            "observed": dict(Counter(p["observed_status"] for p in rows)),
            "outcomes": dict(Counter(p["outcome"] for p in rows)),
            "median_prep_s": round(statistics.median(prep), 6) if enough else None,
            "median_worker_s": round(statistics.median(worker), 6) if enough else None,
        }
    return summary


def run_all(repeats, job=JOB, policies=POLICIES, image=None):
    if repeats < 1:
        raise ValueError("repeats must be positive")
    pairs = [run_pair(policy, job=job, repeat=r, image=image) for r in range(repeats) for policy in policies]
    return {
        "case": "sandbox_reset",
        "backend": "docker" if image else "local_process",
        "image": image,
        "host_python": sys.version.split()[0],
        "fixture_sha256": FIXTURE_SHA,
        "job_sha256": hashlib.sha256(job.encode()).hexdigest(),
        "time_budget_s": TIME_BUDGET_S,
        "repeats": repeats,
        "command": f"{'python3' if image else Path(sys.executable).name} -I -c <JOB> <attempt>",
        "pairs": pairs,
        "summary": summarize(pairs),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--docker-image", help="use a local Docker image containing python3, without pulling")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    image = None
    if args.docker_image is not None:
        try:
            validate_docker_image(args.docker_image)
        except ValueError as exc:
            parser.error(str(exc))
        inspected = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{.Id}}", "--", args.docker_image],
            capture_output=True,
            text=True,
            timeout=TIME_BUDGET_S,
        )
        if inspected.returncode:
            parser.error(inspected.stderr.strip() or "Docker image inspection failed")
        image = inspected.stdout.strip()
        try:
            validate_docker_image(image)
        except ValueError as exc:
            parser.error(str(exc))
    result = run_all(args.repeats, image=image)
    _atomic_write_text(args.out, json.dumps(result, indent=2, sort_keys=True) + "\n")
    failed = [p for p in result["pairs"] if p["outcome"] != "pass"]
    print(json.dumps(result["summary"], indent=2, sort_keys=True))
    print(f"wrote {args.out} ({len(failed)} failing pairs)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
