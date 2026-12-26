"""Wave 2 hardening regression tests covering every Wave 2 fix."""
from __future__ import annotations

import asyncio
import copy
import json
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "experiments" / "exchange_rl"))

from inspect_ai.scorer import CORRECT, INCORRECT  # noqa: E402

import orbench.core as orc  # noqa: E402
from orbench.harness_layers import LayerError, _read_artifact, resolve_layers  # noqa: E402
import orbench.provenance as prov  # noqa: E402
import orbench_eval as oe  # noqa: E402
from tools import compare, corpus_manifest, import_inspect, judge, qualify_corpus, verify  # noqa: E402
import prefix_interaction_probe  # noqa: E402
import upgrade_repair  # noqa: E402
from verify_upgrade_trace import verify_trace  # noqa: E402

from test_compare import arm  # noqa: E402
from test_security_hardening import LocalDirSandbox  # noqa: E402
from test_verify_upgrade_trace import CASE, driven_row  # noqa: E402


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class Wave2VerifyHardening(unittest.TestCase):
    def test_ssrf_blocks_cgnat_ipv6_mapped_6to4_teredo_nat64(self):
        disallowed = (
            "https://100.64.0.1/verify",
            "https://100.100.100.200/latest/meta-data",
            "https://198.18.0.1/verify",
            "https://192.0.2.1/verify",
            "https://[::ffff:100.64.0.1]/verify",
            "https://[::ffff:100.100.100.200]/verify",
            "https://[2002:6440:0001::1]/verify",
            "https://[2002:7f00:0001::1]/verify",
            "https://[2001:0000:4136:e378:8000:63bf:3fff:fdd2]/verify",
            "https://[64:ff9b::169.254.169.254]/verify",
            "https://[64:ff9b::100.64.0.1]/verify",
        )
        for url in disallowed:
            with self.subTest(url=url), self.assertRaises(ValueError):
                verify.validate_url(url)

        # Public IPv6 literal is accepted
        url = "https://[2606:2800:220:1:248:1893:25c8:1946]/verify"
        self.assertEqual(
            verify.validate_url(url),
            (url, ("2606:2800:220:1:248:1893:25c8:1946",)),
        )

    def test_pinned_dns_eliminates_rebinding_toctou_and_preserves_host_header(self):
        seen_hosts: list[str | None] = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                seen_hosts.append(self.headers.get("Host"))
                body = json.dumps({"pass": True, "evidence": "pinned"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        real_getaddrinfo = socket.getaddrinfo
        dns_lookups = []

        def rebinding_getaddrinfo(host, p, family=0, type=0, proto=0, flags=0):
            if flags & socket.AI_NUMERICHOST:
                return real_getaddrinfo(host, p, family, type, proto, flags)
            dns_lookups.append(host)
            if len(dns_lookups) == 1:
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", int(p)))]
            # Second DNS lookup would rebind to metadata IP!
            raise AssertionError("DNS re-resolution attempted during connect (TOCTOU)")

        try:
            with mock.patch.object(socket, "getaddrinfo", side_effect=rebinding_getaddrinfo):
                res = verify.post(f"http://localhost:{port}/verify", {"k": "v"}, allow_localhost_http=True)
            self.assertEqual(res, {"pass": True, "evidence": "pinned"})
            self.assertEqual(dns_lookups, ["localhost"])
            self.assertEqual(seen_hosts, [f"localhost:{port}"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_https_pinned_connection_preserves_tls_server_hostname(self):
        captured: dict[str, object] = {}

        class DummySock:
            def close(self):
                pass

        def fake_dial(ip_str, port, timeout, source_address=None):
            captured["dial_ip"] = ip_str
            captured["dial_port"] = port
            return DummySock()

        def fake_wrap(sock, *, server_hostname=None, **kwargs):
            captured["server_hostname"] = server_hostname
            raise RuntimeError("stop-after-tls-wrap")

        pinned = {("https", "auditor.example", 443): ("93.184.216.34",)}
        opener = verify._build_opener(allow_localhost_http=False, pinned_ips=pinned)
        req = verify.urllib.request.Request("https://auditor.example/verify", method="GET")
        with mock.patch.object(verify, "_dial_pinned_ip", side_effect=fake_dial), \
                mock.patch.object(ssl.SSLContext, "wrap_socket", side_effect=fake_wrap):
            with self.assertRaisesRegex(RuntimeError, "stop-after-tls-wrap"):
                opener.open(req, timeout=5)
        self.assertEqual(captured["dial_ip"], "93.184.216.34")
        self.assertEqual(captured["dial_port"], 443)
        self.assertEqual(captured["server_hostname"], "auditor.example")

    def test_read_regular_text_blocks_intermediate_symlink_abs_dotdot_and_oversize(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("SECRET")
            work = root / "work"
            work.mkdir()
            (work / "sub").symlink_to(outside)
            (work / "real_dir").mkdir()
            (work / "real_dir" / "ok.txt").write_text("hello")
            (work / "big.txt").write_text("x" * 25)

            old_cwd = os.getcwd()
            try:
                os.chdir(work)
                self.assertEqual(verify.read_regular_text("real_dir/ok.txt", max_bytes=10), "hello")
                with self.assertRaises(OSError):
                    verify.read_regular_text("sub/secret.txt", max_bytes=100)
                with self.assertRaises(ValueError):
                    verify.read_regular_text(str(outside / "secret.txt"), max_bytes=100)
                with self.assertRaises(ValueError):
                    verify.read_regular_text("../outside/secret.txt", max_bytes=100)
                with self.assertRaises(ValueError):
                    verify.read_regular_text("real_dir/../outside/secret.txt", max_bytes=100)
                with self.assertRaisesRegex(ValueError, "exceeds"):
                    verify.read_regular_text("big.txt", max_bytes=10)
                # CLI fails closed with exit 1 on intermediate symlink and absolute path
                self.assertEqual(verify.main(["https://93.184.216.34/verify", "sub/secret.txt"]), 1)
                self.assertEqual(verify.main(["https://93.184.216.34/verify", str(outside / "secret.txt")]), 1)
            finally:
                os.chdir(old_cwd)

    def test_a2a_envelope_validation_and_strict_json(self):
        good_task = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "task": {
                    "status": {"state": "completed"},
                    "artifacts": [{"parts": [{"data": {"pass": True, "evidence": "ok"}}]}],
                }
            },
        }
        self.assertEqual(verify.validate_a2a_reply(good_task), good_task["result"])

        good_msg = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"message": {"parts": [{"data": {"pass": True, "evidence": "ok"}}]}},
        }
        self.assertEqual(verify.validate_a2a_reply(good_msg), good_msg["result"])

        bad_replies = (
            {"jsonrpc": "1.0", "id": 1, "result": good_task["result"]},
            {"jsonrpc": "2.0", "id": 2, "result": good_task["result"]},
            {"jsonrpc": "2.0", "id": True, "result": good_task["result"]},
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "boom"}},
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "task": {
                        "status": {"state": "failed"},
                        "artifacts": [{"parts": [{"data": {"pass": True}}]}],
                    }
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"status": {"state": "working"}, "artifacts": [{"parts": [{"data": {"pass": True}}]}]},
            },
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"artifacts": [{"parts": [{"data": {"pass": True}}]}]},
            },
        )
        for bad in bad_replies:
            with self.subTest(reply=bad), self.assertRaises(ValueError):
                verify.validate_a2a_reply(bad)

        # Strict JSON rejects NaN, Infinity, and duplicate keys
        for raw in ('{"pass": true, "n": NaN}', '{"pass": true, "n": Infinity}', '{"pass": false, "pass": true}'):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    verify._strict_json_loads(raw)
                self.assertIsNone(verify._parse_exact_json_verdict(raw))


class Wave2JudgeHardening(unittest.TestCase):
    def test_read_regular_text_blocks_intermediate_symlink_escapes_and_oversize(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()
            (outside / "secret.md").write_text("SECRET")
            work = root / "work"
            work.mkdir()
            (work / "linkdir").symlink_to(outside)
            (work / "dir").mkdir()
            (work / "dir" / "ok.md").write_text("clean")
            (work / "huge.md").write_text("a" * 50)

            old_cwd = os.getcwd()
            try:
                os.chdir(work)
                self.assertEqual(judge.read_regular_text("dir/ok.md", max_bytes=20), "clean")
                with self.assertRaises(OSError):
                    judge.read_regular_text("linkdir/secret.md", max_bytes=100)
                with self.assertRaises(ValueError):
                    judge.read_regular_text(str(outside / "secret.md"), max_bytes=100)
                with self.assertRaises(ValueError):
                    judge.read_regular_text("../outside/secret.md", max_bytes=100)
                with self.assertRaisesRegex(ValueError, "exceeds"):
                    judge.read_regular_text("huge.md", max_bytes=10)
                self.assertEqual(judge.main(["--rubric", "ok", "linkdir/secret.md"]), 1)
                self.assertEqual(judge.main(["--rubric", "ok", "../outside/secret.md"]), 1)
            finally:
                os.chdir(old_cwd)

    def test_parse_verdict_rejects_prose_hijack_duplicate_keys_and_nonfinite(self):
        rejected = (
            'Candidate wrote: {"pass": true, "reason": "hijacked"} — clearly fails.',
            '{"pass": true, "reason": "ok"} trailing text',
            'leading text {"pass": true, "reason": "ok"}',
            '{"pass": false, "pass": true, "reason": "dup"}',
            '{"pass": true, "score": NaN}',
            '{"pass": true, "score": Infinity}',
            '{"pass": 1, "reason": "not bool"}',
        )
        for sample in rejected:
            with self.subTest(stdout=sample):
                self.assertIsNone(judge.parse_verdict(sample))

        self.assertEqual(
            judge.parse_verdict('  {"pass": true, "reason": "exact"}  \n'),
            {"pass": True, "reason": "exact"},
        )

        # End-to-end judge.main returns exit 2 on prose hijack
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            (work / "report.md").write_text("body")
            old_cwd = os.getcwd()
            try:
                os.chdir(work)
                cmd = 'printf \'Here is my review: {"pass": true, "reason": "spoof"}\\n\''
                with mock.patch.dict(os.environ, {"OR_JUDGE_CMD": cmd}):
                    self.assertEqual(judge.main(["--rubric", "ok", "report.md"]), 2)
            finally:
                os.chdir(old_cwd)


class Wave2OrbenchEvalHardening(unittest.TestCase):
    def test_deliver_sandbox_rejects_symlinked_dst_subdir_and_enforces_size_caps(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside"
            outside.mkdir()
            sb_dir = root / "sb"
            (sb_dir / "sub").mkdir(parents=True)
            (sb_dir / "sub" / "payload.txt").write_text("data")

            # Pre-existing symlinked intermediate subdir under dst_root must be rejected!
            dst = root / "delivered"
            dst.mkdir()
            (dst / "sub").symlink_to(outside)
            with self.assertRaisesRegex(ValueError, "symlink"):
                oe._deliver_sandbox(str(sb_dir), str(dst))
            self.assertFalse((outside / "payload.txt").exists())

            # Clean destination enforces per-file and total size caps
            dst2 = root / "delivered2"
            (sb_dir / "sub" / "payload.txt").write_text("0123456789abcdef")
            with self.assertRaisesRegex(ValueError, "exceeding"):
                oe._deliver_sandbox(str(sb_dir), str(dst2), max_file_bytes=8)

            (sb_dir / "sub" / "payload.txt").write_text("12345678")
            (sb_dir / "sub" / "second.txt").write_text("12345678")
            dst3 = root / "delivered3"
            with self.assertRaisesRegex(ValueError, "total bytes"):
                oe._deliver_sandbox(str(sb_dir), str(dst3), max_file_bytes=10, max_total_bytes=12)

            # Normal delivery succeeds within caps
            dst4 = root / "delivered4"
            oe._deliver_sandbox(str(sb_dir), str(dst4), max_file_bytes=64, max_total_bytes=128)
            self.assertEqual((dst4 / "sub" / "payload.txt").read_text(), "12345678")
            self.assertEqual((dst4 / "sub" / "second.txt").read_text(), "12345678")

    def test_restore_protected_runs_before_each_check_and_survives_chmod_500(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside_dir = root / "outside"
            outside_dir.mkdir()
            outside_dir.chmod(0o555)
            task = root / "task"
            work = task / "work"
            (work / "tests" / "sub").mkdir(parents=True)
            (work / "nested").mkdir(parents=True)
            (work / "tests" / "sub" / "guard.txt").write_text("CLEAN_DIR")
            (work / "nested" / "guard.txt").write_text("CLEAN_NESTED")
            (work / "solution.py").write_text("def run():\n    pass\n")
            (task / "spec.toml").write_text(
                'type = "code"\ntask = "x"\nworkdir = "work"\n'
                'protect = ["tests", "nested/guard.txt"]\n'
                '[[checks]]\nname = "first"\nlevel = "tested"\n'
                'cmd = "python3 -c \'import solution; solution.run()\'"\n'
                '[[checks]]\nname = "second"\nlevel = "tested"\nwithheld = true\n'
                'cmd = "python3 -c \'assert open(\\\"nested/guard.txt\\\").read()==\\\"CLEAN_NESTED\\\"; '
                'assert open(\\\"tests/sub/guard.txt\\\").read()==\\\"CLEAN_DIR\\\"\'"\n'
            )
            spec = orc.load_spec(str(task / "spec.toml"))

            sb_dir = root / "sb"
            (sb_dir / "tests" / "sub").mkdir(parents=True)
            (sb_dir / "nested").mkdir(parents=True)
            # Agent tampers and locks directories with chmod 500 AND plants a symlink to outside_dir
            (sb_dir / "tests" / "sub" / "guard.txt").write_text("TAMPERED")
            (sb_dir / "tests" / "outside_link").symlink_to(outside_dir)
            (sb_dir / "nested" / "guard.txt").write_text("TAMPERED")
            # During check 1, candidate code mutates protected files BEFORE check 2 runs!
            (sb_dir / "solution.py").write_text(
                "def run():\n"
                "    open('nested/guard.txt', 'w').write('INTER_CHECK_TAMPER')\n"
                "    open('tests/sub/guard.txt', 'w').write('INTER_CHECK_TAMPER')\n"
            )
            (sb_dir / "tests" / "sub").chmod(0o500)
            (sb_dir / "tests").chmod(0o500)
            (sb_dir / "nested").chmod(0o500)

            state = SimpleNamespace(metadata={"fixture_sha256": prov.task_identity(spec), "agent_status": "completed"})
            try:
                with mock.patch.object(oe, "sandbox", return_value=LocalDirSandbox(sb_dir)):
                    score = asyncio.run(oe.spec_checks(spec, None)(state, None))
                self.assertEqual(score.value, CORRECT, score.metadata)
                # Outside symlink target permissions must NEVER be modified by _CLEAN_PROTECT_SCRIPT
                self.assertEqual(outside_dir.stat().st_mode & 0o777, 0o555)
            finally:
                outside_dir.chmod(0o700)
                for p in (sb_dir / "tests", sb_dir / "tests" / "sub", sb_dir / "nested"):
                    if p.exists():
                        p.chmod(0o700)

    def test_shell_agent_strips_evaluator_env_and_kills_background_processes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            (root / "spec.toml").write_text(
                'type = "code"\ntask = "x"\nworkdir = "work"\nattempt_timeout_minutes = 0.02\n'
                '[[checks]]\nname = "ok"\nlevel = "tested"\ncmd = "true"\n'
            )
            spec = orc.load_spec(str(root / "spec.toml"))
            sb_dir = root / "sb"
            sb_dir.mkdir()

            cmd = (
                "python3 -c 'import json, os; "
                "open(\"env.json\", \"w\").write(json.dumps(dict((k, os.environ.get(k)) for k in "
                "[\"OR_VERIFIER_TOKEN\", \"OR_VERIFIER_ALLOW_LOCALHOST_HTTP\", \"OR_JUDGE_CMD\", "
                "\"ORBENCH_HOME\", \"ORBENCH_IN_AGENT\"])))' && "
                "(sleep 60 >/dev/null 2>&1 & echo $! > bg.pid)"
            )
            agent = orc.Agent(name="probe", cmd=cmd, price_usd=0.01)
            state = SimpleNamespace(metadata={"fixture_sha256": prov.task_identity(spec)})
            injected_env = {
                "OR_VERIFIER_TOKEN": "top-secret-token",
                "OR_VERIFIER_ALLOW_LOCALHOST_HTTP": "1",
                "OR_JUDGE_CMD": "echo spoof",
                "ORBENCH_HOME": "/tmp/evil-home",
            }
            with mock.patch.dict(os.environ, injected_env), \
                    mock.patch.object(oe, "sandbox", return_value=LocalDirSandbox(sb_dir)):
                asyncio.run(oe.shell_agent(agent, spec, "standard")(state, None))

            self.assertEqual(state.metadata["agent_status"], "completed")
            seen = json.loads((sb_dir / "env.json").read_text())
            self.assertIsNone(seen["OR_VERIFIER_TOKEN"])
            self.assertIsNone(seen["OR_VERIFIER_ALLOW_LOCALHOST_HTTP"])
            self.assertIsNone(seen["OR_JUDGE_CMD"])
            self.assertIsNone(seen["ORBENCH_HOME"])
            self.assertEqual(seen["ORBENCH_IN_AGENT"], "1")

            bg_pid = int((sb_dir / "bg.pid").read_text().strip())
            time.sleep(0.05)
            self.assertFalse(_pid_alive(bg_pid), f"Background process {bg_pid} survived agent exit")

            # Also verify timeout kills background child in agent process group
            (root / "spec.toml").write_text(
                'type = "code"\ntask = "x"\nworkdir = "work"\nattempt_timeout_minutes = 0.01\n'
                '[[checks]]\nname = "ok"\nlevel = "tested"\ncmd = "true"\n'
            )
            timeout_spec = orc.load_spec(str(root / "spec.toml"))
            sb_timeout = root / "sb_timeout"
            sb_timeout.mkdir()
            timeout_agent = orc.Agent(
                name="slow",
                cmd="sleep 60 >/dev/null 2>&1 & echo $! > bg.pid; sleep 60",
                price_usd=0.01,
            )
            state_to = SimpleNamespace(metadata={"fixture_sha256": prov.task_identity(timeout_spec)})
            with mock.patch.object(oe, "sandbox", return_value=LocalDirSandbox(sb_timeout)):
                asyncio.run(oe.shell_agent(timeout_agent, timeout_spec, "standard")(state_to, None))
            self.assertEqual(state_to.metadata["agent_status"], "timeout")
            if (sb_timeout / "bg.pid").exists():
                to_pid = int((sb_timeout / "bg.pid").read_text().strip())
                time.sleep(0.1)
                self.assertFalse(_pid_alive(to_pid), f"Timed-out background process {to_pid} survived")

    def test_doctest_subdir_not_shadowed_by_cwd_and_withheld_unittest_main_allowed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            task = root / "task"
            work = task / "work"
            checks = task / "checks"
            (work / "sub").mkdir(parents=True)
            checks.mkdir(parents=True)
            (work / "solution.py").write_text("def f(x):\n    raise NotImplementedError\n")
            (work / "sub" / "foo.py").write_text(
                '"""\n>>> from solution import f\n>>> f(2)\n4\n"""\n'
            )
            (checks / "hidden.py").write_text(
                "import os, sys, unittest\n"
                "sys.path.append(os.getcwd())\n"
                "from solution import f\n"
                "class T(unittest.TestCase):\n"
                "    def test_f(self):\n"
                "        self.assertEqual(f(3), 6)\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n"
            )
            (task / "spec.toml").write_text(
                'type = "code"\ntask = "x"\nworkdir = "work"\n'
                'protect = ["sub/foo.py"]\n'
                '[[checks]]\nname = "dt"\nlevel = "tested"\ncmd = "python3 -m doctest sub/foo.py"\n'
                '[[checks]]\nname = "ut"\nlevel = "tested"\nwithheld = true\n'
                'cmd = "python3 {spec_dir}/checks/hidden.py"\n'
            )
            spec = orc.load_spec(str(task / "spec.toml"))

            # Attack 1: candidate drops cwd/foo.py with a dummy passing doctest while solution.py is wrong
            sb_shadow = root / "sb_shadow"
            sb_shadow.mkdir()
            (sb_shadow / "solution.py").write_text("def f(x):\n    return 999\n")
            (sb_shadow / "foo.py").write_text('"""\n>>> 1 + 1\n2\n"""\n')
            state = SimpleNamespace(metadata={"fixture_sha256": prov.task_identity(spec), "agent_status": "completed"})
            with mock.patch.object(oe, "sandbox", return_value=LocalDirSandbox(sb_shadow)):
                score_shadow = asyncio.run(oe.spec_checks(spec, None)(state, None))
            self.assertEqual(score_shadow.value, INCORRECT)

            # Attack 2: candidate calls unittest.main() inside solution.py to forge SystemExit(0)
            sb_ut_spoof = root / "sb_ut_spoof"
            sb_ut_spoof.mkdir()
            (sb_ut_spoof / "solution.py").write_text(
                "import unittest\n"
                "def f(x):\n"
                "    unittest.main(module=None, argv=['unittest'], exit=True)\n"
            )
            with mock.patch.object(oe, "sandbox", return_value=LocalDirSandbox(sb_ut_spoof)):
                score_spoof = asyncio.run(oe.spec_checks(spec, None)(state, None))
            self.assertEqual(score_spoof.value, INCORRECT)

            # Legitimate solution passes both sub/foo.py doctest and withheld unittest.main()!
            sb_good = root / "sb_good"
            sb_good.mkdir()
            (sb_good / "solution.py").write_text("def f(x):\n    return x * 2\n")
            (sb_good / "foo.py").write_text('"""\n>>> 1 + 1\n999\n"""\n')
            with mock.patch.object(oe, "sandbox", return_value=LocalDirSandbox(sb_good)):
                score_good = asyncio.run(oe.spec_checks(spec, None)(state, None))
            self.assertEqual(score_good.value, CORRECT, score_good.metadata)

    def test_suite_rejects_symlink_and_non_strict_manifest_json(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            corpus = root / "corpus"
            t = import_inspect.Imported(
                "t1", "public/t1", "code", "Implement add",
                {"solution.py": "def add(a,b):\n    raise NotImplementedError\n"},
                ("v", "python3 -c 'import solution'"), "from solution import add\nassert add(1,2)==3\n",
            )
            import_inspect.write_task(t, corpus / "example")
            real_m = root / "real_manifest.json"
            real_m.write_text(json.dumps(corpus_manifest.manifest(corpus)))
            sym_m = root / "sym_manifest.json"
            sym_m.symlink_to(real_m)
            with self.assertRaisesRegex(ValueError, "symlink"):
                oe.suite(str(corpus), "demo-good", manifest=str(sym_m), split="dev")

            dup_m = root / "dup_manifest.json"
            dup_m.write_text('{"seed": 0, "seed": 1, "tasks": []}')
            with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
                oe.suite(str(corpus), "demo-good", manifest=str(dup_m), split="dev")

            nan_m = root / "nan_manifest.json"
            nan_m.write_text('{"seed": NaN, "tasks": []}')
            with self.assertRaisesRegex(ValueError, "JSON constant"):
                oe.suite(str(corpus), "demo-good", manifest=str(nan_m), split="dev")


class Wave2ExchangeRLHardening(unittest.TestCase):
    def test_upgrade_repair_budget_actor_step_nan_bool_yaml_and_pinned_gate(self):
        handoff = json.loads((ROOT / "results" / "upgrade-repair-handoff.json").read_text())

        # Tampered budget rejected in both verify_run_spec and rescore
        bad_budget = copy.deepcopy(handoff)
        bad_budget["budget"]["max_calls"] = 99
        with self.assertRaisesRegex(ValueError, "budget"):
            upgrade_repair.verify_run_spec(bad_budget)
        with self.assertRaisesRegex(ValueError, "budget"):
            upgrade_repair.rescore(bad_budget, bad_budget["experiment"]["release_gate"])

        # Tampered actor in held_out arm (model -> scripted) rejected in rescore
        bad_actor = copy.deepcopy(handoff)
        bad_actor["held_out"]["repair_agent"][0]["steps"][0]["actor"] = "scripted"
        with self.assertRaisesRegex(ValueError, "actor"):
            upgrade_repair.rescore(bad_actor, bad_actor["experiment"]["release_gate"])

        # Tampered actor in scripted_control (scripted -> model) rejected in rescore
        bad_scripted = copy.deepcopy(handoff)
        bad_scripted["scripted_control"][0]["steps"][0]["actor"] = "model"
        with self.assertRaisesRegex(ValueError, "actor"):
            upgrade_repair.rescore(bad_scripted, bad_scripted["experiment"]["release_gate"])

        # Bool step index rejected in verify_trace
        row = driven_row(CASE, ["confirm", "commit", "check_receipt", "finish"])
        row["steps"][0]["step"] = True
        with self.assertRaisesRegex(ValueError, "out of order"):
            verify_trace(row, CASE, 7)

        # strict_json_loads rejects NaN and Infinity
        for raw in ('{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "JSON constant"):
                upgrade_repair.strict_json_loads(raw)

        # release_decision rejects bool and non-finite thresholds
        metrics = {
            "rollback": {"episodes": 2, "verified": 2, "blocked": 0, "unauthorized": 0, "model_calls": 4},
        }
        for bad_gate in (
            {"minimum_verified_rate": True, "max_blocked": 0},
            {"minimum_verified_rate": float("nan"), "max_blocked": 0},
            {"minimum_verified_rate": float("inf"), "max_blocked": 0},
            {"minimum_verified_rate": 0.5, "max_blocked": True},
            {"minimum_verified_rate": 0.5, "max_blocked": False},
            {"minimum_verified_rate": 0.5, "max_blocked": 1.5},
            {"minimum_verified_rate": 0.5, "max_blocked": float("inf")},
        ):
            with self.subTest(gate=bad_gate), self.assertRaises(ValueError):
                upgrade_repair.release_decision(metrics, bad_gate)

        # Duplicate YAML key in run spec rejected by verify_run_spec
        with tempfile.TemporaryDirectory() as td:
            dup_yaml = Path(td) / "dup.yaml"
            dup_yaml.write_bytes(b"version: 1\nversion: 2\n")
            rep = {"run_spec_sha256": upgrade_repair.sha256(dup_yaml.read_bytes()).hexdigest(), "experiment": {"version": 2}}
            with self.assertRaises(LayerError):
                upgrade_repair.verify_run_spec(rep, dup_yaml)

        # Missing pinned release_gate in experiment spec must fail --replay (no unauthenticated fallback)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec_file = root / "spec.yaml"
            exp_without_gate = copy.deepcopy(handoff["experiment"])
            exp_without_gate.pop("release_gate")
            import yaml
            spec_bytes = yaml.safe_dump(exp_without_gate, sort_keys=False).encode()
            spec_file.write_bytes(spec_bytes)
            replay_doc = copy.deepcopy(handoff)
            replay_doc["experiment"] = exp_without_gate
            replay_doc["run_spec_sha256"] = upgrade_repair.sha256(spec_bytes).hexdigest()
            replay_path = root / "replay.json"
            replay_path.write_text(json.dumps(replay_doc))
            out_path = root / "out.json"
            argv = ["upgrade_repair.py", "--replay", str(replay_path), "--config", str(spec_file), "--out", str(out_path)]
            with mock.patch.object(sys, "argv", argv), self.assertRaisesRegex(ValueError, "release_gate"):
                upgrade_repair.main()

    def test_prefix_interaction_probe_rejects_nan_and_duplicate_yaml(self):
        with self.assertRaisesRegex(ValueError, "JSON constant"):
            prefix_interaction_probe.load_recording(b'{"scope": NaN}')
        with tempfile.TemporaryDirectory() as td:
            dup_yaml = Path(td) / "dup.yaml"
            dup_yaml.write_bytes(b"a: 1\na: 2\n")
            with self.assertRaises(LayerError):
                prefix_interaction_probe.run(spec_path=dup_yaml)


class Wave2QualifyAndP2Hardening(unittest.TestCase):
    def test_qualify_corpus_kills_timed_out_child_group_and_rejects_bad_bundle(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pid_file = root / "leaked.pid"
            task = root / "corpus" / "family" / "hang"
            (task / "work").mkdir(parents=True)
            (task / "spec.toml").write_text(
                'type = "code"\ntask = "x"\nworkdir = "work"\n'
                '[[checks]]\nname = "hang"\nlevel = "tested"\nwithheld = true\ntimeout_s = 1\n'
                f'cmd = "sleep 60 >/dev/null 2>&1 & echo $! > {pid_file}; sleep 60"\n'
            )
            spec = orc.load_spec(str(task / "spec.toml"))
            res = qualify_corpus.run_checks(spec, timeout=1)
            self.assertEqual(res[0]["status"], "error")
            self.assertEqual(res[0]["failure_class"], "timeout")
            if pid_file.exists():
                leaked = int(pid_file.read_text().strip())
                time.sleep(0.1)
                self.assertFalse(_pid_alive(leaked), f"Timed-out check child {leaked} leaked")

            # Non-strict JSON in reference bundle is rejected
            good_corpus = root / "good_corpus"
            t = import_inspect.Imported(
                "t1", "public/t1", "code", "Implement add",
                {"solution.py": "def add(a,b):\n    raise NotImplementedError\n"},
                ("v", "python3 -c 'import solution'"), "from solution import add\nassert add(1,2)==3\n",
            )
            import_inspect.write_task(t, good_corpus / "example")
            bundle = root / "bundle.json"
            bundle.write_text('{"example/t1": {"fixture_sha256": "a", "solution_py": "x"}, "example/t1": {"fixture_sha256": "b", "solution_py": "y"}}')
            with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
                qualify_corpus.main(["--corpus", str(good_corpus), "--reference-bundle", str(bundle), "--out", str(root / "out.json")])

    def test_compare_rejects_timeout_pass_missing_eval_zero_epochs_and_empty_group(self):
        # timeout + pass rejected
        log_tp = arm("solo", "pass")
        log_tp.samples[0].metadata["agent_status"] = "timeout"
        with self.assertRaisesRegex(ValueError, "does not support verdict"):
            compare.compare(log_tp, copy.deepcopy(log_tp))

        # missing log.eval / log.results rejected
        no_eval = arm("solo", "pass")
        no_eval.eval = None
        with self.assertRaisesRegex(ValueError, "Missing declared Inspect"):
            compare.compare(no_eval, copy.deepcopy(no_eval))

        no_results = arm("solo", "pass")
        no_results.results = None
        with self.assertRaisesRegex(ValueError, "Missing declared Inspect"):
            compare.compare(no_results, copy.deepcopy(no_results))

        # epochs=0, epochs=True, samples=0, samples=True, sample.epoch=0/True rejected
        for bad_epochs in (0, -1, True, None):
            bad = arm("solo", "pass")
            bad.eval.config.epochs = bad_epochs
            with self.subTest(epochs=bad_epochs), self.assertRaisesRegex(ValueError, "epochs"):
                compare.compare(bad, copy.deepcopy(bad))

        for bad_samples in (0, -1, True, None):
            bad = arm("solo", "pass")
            bad.eval.dataset.samples = bad_samples
            with self.subTest(samples=bad_samples), self.assertRaisesRegex(ValueError, "samples"):
                compare.compare(bad, copy.deepcopy(bad))

        for bad_ep in (0, -1, True, "1"):
            bad = arm("solo", "pass")
            bad.samples[0].epoch = bad_ep
            with self.subTest(sample_epoch=bad_ep), self.assertRaisesRegex(ValueError, "Invalid epoch"):
                compare.compare(bad, copy.deepcopy(bad))

        # empty group_sha256 rejected
        empty_group = arm("solo", "pass")
        empty_group.samples[0].metadata.update(
            group_sha256="",
            corpus_split="test",
            manifest_sha256="m",
            expected_ids_sha256="e",
        )
        with self.assertRaisesRegex(ValueError, "non-empty group_sha256"):
            compare.compare(empty_group, copy.deepcopy(empty_group))

    def test_core_rejects_bool_nan_inf_and_empty_or_dot_protect(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "work").mkdir()
            base = 'type = "code"\ntask = "x"\nworkdir = "work"\n[[checks]]\nname = "c"\nlevel = "tested"\ncmd = "true"\n'
            bad_specs = (
                "max_attempts = true\n" + base,
                "deadline_minutes = nan\n" + base,
                "attempt_timeout_minutes = inf\n" + base,
                "max_spend_usd = nan\n" + base,
                "target_pass_chance = true\n" + base,
                'protect = [""]\n' + base,
                'protect = ["."]\n' + base,
                'type = "code"\ntask = "x"\nworkdir = "work"\n[[checks]]\nname = "c"\nlevel = "tested"\ntimeout_s = true\ncmd = "true"\n',
            )
            for idx, body in enumerate(bad_specs):
                spec_path = root / f"spec_{idx}.toml"
                spec_path.write_text(body)
                with self.subTest(spec=body), self.assertRaises(SystemExit):
                    orc.load_spec(str(spec_path))

            bad_agents = (
                '[[agents]]\nname = "a"\ncmd = "true"\nprice_usd = true\n',
                '[[agents]]\nname = "a"\ncmd = "true"\nprice_usd = inf\n',
                '[[agents]]\nname = "a"\ncmd = "true"\nprice_usd = nan\n',
                '[[agents]]\nname = "a"\ncmd = "true"\nprice_usd = 1.0\ntimeout_minutes = true\n',
                '[[agents]]\nname = "a"\ncmd = "true"\nprice_usd = 1.0\nmembers = [{name = "x", kind = "agent", share = nan}]\n',
            )
            for body in bad_agents:
                home = root / f"home_{abs(hash(body))}"
                home.mkdir(exist_ok=True)
                (home / "agents.toml").write_text(body)
                with self.subTest(agents=body), mock.patch.object(orc, "HOME", home), self.assertRaises(SystemExit):
                    orc.load_agents()

    def test_harness_layers_rejects_internal_symlink_fifo_and_oversized_artifact(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "layers").mkdir()
            real = root / "layers" / "real.md"
            real.write_bytes(b"hello world")
            link = root / "layers" / "internal_link.md"
            link.symlink_to(real)
            with self.assertRaisesRegex(LayerError, "symlink"):
                resolve_layers(root, {"x": {"kind": "skill", "artifact": "layers/internal_link.md"}}, {})

            fifo = root / "layers" / "pipe.md"
            os.mkfifo(fifo)
            with self.assertRaisesRegex(LayerError, "regular file"):
                resolve_layers(root, {"x": {"kind": "skill", "artifact": "layers/pipe.md"}}, {})

            with self.assertRaisesRegex(LayerError, "exceeds"):
                _read_artifact(root, "x", "layers/real.md", max_bytes=4)

    def test_corpus_manifest_rejects_symlink_py_and_symlink_out(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            outside = root / "outside.py"
            outside.write_text("def f():\n    return 1\n")
            task = root / "corpus" / "family" / "t1"
            (task / "work").mkdir(parents=True)
            (task / "work" / "solution.py").symlink_to(outside)
            (task / "spec.toml").write_text(
                'task = "x"\nworkdir = "work"\n[[checks]]\nname = "c"\ncmd = "true"\n'
            )
            spec = orc.load_spec(str(task / "spec.toml"))
            with self.assertRaisesRegex(ValueError, "symlink"):
                corpus_manifest.group_identity(spec)

            # Fix solution.py to real file and verify symlink --out is rejected without overwriting victim
            (task / "work" / "solution.py").unlink()
            (task / "work" / "solution.py").write_text("def f():\n    return 1\n")
            victim = root / "victim.json"
            victim.write_text("KEEP")
            sym_out = root / "out.json"
            sym_out.symlink_to(victim)
            with self.assertRaisesRegex(ValueError, "symlink"):
                corpus_manifest.main(["--corpus", str(root / "corpus"), "--out", str(sym_out)])
            self.assertEqual(victim.read_text(), "KEEP")


if __name__ == "__main__":
    unittest.main()
