#!/usr/bin/env python3
"""Comprehensive tests for v2.6.0 Background Autopilot, Async Job Queue, Hooks, and Native MCP Server."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import autopilot  # noqa: E402
import usage_report  # noqa: E402

GUARD_SCRIPT = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "agy_guard.py"
MCP_SERVER_SCRIPT = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py"
BRIDGE_BIN = REPO_ROOT / "bin" / "agy-bridge"


def _load_guard_module():
    spec = importlib.util.spec_from_file_location("agy_guard_v25_mod", str(GUARD_SCRIPT))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakePingUdsServer:
    """Tiny real AF_UNIX server responding to WarmPoolDaemon ping/status IPC."""

    def __init__(self, sock_path: Path) -> None:
        self.sock_path = sock_path
        self._stop = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.sock_path.exists():
            self.sock_path.unlink()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.sock_path))
        self._sock.listen(8)
        self._sock.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    raw = conn.recv(4096).decode("utf-8", errors="replace").strip()
                    req = json.loads(raw) if raw else {}
                    op = req.get("op")
                    if op == "status":
                        resp = {"ok": True, "running": True, "pid": os.getpid(), "pool_size": 2, "tabs": []}
                    elif op == "ping":
                        resp = {"ok": True, "pong": True, "pid": os.getpid()}
                    else:
                        resp = {"ok": False, "error": f"Unknown op: {op}"}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        if self.sock_path.exists():
            try:
                self.sock_path.unlink()
            except OSError:
                pass


class _IsolatedEnvMixin:
    def _setup_isolated_env(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_ap_test_")
        self.tmp_root = Path(self._tmp.name)
        self.fake_home = self.tmp_root / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.bridge_root = self.tmp_root / "bridge_work"
        self.bridge_root.mkdir(parents=True, exist_ok=True)
        self.telemetry_dir = self.tmp_root / "telemetry"
        self.telemetry_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir = self.tmp_root / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.relay_sock = self.tmp_root / "relay.sock"

        self._saved_env: Dict[str, Optional[str]] = {}
        overrides = {
            "HOME": str(self.fake_home),
            "AGY_GEMINI_BRIDGE_ROOT": str(self.bridge_root),
            "AGY_BRIDGE_TELEMETRY_DIR": str(self.telemetry_dir),
            "AGY_BRIDGE_JOBS_DIR": str(self.jobs_dir),
            "AGY_BRIDGE_RELAY_SOCK": str(self.relay_sock),
            "AGY_BRIDGE_GUARD_MODE": None,
            "AGY_BRIDGE_AUTOPILOT": None,
            "AGY_BRIDGE_EVERYDAY_AUTO": None,
            "AGY_BRIDGE_BG_DISPATCH": None,
            "AGY_BRIDGE_AUTO_WARM": "0",
            "AGY_BRIDGE_BROWSER_POLICY": None,
            "AGY_BRIDGE_NO_LAUNCH": None,
            "AGY_DISABLE_BRIDGE_GUARD_HOOK": None,
            "AGY_BRIDGE_MOCK_WORKER_REPLY": None,
            "AGY_BRIDGE_MOCK_WORKER_DELAY_S": None,
            "AGY_BRIDGE_FORCE_BG_DISPATCH": None,
        }
        for k, v in overrides.items():
            self._saved_env[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _teardown_isolated_env(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()


class AutopilotConfigAndSafetyGateTests(_IsolatedEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()
        self.guard = _load_guard_module()

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    def test_enable_disable_preserves_custom_guard_keys(self) -> None:
        cfg_path = autopilot.guard_config_path()
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            json.dumps({"thresholds": {"cum_lines_hard": 2500}, "extra_whitelist_segments": ["/docs/"]}),
            encoding="utf-8",
        )

        en = autopilot.autopilot_enable(mode="enforce", everyday=True, background_dispatch=True, warm_daemon=False)
        self.assertTrue(en["ok"])
        self.assertTrue(en["autopilot"])
        self.assertEqual(en["mode"], "enforce")

        disk = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(disk["thresholds"]["cum_lines_hard"], 2500)
        self.assertEqual(disk["extra_whitelist_segments"], ["/docs/"])
        self.assertTrue(disk["autopilot"])

        st = autopilot.autopilot_status()
        self.assertTrue(st["autopilot"])
        self.assertEqual(st["mode"], "enforce")
        self.assertIn("today", st)
        self.assertEqual(st["today"].get("completed_tasks"), 0)

        dis = autopilot.autopilot_disable(stop_daemon=False)
        self.assertFalse(dis["autopilot"])
        self.assertEqual(dis["mode"], "off")
        disk2 = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(disk2["thresholds"]["cum_lines_hard"], 2500)

    def test_background_predispatch_safety_matrix(self) -> None:
        safe_prompts = [
            "帮我对比一下 Redis 和 Memcached 的优缺点",
            "讲讲 HTTP/3 QUIC 的核心原理",
            "Explain how Raft consensus works",
            "写一份季度 OKR 总结大纲",
        ]
        for p in safe_prompts:
            ok, reason = autopilot.is_safe_for_background_predispatch(
                p,
                tier="everyday",
                browser_policy="warm-pool",
                daemon_alive=True,
            )
            self.assertTrue(ok, f"Expected safe for {p!r}, got {reason}")

        # existing-only defaults to existing_chrome_policy; existing-first defaults attached bg dispatch on and probes Chrome readiness
        for policy, expected_reason in (("existing-only", "existing_chrome_policy"), ("existing-first", "existing_chrome_not_ready")):
            ok_pol, reason_pol = autopilot.is_safe_for_background_predispatch(
                "Explain how Raft consensus works",
                tier="everyday",
                browser_policy=policy,
                daemon_alive=True,
            )
            self.assertFalse(ok_pol)
            self.assertEqual(reason_pol, expected_reason)

        # warm-pool with daemon offline must not pre-dispatch
        ok_down, reason_down = autopilot.is_safe_for_background_predispatch(
            "Explain how Raft consensus works",
            tier="everyday",
            browser_policy="warm-pool",
            daemon_alive=False,
        )
        self.assertFalse(ok_down)
        self.assertEqual(reason_down, "daemon_not_running")

        unsafe_cases = [
            ("帮我分析一下 bridge.py 的并发问题", "everyday", "references_local_context"),
            ("对比一下 /Users/alice/foo.py 和 bar.py 的优缺点", "everyday", "references_local_context"),
            ("总结一下当前仓库的架构设计", "everyday", "references_local_context"),
            ("帮我对比一下这个文件的实现方案", "everyday", "references_local_context"),
            ("Compare API_KEY=sk-1234567890abcdefghijklmnop pros and cons", "everyday", "possible_inline_secret"),
            ("帮我对比一下 Redis 和 Memcached 的优缺点", "heavy", "not_everyday_tier"),
            ("x" * 5000, "everyday", "exceeds_max_chars"),
        ]
        for p, tier, expected_reason in unsafe_cases:
            ok, reason = autopilot.is_safe_for_background_predispatch(
                p,
                tier=tier,
                browser_policy="warm-pool",
                daemon_alive=True,
            )
            self.assertFalse(ok, f"Expected unsafe for {p!r}")
            self.assertEqual(reason, expected_reason)

    def test_autopilot_defaults_to_on_and_probe_matches_real_op_protocol(self) -> None:
        # Fresh config without guard.json defaults autopilot to True
        cfg = autopilot.load_autopilot_config()
        self.assertTrue(cfg["autopilot"])
        self.assertEqual(cfg["mode"], "advisory")

        # Verify probe_warm_daemon speaks {"op": "ping"} and {"op": "status"} cleanly
        uds = _FakePingUdsServer(self.relay_sock)
        uds.start()
        try:
            ok_ping, info_ping = autopilot.probe_warm_daemon(self.relay_sock, want_status=False)
            self.assertTrue(ok_ping, info_ping)
            self.assertTrue(info_ping.get("pong"))

            ok_st, info_st = autopilot.probe_warm_daemon(self.relay_sock, want_status=True)
            self.assertTrue(ok_st, info_st)
            self.assertTrue(info_st.get("running"))
            self.assertEqual(info_st.get("pool_size"), 2)
        finally:
            uds.stop()

    def test_slash_commands_never_trigger_prompt_nudge(self) -> None:
        for cmd in ("/bridge on", "/bridge off", "/bridge status", "/bridge-usage", "/bridge 对比一下 Redis 和 Memcached", "/swarm", "/compact"):
            res = self.guard.classify_prompt_intent(cmd, everyday=True)
            self.assertFalse(res["would_nudge"], f"Slash command triggered nudge: {cmd!r} -> {res}")
            self.assertEqual(res["signals"], ["slash_command"])


class BackgroundJobLifecycleRealSubprocessTests(_IsolatedEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    def test_spawn_dedup_wait_and_list(self) -> None:
        os.environ["AGY_BRIDGE_MOCK_WORKER_REPLY"] = "# Result\nRedis vs Memcached summary from warm pool."
        os.environ["AGY_BRIDGE_MOCK_WORKER_DELAY_S"] = "0.15"

        d1 = autopilot.spawn_background_job(
            prompt="帮我对比一下 Redis 和 Memcached 的优缺点",
            title="Redis vs Memcached",
            source="autopilot_hook",
            synthetic=True,
        )
        self.assertTrue(d1["dispatched"])
        self.assertFalse(d1["deduplicated"])
        job_id = d1["job_id"]

        # Same prompt within dedup window returns same job_id without spawning duplicate
        d2 = autopilot.spawn_background_job(
            prompt="帮我对比一下 Redis 和 Memcached 的优缺点",
            title="Redis vs Memcached",
            source="autopilot_hook",
            synthetic=True,
        )
        self.assertTrue(d2["dispatched"])
        self.assertTrue(d2["deduplicated"])
        self.assertEqual(d2["job_id"], job_id)

        waited = autopilot.wait_job(job_id, timeout_s=10.0, poll_interval=0.05)
        self.assertTrue(waited["ok"], waited)
        self.assertEqual(waited["status"], "done")
        self.assertIn("Redis vs Memcached summary", waited["result_text"])
        self.assertEqual(waited["channel"], "mock-warm-pool")

        listed = autopilot.list_jobs(limit=10)
        self.assertTrue(any(j["job_id"] == job_id and j["status"] == "done" for j in listed))

    def test_concurrency_cap_and_cancel_live_worker(self) -> None:
        autopilot.save_guard_config_patch({"max_concurrent_bg_jobs": 2})
        os.environ["AGY_BRIDGE_MOCK_WORKER_REPLY"] = "slow reply"
        os.environ["AGY_BRIDGE_MOCK_WORKER_DELAY_S"] = "4.0"

        j1 = autopilot.spawn_background_job(prompt="Question alpha", dedup_window_s=0)
        j2 = autopilot.spawn_background_job(prompt="Question beta", dedup_window_s=0)
        self.assertTrue(j1["dispatched"])
        self.assertTrue(j2["dispatched"])

        # Configured max_concurrent_bg_jobs=2 -> 3rd job must hit concurrency_cap cleanly
        j3 = autopilot.spawn_background_job(prompt="Question gamma", dedup_window_s=0)
        self.assertFalse(j3["dispatched"])
        self.assertEqual(j3["reason"], "concurrency_cap")

        # Cancel both live workers
        c1 = autopilot.cancel_job(j1["job_id"])
        c2 = autopilot.cancel_job(j2["job_id"])
        self.assertTrue(c1["ok"])
        self.assertEqual(c1["status"], "cancelled")
        self.assertTrue(c2["ok"])
        self.assertEqual(c2["status"], "cancelled")


class AutopilotHooksEndToEndTests(_IsolatedEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()
        self.guard = _load_guard_module()
        self.uds = _FakePingUdsServer(self.relay_sock)
        self.uds.start()

    def tearDown(self) -> None:
        self.uds.stop()
        self._teardown_isolated_env()

    def test_session_start_banner_only_when_autopilot_enabled(self) -> None:
        # Default guard.json (advisory, autopilot absent/False) -> returns {}
        autopilot.save_guard_config_patch({"mode": "advisory", "autopilot": False})
        r_off = self.guard.evaluate_hook("agy", "SessionStart", {"conversationId": "c-off", "cwd": str(self.tmp_root)})
        self.assertEqual(r_off, {})

        # Enable autopilot -> injects concise status banner with warm-pool=ready
        autopilot.autopilot_enable(mode="advisory", everyday=True, background_dispatch=True, warm_daemon=False)
        r_on = self.guard.evaluate_hook("agy", "SessionStart", {"conversationId": "c-on", "cwd": str(self.tmp_root)})
        self.assertIn("injectSteps", r_on)
        msg = r_on["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("autopilot: ON", msg)
        self.assertIn("warm-pool=ready", msg)

    def test_preinvocation_speculative_bg_dispatch_and_mcp_post_tool_conversion(self) -> None:
        os.environ["AGY_BRIDGE_MOCK_WORKER_REPLY"] = "Autopilot Web Gemini answer for QUIC vs TCP."
        autopilot.autopilot_enable(
            mode="advisory",
            everyday=True,
            background_dispatch=True,
            warm_daemon=False,
            browser_policy="warm-pool",
        )

        payload_everyday = {
            "conversationId": "conv-bg-1",
            "cwd": str(self.tmp_root),
            "lastUserInput": "讲讲 HTTP/3 QUIC 和 TCP 的核心区别是什么",
        }
        res = self.guard.evaluate_hook("agy", "PreInvocation", payload_everyday)
        self.assertIn("injectSteps", res)
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("ALREADY RUNNING", msg)
        self.assertIn("mcp_agy-gemini-bridge_bridge_jobs", msg)

        m = re.search(r"job_id=\"(bg-[A-Za-z0-9_-]+)\"", msg)
        self.assertIsNotNone(m, f"Expected job_id in injected message: {msg}")
        job_id = m.group(1)

        # Wait for the real background worker spawned by the hook!
        waited = autopilot.wait_job(job_id, timeout_s=10.0, poll_interval=0.05)
        self.assertTrue(waited["ok"], waited)
        self.assertIn("QUIC vs TCP", waited["result_text"])

        # Simulate AGY calling native MCP tool mcp_agy-gemini-bridge_bridge_jobs(action="wait")
        self.guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                "conversationId": "conv-bg-1",
                "cwd": str(self.tmp_root),
                "toolCall": {
                    "id": "call-wait-1",
                    "name": "mcp_agy-gemini-bridge_bridge_jobs",
                    "args": {"action": "wait", "job_id": job_id},
                },
            },
        )

        # Local-file everyday prompt must NOT blind-dispatch; must nudge mcp_agy-gemini-bridge_bridge_run
        payload_local = {
            "conversationId": "conv-bg-2",
            "cwd": str(self.tmp_root),
            "lastUserInput": "帮我分析一下 bridge.py 的优缺点",
        }
        res_local = self.guard.evaluate_hook("agy", "PreInvocation", payload_local)
        msg_local = res_local["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertNotIn("ALREADY RUNNING", msg_local)
        self.assertIn("mcp_agy-gemini-bridge_bridge_run", msg_local)

        # Simulate AGY calling native MCP bridge_run synchronously
        self.guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                "conversationId": "conv-bg-2",
                "cwd": str(self.tmp_root),
                "toolCall": {
                    "id": "call-run-2",
                    "name": "mcp_agy-gemini-bridge_bridge_run",
                    "args": {"prompt": "分析 bridge.py", "files": "bridge.py"},
                },
            },
        )

        # Verify usage_report captures both triggers, background_dispatched_triggers=1, and 100% conversion!
        rep = usage_report.build_usage_report(self.bridge_root, days=14, include_synthetic=True)
        trig = rep["auto_triggers"]
        self.assertEqual(trig["everyday_triggers"], 2)
        self.assertEqual(trig["background_dispatched_triggers"], 1)
        self.assertEqual(trig["triggers_followed"], 2)
        self.assertEqual(trig["conversion_rate_pct"], 100.0)

    def test_preinvocation_existing_policy_never_predispatches(self) -> None:
        os.environ["AGY_BRIDGE_MOCK_WORKER_REPLY"] = "Should not run in background."
        for safe_policy in ("existing-only", "existing-first"):
            autopilot.autopilot_enable(
                mode="advisory",
                everyday=True,
                background_dispatch=True,
                warm_daemon=False,
                browser_policy=safe_policy,
            )
            with mock.patch("subprocess.Popen") as spy_popen:
                res_safe = self.guard.evaluate_hook(
                    "agy",
                    "PreInvocation",
                    {
                        "conversationId": f"conv-safe-{safe_policy}",
                        "cwd": str(self.tmp_root),
                        "lastUserInput": "讲讲 HTTP/3 QUIC 和 TCP 的核心区别是什么",
                    },
                )
                self.assertEqual(spy_popen.call_count, 0)
            self.assertIn("injectSteps", res_safe)
            msg_safe = res_safe["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertNotIn("ALREADY RUNNING", msg_safe)


class StdioMcpServerRealSubprocessTests(_IsolatedEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    def _spawn_mcp(self, extra_env: Optional[Dict[str, str]] = None) -> subprocess.Popen:
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        return subprocess.Popen(
            [sys.executable, "-B", str(MCP_SERVER_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )

    def _send_ndjson(self, proc: subprocess.Popen, obj: Dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def _recv_ndjson(self, proc: subprocess.Popen) -> Dict[str, Any]:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        self.assertTrue(line, "MCP server closed stdout unexpectedly")
        return json.loads(line.decode("utf-8"))

    def test_ndjson_full_tool_lifecycle(self) -> None:
        proc = self._spawn_mcp({
            "AGY_BRIDGE_MOCK_WORKER_REPLY": "MCP background job answer: OK!",
            "AGY_BRIDGE_MOCK_WORKER_DELAY_S": "0.1",
        })
        try:
            # 1. initialize
            self._send_ndjson(proc, {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "agy-cli", "version": "1.5.22"}},
            })
            r1 = self._recv_ndjson(proc)
            self.assertEqual(r1["id"], 1)
            self.assertEqual(r1["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(r1["result"]["serverInfo"]["name"], "agy-gemini-bridge")

            # notification (no reply)
            self._send_ndjson(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

            # 2. ping & tools/list
            self._send_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
            self.assertEqual(self._recv_ndjson(proc)["result"], {})

            self._send_ndjson(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
            r3 = self._recv_ndjson(proc)
            tool_names = [t["name"] for t in r3["result"]["tools"]]
            self.assertEqual(tool_names, ["autopilot", "run", "jobs", "usage"])

            # 3. autopilot on (no warm launch in unit test)
            self._send_ndjson(proc, {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "autopilot", "arguments": {"action": "on", "warm_daemon": False}},
            })
            r4 = self._recv_ndjson(proc)
            self.assertFalse(r4["result"]["isError"])
            d4 = json.loads(r4["result"]["content"][0]["text"])
            self.assertTrue(d4["autopilot"])
            self.assertEqual(d4["mode"], "advisory")

            # 4. run(background=True) -> immediate job_id
            self._send_ndjson(proc, {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "run", "arguments": {"prompt": "Compare SQLite vs DuckDB", "background": True}},
            })
            r5 = self._recv_ndjson(proc)
            self.assertFalse(r5["result"]["isError"])
            d5 = json.loads(r5["result"]["content"][0]["text"])
            self.assertTrue(d5["dispatched"])
            job_id = d5["job_id"]

            # 5. jobs(wait) -> retrieves completed Markdown
            self._send_ndjson(proc, {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "jobs", "arguments": {"action": "wait", "job_id": job_id, "timeout_seconds": 10}},
            })
            r6 = self._recv_ndjson(proc)
            self.assertFalse(r6["result"]["isError"])
            self.assertIn("MCP background job answer: OK!", r6["result"]["content"][0]["text"])

            # 6. usage (both summary & json)
            self._send_ndjson(proc, {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "usage", "arguments": {"days": 14, "format": "summary"}},
            })
            r7 = self._recv_ndjson(proc)
            self.assertFalse(r7["result"]["isError"])
            self.assertIn("AGY <-> Gemini Bridge Usage", r7["result"]["content"][0]["text"])

            # 7. unknown tool returns JSON-RPC -32602 without killing server
            self._send_ndjson(proc, {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "nonexistent", "arguments": {}},
            })
            r8 = self._recv_ndjson(proc)
            self.assertEqual(r8["error"]["code"], -32602)

            # 8. autopilot off
            self._send_ndjson(proc, {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "autopilot", "arguments": {"action": "off"}},
            })
            r9 = self._recv_ndjson(proc)
            self.assertFalse(r9["result"]["isError"])
            self.assertFalse(json.loads(r9["result"]["content"][0]["text"])["autopilot"])
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
            proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0)

    def test_content_length_framing(self) -> None:
        proc = self._spawn_mcp()
        try:
            assert proc.stdin is not None and proc.stdout is not None
            body = json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}).encode("utf-8")
            proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
            proc.stdin.flush()

            hdr = proc.stdout.readline().decode("ascii")
            self.assertTrue(hdr.lower().startswith("content-length:"), hdr)
            cl = int(hdr.split(":", 1)[1].strip())
            blank = proc.stdout.readline()
            self.assertEqual(blank, b"\r\n")
            reply = json.loads(proc.stdout.read(cl).decode("utf-8"))
            self.assertEqual(reply["id"], 10)
            self.assertEqual(reply["result"], {})
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except OSError:
                        pass
            proc.wait(timeout=5)
            self.assertEqual(proc.returncode, 0)


class BridgeCliAutopilotAndJobsSubprocessTests(_IsolatedEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    def test_cli_autopilot_and_jobs_roundtrip(self) -> None:
        env = os.environ.copy()
        for args in (
            ["--no-sync", "autopilot", "on", "--mode", "advisory", "--no-warm"],
            ["--no-sync", "autopilot", "status"],
            ["--no-sync", "jobs", "list"],
            ["--no-sync", "autopilot", "off"],
        ):
            proc = subprocess.run(
                [str(BRIDGE_BIN), *args],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"args={args} stderr={proc.stderr}")
            parsed = json.loads(proc.stdout)
            self.assertTrue(parsed.get("ok"), parsed)

        # CLI guard browser-policy roundtrip
        for policy in ("existing-only", "existing-first", "warm-pool"):
            proc = subprocess.run(
                [str(BRIDGE_BIN), "--no-sync", "guard", "browser-policy", policy],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"policy={policy} stderr={proc.stderr}")
            parsed = json.loads(proc.stdout)
            self.assertEqual(parsed.get("status"), "OK")
            self.assertEqual(parsed.get("browser_policy"), policy)


class BrowserPolicyMcpAndWorkerFixTests(_IsolatedEnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()
        scripts_dir = str(MCP_SERVER_SCRIPT.parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import mcp_server  # noqa: E402

        self.mcp_server = mcp_server

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    def test_browser_policy_normalization_defaults_and_warm_hard_block(self) -> None:
        self.assertIn(autopilot.AUTOPILOT_VERSION, ("3.0.0", "3.1.0", "3.2.0"))
        self.assertEqual(self.mcp_server.SERVER_VERSION, "3.2.0")

        self.assertEqual(autopilot.normalize_browser_policy("reuse-existing"), "existing-only")
        self.assertEqual(autopilot.normalize_browser_policy("no-launch"), "existing-only")
        self.assertEqual(autopilot.normalize_browser_policy("auto"), "existing-first")
        self.assertEqual(autopilot.normalize_browser_policy("warm-pool"), "warm-pool")
        self.assertEqual(autopilot.normalize_browser_policy(None), "existing-first")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_BRIDGE_AUTO_WARM", None)
            os.environ.pop("AGY_BRIDGE_BROWSER_POLICY", None)
            os.environ.pop("AGY_BRIDGE_NO_LAUNCH", None)

            # Safe defaults without guard.json
            cfg = autopilot.load_autopilot_config()
            self.assertEqual(cfg["browser_policy"], "existing-first")
            self.assertFalse(cfg["auto_warm_daemon"])
            self.assertFalse(autopilot.effective_no_launch(cfg=cfg))

            # guard.json warm-pool enables auto_warm_daemon automatically
            autopilot.save_guard_config_patch({"browser_policy": "warm-pool"})
            cfg_warm = autopilot.load_autopilot_config()
            self.assertEqual(cfg_warm["browser_policy"], "warm-pool")
            self.assertTrue(cfg_warm["auto_warm_daemon"])

            # AGY_BRIDGE_NO_LAUNCH=1 overrides guard.json warm-pool -> existing-only & blocks warm daemon
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_NO_LAUNCH": "1"}):
                self.assertEqual(autopilot.resolve_browser_policy(), "existing-only")
                self.assertTrue(autopilot.effective_no_launch())
                with mock.patch("subprocess.Popen") as spy_popen:
                    w1 = autopilot.trigger_background_warm_daemon(force=True)
                    self.assertFalse(w1["started"])
                    self.assertTrue(w1["skipped"])
                    self.assertEqual(w1["reason"], "browser_policy_existing_only")
                    self.assertEqual(spy_popen.call_count, 0)

            # guard.json existing-only hard-blocks warm daemon even with force=True
            autopilot.save_guard_config_patch({"browser_policy": "existing-only"})
            with mock.patch("subprocess.Popen") as spy_popen:
                w2 = autopilot.trigger_background_warm_daemon(force=True)
                self.assertFalse(w2["started"])
                self.assertTrue(w2["skipped"])
                self.assertEqual(w2["reason"], "browser_policy_existing_only")
                self.assertEqual(spy_popen.call_count, 0)

            # AGY_BRIDGE_AUTO_WARM=0 hard-blocks warm daemon under warm-pool
            autopilot.save_guard_config_patch({"browser_policy": "warm-pool"})
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_AUTO_WARM": "0"}):
                with mock.patch("subprocess.Popen") as spy_popen:
                    w3 = autopilot.trigger_background_warm_daemon(force=True)
                    self.assertFalse(w3["started"])
                    self.assertTrue(w3["skipped"])
                    self.assertEqual(w3["reason"], "auto_warm_disabled")
                    self.assertEqual(spy_popen.call_count, 0)

    def test_mcp_schemas_run_task_id_elapsed_ms_forwarding_and_timeouts(self) -> None:
        tools_by_name = {t["name"]: t for t in self.mcp_server.TOOL_DEFINITIONS}
        self.assertIn("browser_policy", tools_by_name["autopilot"]["inputSchema"]["properties"])
        self.assertIn("reuse_existing", tools_by_name["run"]["inputSchema"]["properties"])
        self.assertIn("no_launch", tools_by_name["run"]["inputSchema"]["properties"])
        self.assertIn("120", tools_by_name["jobs"]["inputSchema"]["properties"]["timeout_seconds"]["description"])

        import bridge  # noqa: E402

        captured_ns: List[argparse.Namespace] = []

        def _fake_cmd_run_legacy_keys(ns: argparse.Namespace) -> Dict[str, Any]:
            captured_ns.append(ns)
            return {
                "status": "OK",
                "taskId": "task-legacy-123",
                "mode": "cdp",
                "selected_model": "4 Neon",
                "total_wall_s": 2.345,
                "result_md": "Legacy keys body",
            }

        # 1. Under existing-only: reuse_existing/no_launch auto-forced True; heavy Neon XHigh task defaults timeout=420
        autopilot.save_guard_config_patch({"browser_policy": "existing-only"})
        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run_legacy_keys):
            out_txt, is_err = self.mcp_server._handle_run_tool({
                "prompt": "Audit architecture",
                "task_type": "architecture",
            })
        self.assertFalse(is_err)
        self.assertIn("task_id=task-legacy-123", out_txt)
        self.assertIn("channel=cdp", out_txt)
        self.assertIn("elapsed_ms=2345", out_txt)
        self.assertNotIn("task_id=None", out_txt)
        self.assertNotIn("elapsed_ms=None", out_txt)
        self.assertTrue(captured_ns[-1].reuse_existing)
        self.assertTrue(captured_ns[-1].no_launch)
        self.assertEqual(captured_ns[-1].timeout, 420)

        # 2. Everyday task defaults model="4 Neon", thinking="XHigh", timeout=420; omitted elapsed_ms & total_wall_s falls back to monotonic timer (never None)
        def _fake_cmd_run_no_timing(ns: argparse.Namespace) -> Dict[str, Any]:
            captured_ns.append(ns)
            return {"status": "OK", "task_id": "task-new-456", "channel": "browser-harness", "result_md": "OK"}

        autopilot.save_guard_config_patch({"browser_policy": "existing-first"})
        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run_no_timing):
            out2, is_err2 = self.mcp_server._handle_run_tool({
                "prompt": "Explain TCP vs UDP",
                "reuse_existing": True,
                "no_launch": False,
            })
        self.assertFalse(is_err2)
        self.assertIn("task_id=task-new-456", out2)
        self.assertNotIn("elapsed_ms=None", out2)
        self.assertRegex(out2, r"elapsed_ms=\d+")
        self.assertEqual(captured_ns[-1].model, "4 Neon")
        self.assertEqual(captured_ns[-1].thinking, "XHigh")
        self.assertEqual(captured_ns[-1].timeout, 420)
        self.assertTrue(captured_ns[-1].reuse_existing)
        self.assertFalse(captured_ns[-1].no_launch)

        # 3. Model "4 Neon" alone (defaults to XHigh) triggers 420s default timeout
        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run_no_timing):
            self.mcp_server._handle_run_tool({"prompt": "Deep question", "model": "4 Neon"})
        self.assertEqual(captured_ns[-1].timeout, 420)

        # 4. jobs(action="wait") defaults timeout_seconds to 120.0
        with mock.patch.object(autopilot, "wait_job", return_value={"ok": True, "result_text": "done"}) as spy_wait:
            self.mcp_server._handle_jobs_tool({"action": "wait", "job_id": "bg-1"})
            spy_wait.assert_called_once_with("bg-1", timeout_s=120.0)

    def test_worker_job_forwards_flags_and_reads_taskId_fallback(self) -> None:
        import bridge  # noqa: E402

        autopilot.save_guard_config_patch({"browser_policy": "existing-only"})
        fake_proc = mock.MagicMock()
        fake_proc.pid = 999999
        fake_proc.poll.return_value = 0
        with mock.patch("subprocess.Popen", return_value=fake_proc):
            dispatched = autopilot.spawn_background_job(
                prompt="Audit repo architecture",
                task_type="architecture",
                model="4 Neon",
                timeout_seconds=300,
                reuse_existing=True,
                no_launch=True,
                dedup_window_s=0,
            )
        self.assertTrue(dispatched["dispatched"])
        job_id = dispatched["job_id"]
        rec = autopilot.get_job(job_id)
        assert rec is not None
        self.assertEqual(rec["timeout_seconds"], 300)
        self.assertTrue(rec["reuse_existing"])
        self.assertTrue(rec["no_launch"])

        captured_ns: List[argparse.Namespace] = []

        def _fake_worker_cmd_run(ns: argparse.Namespace) -> Dict[str, Any]:
            captured_ns.append(ns)
            return {"status": "OK", "taskId": "worker-task-789", "mode": "browser-harness", "result_md": "Worker OK"}

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_worker_cmd_run):
            rc = autopilot._execute_worker_job(job_id)
        self.assertEqual(rc, 0)
        self.assertEqual(captured_ns[0].timeout, 300)
        self.assertTrue(captured_ns[0].reuse_existing)
        self.assertTrue(captured_ns[0].no_launch)

        done_rec = autopilot.get_job(job_id, include_result=True)
        assert done_rec is not None
        self.assertEqual(done_rec["status"], "done")
        self.assertEqual(done_rec["task_id"], "worker-task-789")
        self.assertIsNotNone(done_rec["elapsed_ms"])

    def test_guard_macos_probes_multibrowser_and_exempt_env_scrub(self) -> None:
        guard = _load_guard_module()
        self.assertIn("AGY_BRIDGE_INTERNAL_CALL", guard.EXEMPT_ENV_VARS)
        self.assertNotIn("AGYD_INTERNAL_CALL", guard.EXEMPT_ENV_VARS)

        # Multi-browser DevToolsActivePort discovery on macOS & Linux/WSL
        fake_home = self.tmp_root / "probe_home"
        chromium_dtp = fake_home / "Library" / "Application Support" / "Chromium" / "DevToolsActivePort"
        chromium_dtp.parent.mkdir(parents=True, exist_ok=True)
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        chromium_dtp.write_text(f"{port}\n/devtools/browser/mac-chromium\n", encoding="utf-8")
        try:
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}, clear=False):
                os.environ.pop("AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT", None)
                with mock.patch.object(guard.sys, "platform", "darwin"):
                    cands = guard._devtools_active_port_candidates()
                    self.assertTrue(any("Chromium/DevToolsActivePort" in c for c in cands))
                    self.assertTrue(any("BraveSoftware" in c for c in cands))
                    res = guard._probe_devtools_active_port()
                    self.assertTrue(res["present"])
                    self.assertTrue(res["valid"])
                    self.assertTrue(res["reachable"])
                    self.assertEqual(res["port"], port)
        finally:
            srv.close()

        # Browser-harness probing:
        # 1) Short-circuit with 0 subprocesses when neither installed nor IPC socket present
        orig_isdir = os.path.isdir
        orig_scandir = os.scandir

        def _fake_isdir_no_proc(p: Any) -> bool:
            if str(p) == "/proc":
                return False
            return orig_isdir(p)

        def _fake_scandir_isolated(p: Any = "."):
            if str(p) == "/tmp":
                class _EmptyDir:
                    def __enter__(self_inner):
                        return iter(())

                    def __exit__(self_inner, exc_type, exc, tb):
                        return False

                return _EmptyDir()
            return orig_scandir(p)

        iso_tmp = self.tmp_root / "isolated_tmp"
        iso_tmp.mkdir(parents=True, exist_ok=True)
        fake_bin = self.tmp_root / "fake-browser-harness"
        fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_bin.chmod(0o755)

        with mock.patch.dict(
            os.environ,
            {"HOME": str(fake_home), "TMPDIR": str(iso_tmp)},
            clear=False,
        ):
            os.environ.pop("AGY_BRIDGE_BROWSER_HARNESS", None)
            with mock.patch("os.path.isdir", side_effect=_fake_isdir_no_proc):
                with mock.patch("os.scandir", side_effect=_fake_scandir_isolated):
                    with mock.patch("shutil.which", return_value=None):
                        with mock.patch("subprocess.run") as spy_run_short:
                            bh_short = guard._probe_browser_harness()
                            self.assertFalse(bh_short["installed"])
                            self.assertFalse(bh_short["ipc_present"])
                            self.assertFalse(bh_short["running"])
                            spy_run_short.assert_not_called()

        # 2) Darwin native libSystem path takes priority over /proc and avoids subprocess.run
        with mock.patch.dict(
            os.environ,
            {
                "HOME": str(fake_home),
                "TMPDIR": str(iso_tmp),
                "AGY_BRIDGE_BROWSER_HARNESS": str(fake_bin),
            },
            clear=False,
        ):
            with mock.patch.object(guard.sys, "platform", "darwin"):
                with mock.patch.object(
                    guard, "_probe_process_running_darwin", return_value=True
                ) as spy_darwin:
                    with mock.patch("subprocess.run") as spy_run_native:
                        bh_darwin = guard._probe_browser_harness()
                        self.assertTrue(bh_darwin["installed"])
                        self.assertTrue(bh_darwin["running"])
                        spy_darwin.assert_called_once()
                        spy_run_native.assert_not_called()

            # 3) Fallback to ps -ax when darwin native probe returns None, or non-darwin /proc absent
            fake_ps = mock.MagicMock(
                returncode=0, stdout="/usr/bin/python3 browser-harness --daemon\n"
            )
            with mock.patch.object(guard.sys, "platform", "darwin"):
                with mock.patch.object(
                    guard, "_probe_process_running_darwin", return_value=None
                ):
                    with mock.patch(
                        "subprocess.run", return_value=fake_ps
                    ) as spy_run_fb:
                        bh_fb = guard._probe_browser_harness()
                        self.assertTrue(bh_fb["running"])
                        spy_run_fb.assert_called_once()

            with mock.patch.object(guard.sys, "platform", "freebsd"):
                with mock.patch("os.path.isdir", side_effect=_fake_isdir_no_proc):
                    with mock.patch(
                        "subprocess.run", return_value=fake_ps
                    ) as spy_run_noproc:
                        bh_noproc = guard._probe_browser_harness()
                        self.assertTrue(bh_noproc["running"])
                        spy_run_noproc.assert_called_once()

        # 4) KERN_PROCARGS2 binary parser: extracts exec_path + argv, never scans envp
        argc_2 = int(2).to_bytes(4, sys.byteorder, signed=True)
        raw_match = argc_2 + b"/usr/bin/python3\x00\x00\x00/usr/bin/python3\x00browser-harness\x00HOME=/tmp\x00"
        parsed_match = guard._parse_darwin_procargs2(raw_match)
        assert parsed_match is not None
        self.assertIn(b"browser-harness", parsed_match)

        argc_1 = int(1).to_bytes(4, sys.byteorder, signed=True)
        raw_env_only = (
            argc_1
            + b"/bin/zsh\x00\x00\x00/bin/zsh\x00AGY_BRIDGE_BROWSER_HARNESS=/tmp/browser-harness\x00"
        )
        parsed_env = guard._parse_darwin_procargs2(raw_env_only)
        assert parsed_env is not None
        self.assertNotIn(b"browser-harness", parsed_env)
        self.assertIsNone(guard._parse_darwin_procargs2(b"\x00\x00\x00"))
        bad_argc = int(9999).to_bytes(4, sys.byteorder, signed=True)
        self.assertIsNone(guard._parse_darwin_procargs2(bad_argc + b"/bin/zsh\x00"))

    def test_probe_process_running_darwin_hardening(self) -> None:
        import ctypes
        import errno
        import types

        guard = _load_guard_module()
        argc_1 = int(1).to_bytes(4, sys.byteorder, signed=True)
        argc_2 = int(2).to_bytes(4, sys.byteorder, signed=True)
        zsh_payload = argc_1 + b"/bin/zsh\x00\x00\x00/bin/zsh\x00"
        harness_payload = (
            argc_2 + b"/usr/bin/python3\x00\x00\x00/usr/bin/python3\x00browser-harness\x00"
        )

        def _run_probe(
            pids: List[int],
            pid_outcomes: Dict[int, Any],
            *,
            libsystem_has_proc: bool = True,
            oversized_filled_bytes: bool = False,
            argmax_val: int = 65536,
        ) -> tuple[Optional[bool], List[str]]:
            loaded_libs: List[str] = []

            def _fake_proc_listpids(_ptype: int, _arg: int, buf: Any, buf_sz: int) -> int:
                needed = len(pids) * ctypes.sizeof(ctypes.c_int)
                if buf is None:
                    return needed
                for idx, pid_val in enumerate(pids):
                    buf[idx] = pid_val
                if oversized_filled_bytes:
                    return int(buf_sz) + 128
                return needed

            def _fake_sysctl(
                mib: Any,
                _namelen: int,
                oldp: Any,
                oldlenp: Any,
                _newp: Any,
                _newlen: int,
            ) -> int:
                # KERN_ARGMAX (mib[1] == 8)
                if mib[1] == 8:
                    oldp._obj.value = argmax_val
                    return 0
                pid = int(mib[2])
                outcome = pid_outcomes[pid]
                if callable(outcome):
                    return outcome(oldp, oldlenp)
                if isinstance(outcome, int):
                    ctypes.set_errno(outcome)
                    return -1
                payload: bytes = outcome
                oldp[: len(payload)] = payload
                oldlenp._obj.value = len(payload)
                return 0

            def _fake_cdll(path: str, use_errno: bool = False) -> Any:
                loaded_libs.append(path)
                if path == "/usr/lib/libSystem.B.dylib":
                    ns = types.SimpleNamespace(sysctl=_fake_sysctl)
                    if libsystem_has_proc:
                        ns.proc_listpids = _fake_proc_listpids
                    return ns
                if path == "/usr/lib/libproc.dylib":
                    return types.SimpleNamespace(proc_listpids=_fake_proc_listpids)
                raise OSError(f"unexpected dylib: {path}")

            with mock.patch.object(ctypes, "CDLL", side_effect=_fake_cdll):
                res = guard._probe_process_running_darwin(
                    (b"browser-harness", b"browser_harness")
                )
            return res, loaded_libs

        # 1) libproc.dylib fallback + filled_bytes > sizeof(pid_buf) clamped safely + ENOMEM retry with sz.value
        seen_buf_sizes: List[int] = []

        def _enomem_then_match(oldp: Any, oldlenp: Any) -> int:
            cap = len(oldp)
            seen_buf_sizes.append(cap)
            if cap < 8192:
                oldlenp._obj.value = 8192
                ctypes.set_errno(errno.ENOMEM)
                return -1
            oldp[: len(harness_payload)] = harness_payload
            oldlenp._obj.value = len(harness_payload)
            return 0

        res_libproc, libs_loaded = _run_probe(
            [1001, 1002],
            {1001: zsh_payload, 1002: _enomem_then_match},
            libsystem_has_proc=False,
            oversized_filled_bytes=True,
            argmax_val=4096,
        )
        self.assertIs(res_libproc, True)
        self.assertIn("/usr/lib/libproc.dylib", libs_loaded)
        self.assertEqual(seen_buf_sizes, [4096, 8192])

        # 2) EPERM on one PID returns None (triggers ps fallback) even when another PID succeeded
        res_eperm, _ = _run_probe(
            [2001, 2002],
            {2001: zsh_payload, 2002: errno.EPERM},
        )
        self.assertIsNone(res_eperm)

        # 3) ESRCH (exited process) is tolerated when another PID was inspected cleanly
        esrch = getattr(errno, "ESRCH", 3)
        res_esrch, _ = _run_probe(
            [3001, 3002],
            {3001: zsh_payload, 3002: esrch},
        )
        self.assertIs(res_esrch, False)

    def test_three_tier_model_routing_defaults_and_config_exposure(self) -> None:
        import bridge  # noqa: E402

        # 1. Config defaults and autopilot_status exposure
        cfg = autopilot.load_autopilot_config()
        self.assertEqual(cfg["default_heavy_model"], "4 Neon")
        self.assertEqual(cfg["default_heavy_thinking"], "XHigh")
        self.assertEqual(cfg["default_execution_model"], "4 Neon")
        self.assertEqual(cfg["default_execution_thinking"], "XHigh")
        self.assertEqual(cfg["default_everyday_model"], "4 Neon")
        self.assertEqual(cfg["default_everyday_thinking"], "XHigh")

        with mock.patch.object(autopilot, "probe_warm_daemon", return_value=(False, {})):
            st = autopilot.autopilot_status()
        self.assertEqual(st["default_heavy_model"], "4 Neon")
        self.assertEqual(st["default_heavy_thinking"], "XHigh")
        self.assertEqual(st["default_execution_model"], "4 Neon")
        self.assertEqual(st["default_execution_thinking"], "XHigh")
        self.assertEqual(st["default_everyday_model"], "4 Neon")
        self.assertEqual(st["default_everyday_thinking"], "XHigh")

        # 2. MCP schema descriptions include XHigh and 3-tier guidance
        tools_by_name = {t["name"]: t for t in self.mcp_server.TOOL_DEFINITIONS}
        run_props = tools_by_name["run"]["inputSchema"]["properties"]
        self.assertIn("XHigh", run_props["thinking"]["description"])
        self.assertIn("4 Hydrogen", run_props["model"]["description"])
        self.assertIn("4 Neon", run_props["model"]["description"])

        # 3. mcp_server._handle_run_tool routing parity
        captured_ns: List[argparse.Namespace] = []

        def _fake_cmd_run(ns: argparse.Namespace) -> Dict[str, Any]:
            captured_ns.append(ns)
            return {"status": "OK", "task_id": "t-route", "channel": "cdp", "result_md": "OK"}

        mcp_cases = [
            ({"prompt": "Plan module", "task_type": "architecture"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Review diff", "task_type": "blind-audit"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Check file", "task_type": "research", "files": "a.py"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Check git diff", "task_type": "research", "diff": True}, "4 Neon", "XHigh", 420),
            ({"prompt": "Draft release post", "task_type": "content-draft"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Sketch UI flow", "task_type": "design-canvas"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Analyze CSV", "task_type": "data-analysis"}, "4 Neon", "XHigh", 420),
            ({"prompt": "What is CAP theorem?", "task_type": "research"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Write helper", "model": "4 Hydrogen"}, "4 Hydrogen", "High", 240),
            ({"prompt": "Manual carbon check", "model": "4 Carbon"}, "4 Carbon", "Low", 180),
            ({"prompt": "Quick deep check", "model": "4 Carbon", "thinking": "XHigh"}, "4 Carbon", "XHigh", 420),
        ]
        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run):
            for payload, exp_model, exp_thinking, exp_timeout in mcp_cases:
                _, is_err = self.mcp_server._handle_run_tool(payload)
                self.assertFalse(is_err, payload)
                ns = captured_ns[-1]
                self.assertEqual((ns.model, ns.thinking, ns.timeout), (exp_model, exp_thinking, exp_timeout), payload)

        # 4. autopilot.spawn_background_job mirrors exact same routing
        fake_proc = mock.MagicMock()
        fake_proc.pid = 888888
        fake_proc.poll.return_value = 0
        bg_cases = [
            ({"prompt": "Arch plan", "task_type": "architecture"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Blind audit", "task_type": "blind-audit"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Files audit", "task_type": "research", "files": ["a.py"]}, "4 Neon", "XHigh", 420),
            ({"prompt": "Draft blog", "task_type": "content-draft"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Design card", "task_type": "design-canvas"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Data crunch", "task_type": "data-analysis"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Plain Q&A", "task_type": "research"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Hook everyday", "source": "autopilot_hook"}, "4 Neon", "XHigh", 420),
            ({"prompt": "Explicit hydro", "model": "4 Hydrogen"}, "4 Hydrogen", "High", 240),
            ({"prompt": "Explicit carbon", "model": "4 Carbon"}, "4 Carbon", "Low", 180),
            ({"prompt": "Explicit xhigh", "model": "4 Carbon", "thinking": "XHigh"}, "4 Carbon", "XHigh", 420),
        ]
        with mock.patch("subprocess.Popen", return_value=fake_proc):
            for idx, (kwargs, exp_model, exp_thinking, exp_timeout) in enumerate(bg_cases):
                res = autopilot.spawn_background_job(dedup_window_s=0, **kwargs)
                self.assertTrue(res["dispatched"], (idx, kwargs, res))
                rec = autopilot.get_job(res["job_id"])
                assert rec is not None
                self.assertEqual(
                    (rec["model"], rec["thinking"], rec["timeout_seconds"]),
                    (exp_model, exp_thinking, exp_timeout),
                    (idx, kwargs),
                )
                autopilot.cancel_job(res["job_id"])

    def test_trigger_sensitivity_config_and_mcp_correlation_telemetry(self) -> None:
        import analytics  # noqa: E402
        import bridge  # noqa: E402

        # 1. trigger_sensitivity constants, aliases, env override, autopilot_enable & autopilot_status
        self.assertEqual(autopilot.VALID_TRIGGER_SENSITIVITIES, ("conservative", "balanced", "proactive"))
        self.assertEqual(autopilot.DEFAULT_TRIGGER_SENSITIVITY, "balanced")
        self.assertEqual(autopilot.normalize_trigger_sensitivity("CONSERVATIVE"), "conservative")
        self.assertEqual(autopilot.normalize_trigger_sensitivity("proactive"), "proactive")
        self.assertEqual(autopilot.normalize_trigger_sensitivity(None), "balanced")
        with self.assertRaises(ValueError):
            autopilot.normalize_trigger_sensitivity("ultra-invalid", strict=True)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGY_BRIDGE_TRIGGER_SENSITIVITY", None)
            cfg0 = autopilot.load_autopilot_config()
            self.assertEqual(cfg0["trigger_sensitivity"], "balanced")

            en = autopilot.autopilot_enable(mode="advisory", trigger_sensitivity="proactive", warm_daemon=False)
            self.assertEqual(en["trigger_sensitivity"], "proactive")
            with mock.patch.object(autopilot, "probe_warm_daemon", return_value=(False, {})):
                st = autopilot.autopilot_status()
            self.assertEqual(st["trigger_sensitivity"], "proactive")

            with mock.patch.dict(os.environ, {"AGY_BRIDGE_TRIGGER_SENSITIVITY": "conservative"}):
                self.assertEqual(autopilot.resolve_trigger_sensitivity(), "conservative")
                self.assertEqual(autopilot.load_autopilot_config()["trigger_sensitivity"], "conservative")

        # 2. MCP autopilot schema + sensitivity configuration
        tools_by_name = {t["name"]: t for t in self.mcp_server.TOOL_DEFINITIONS}
        ap_props = tools_by_name["autopilot"]["inputSchema"]["properties"]
        self.assertIn("trigger_sensitivity", ap_props)
        self.assertEqual(ap_props["trigger_sensitivity"]["enum"], ["conservative", "balanced", "proactive"])
        self.assertIn("sensitivity", ap_props["action"]["enum"])

        txt_on, err_on = self.mcp_server._handle_autopilot_tool({
            "action": "on",
            "trigger_sensitivity": "conservative",
            "warm_daemon": False,
        })
        self.assertFalse(err_on)
        self.assertEqual(json.loads(txt_on)["trigger_sensitivity"], "conservative")

        txt_sens, err_sens = self.mcp_server._handle_autopilot_tool({
            "action": "sensitivity",
            "trigger_sensitivity": "proactive",
        })
        self.assertFalse(err_sens)
        self.assertEqual(json.loads(txt_sens)["trigger_sensitivity"], "proactive")

        _, err_bad = self.mcp_server._handle_autopilot_tool({
            "action": "sensitivity",
            "trigger_sensitivity": "bogus",
        })
        self.assertTrue(err_bad)

        # 3. MCP run logs correlation telemetry (trigger_id / decision_id / role / status) on start/complete/partial/error
        funnel_file = self.telemetry_dir / "guard_funnel.jsonl"
        if funnel_file.exists():
            funnel_file.unlink()

        def _fake_complete(ns: argparse.Namespace) -> Dict[str, Any]:
            return {"status": "OK", "task_id": "t-ok-1", "channel": "browser-harness", "selected_model": "4 Neon", "result_md": "OK"}

        def _fake_partial(ns: argparse.Namespace) -> Dict[str, Any]:
            return {"status": "PARTIAL_ERROR", "task_id": "t-part-2", "channel": "cdp", "selected_model": "4 Hydrogen", "result_md": "Partial"}

        def _fake_boom(ns: argparse.Namespace) -> Dict[str, Any]:
            raise RuntimeError("relay failed")

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_complete):
            _, err1 = self.mcp_server._handle_run_tool({
                "prompt": "Plan roadmap",
                "task_type": "architecture",
                "trigger_id": "trig-001",
                "decision_id": "dec-001",
            })
            self.assertFalse(err1)

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_partial):
            _, err2 = self.mcp_server._handle_run_tool({
                "prompt": "Draft release notes",
                "task_type": "content-draft",
                "trigger_id": "trig-002",
                "decision_id": "dec-002",
            })
            self.assertFalse(err2)

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_boom):
            with self.assertRaises(RuntimeError):
                self.mcp_server._handle_run_tool({
                    "prompt": "Quick question",
                    "task_type": "research",
                    "trigger_id": "trig-003",
                    "decision_id": "dec-003",
                })

        events = [json.loads(ln) for ln in funnel_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        bridge_run_events = [e for e in events if e.get("event") == "bridge_run"]
        self.assertEqual(len(bridge_run_events), 6)
        pairs = [(e.get("trigger_id"), e.get("decision_id"), e.get("role"), e.get("status")) for e in bridge_run_events]
        self.assertEqual(
            pairs,
            [
                ("trig-001", "dec-001", "4 Neon", "start"),
                ("trig-001", "dec-001", "4 Neon", "complete"),
                ("trig-002", "dec-002", "4 Neon", "start"),
                ("trig-002", "dec-002", "4 Hydrogen", "partial"),
                ("trig-003", "dec-003", "4 Neon", "start"),
                ("trig-003", "dec-003", "4 Neon", "error"),
            ],
        )
        rep = analytics.compute_usage_report(self.telemetry_dir, include_synthetic=True)
        self.assertEqual(rep["bridge_runs"]["total_runs"], 3)
        self.assertEqual(rep["bridge_runs"]["by_status"], {"complete": 1, "error": 1, "partial": 1})
        self.assertEqual(rep["by_role"], {"4 Neon": 2, "4 Hydrogen": 1, "4 Carbon": 0})

    def test_mcp_usage_accepts_since_until_and_pure_tokens_and_job_fields(self) -> None:
        import analytics  # noqa: E402

        events_path = self.telemetry_dir / "offload_events.jsonl"
        ev1 = analytics.record_event(
            self.bridge_root,
            event_type="collect",
            task_id="mcp_t1",
            task_type="research",
            channel="ego-browser",
            web_model="4 Hydrogen",
            raw_input_bytes=400,
            raw_input_tokens_est=100,
            condensed_result_bytes=1200,
            condensed_result_tokens_est=300,
            input_scope="prompt_only",
            prompt_tokens_est=100,
        )
        ev1["ts_utc"] = "2026-12-03T12:00:00Z"
        events_path.write_text(json.dumps(ev1) + "\n", encoding="utf-8")

        out_txt, err = self.mcp_server._handle_usage_tool({
            "since": "2026-12-03T00:00:00Z",
            "until": "2026-12-04T00:00:00Z",
            "format": "summary",
        })
        self.assertFalse(err)
        self.assertIn("2026-12-03T00:00:00Z .. 2026-12-04T00:00:00Z", out_txt)
        self.assertNotIn("$", out_txt)

    def test_hybrid_mode_mcp_autopilot_and_probe_existing_chrome_ready(self) -> None:
        import web_relay  # noqa: E402

        # 1. Default config keeps existing_attached_bg_dispatch=False
        self.assertFalse(autopilot.DEFAULT_AUTOPILOT_CONFIG["existing_attached_bg_dispatch"])
        cfg0 = autopilot.load_autopilot_config()
        self.assertFalse(cfg0["existing_attached_bg_dispatch"])

        # 2. MCP schema includes 'hybrid' and 'existing_attached_bg_dispatch'
        tools_by_name = {t["name"]: t for t in self.mcp_server.TOOL_DEFINITIONS}
        ap_tool = tools_by_name["autopilot"]
        self.assertIn("hybrid", ap_tool["description"])
        ap_props = ap_tool["inputSchema"]["properties"]
        self.assertIn("hybrid", ap_props["action"]["enum"])
        for expected_action in ("on", "off", "status", "hybrid", "enforce", "advisory", "sensitivity", "daemon_start", "daemon_stop", "daemon_reset"):
            self.assertIn(expected_action, ap_props["action"]["enum"])
        self.assertIn("existing_attached_bg_dispatch", ap_props)

        # 3. MCP action='hybrid' enables hybrid mode & persists optional existing_attached_bg_dispatch
        txt_hy, err_hy = self.mcp_server._handle_autopilot_tool({
            "action": "hybrid",
            "warm_daemon": False,
            "existing_attached_bg_dispatch": True,
        })
        self.assertFalse(err_hy)
        res_hy = json.loads(txt_hy)
        self.assertTrue(res_hy["ok"])
        self.assertEqual(res_hy["mode"], "hybrid")
        self.assertTrue(res_hy["existing_attached_bg_dispatch"])

        with mock.patch.object(autopilot, "probe_warm_daemon", return_value=(False, {})):
            txt_st, err_st = self.mcp_server._handle_autopilot_tool({"action": "status"})
        self.assertFalse(err_st)
        st = json.loads(txt_st)
        self.assertEqual(st["mode"], "hybrid")
        self.assertTrue(st["existing_attached_bg_dispatch"])

        # Existing actions remain backward compatible
        txt_adv, err_adv = self.mcp_server._handle_autopilot_tool({"action": "advisory", "warm_daemon": False})
        self.assertFalse(err_adv)
        self.assertEqual(json.loads(txt_adv)["mode"], "advisory")

        txt_enf, err_enf = self.mcp_server._handle_autopilot_tool({"action": "enforce", "warm_daemon": False})
        self.assertFalse(err_enf)
        self.assertEqual(json.loads(txt_enf)["mode"], "enforce")

        txt_off, err_off = self.mcp_server._handle_autopilot_tool({"action": "off"})
        self.assertFalse(err_off)
        self.assertEqual(json.loads(txt_off)["mode"], "off")

        # 4. probe_existing_chrome_ready: ready when CDP reachable + free slot; fail-closed otherwise; never launches browser
        with mock.patch("subprocess.Popen") as spy_popen:
            with mock.patch.object(
                autopilot,
                "get_browser_slot_summary",
                return_value={"max_slots": 6, "busy_slots": 2, "free_slots": 4, "all_busy": False, "legacy_lock_held": False},
            ):
                with mock.patch.object(
                    web_relay,
                    "discover_cdp_endpoint",
                    return_value={"reachable": True, "state": "http_ok", "source": "http_json_version", "port": 9222},
                ):
                    ok_r, info_r = autopilot.probe_existing_chrome_ready(timeout_s=0.05)
                    self.assertTrue(ok_r, info_r)
                    self.assertTrue(info_r["ready"])
                    self.assertEqual(info_r["free_slots"], 4)
                    self.assertEqual(info_r["port"], 9222)

                with mock.patch.object(
                    web_relay,
                    "discover_cdp_endpoint",
                    return_value={"reachable": False, "state": "unreachable", "source": None, "port": 9222},
                ):
                    ok_down, info_down = autopilot.probe_existing_chrome_ready(timeout_s=0.05)
                    self.assertFalse(ok_down)
                    self.assertFalse(info_down["ready"])

                with mock.patch.object(
                    web_relay,
                    "discover_cdp_endpoint",
                    side_effect=RuntimeError("boom"),
                ):
                    ok_err, info_err = autopilot.probe_existing_chrome_ready(timeout_s=0.05)
                    self.assertFalse(ok_err)
                    self.assertIn("probe_error", info_err["reason"])

            with mock.patch.object(
                autopilot,
                "get_browser_slot_summary",
                return_value={"max_slots": 6, "busy_slots": 6, "free_slots": 0, "all_busy": True, "legacy_lock_held": False},
            ):
                ok_busy, info_busy = autopilot.probe_existing_chrome_ready(timeout_s=0.05)
                self.assertFalse(ok_busy)
                self.assertEqual(info_busy["reason"], "no_free_browser_slot")

            self.assertEqual(spy_popen.call_count, 0)

    def test_probe_existing_chrome_ready_fast_stdlib_path_and_latency(self) -> None:
        import socket as _socket

        cfg_in = {"max_parallel_tabs": 4, "max_heavy_tabs": 2, "existing_attached_bg_dispatch": True}

        # Pick a guaranteed closed ephemeral port and a missing DevToolsActivePort path
        probe_sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        probe_sock.bind(("127.0.0.1", 0))
        closed_port = probe_sock.getsockname()[1]
        probe_sock.close()

        missing_dtp = self.fake_home / "nonexistent_DevToolsActivePort"
        saved_wr = sys.modules.pop("web_relay", None)
        try:
            with mock.patch.dict(
                os.environ,
                {
                    "AGY_BRIDGE_CDP_PORT": str(closed_port),
                    "AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT": str(missing_dtp),
                },
            ):
                with mock.patch.object(autopilot, "load_autopilot_config", side_effect=AssertionError("should not re-read guard.json")):
                    t0 = time.perf_counter()
                    ok_closed, info_closed = autopilot.probe_existing_chrome_ready(timeout_s=0.01, cfg=cfg_in)
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    self.assertFalse(ok_closed)
                    self.assertFalse(info_closed["ready"])
                    self.assertEqual(info_closed["max_parallel_tabs"], 4)
                    self.assertLess(elapsed_ms, 12.0, f"probe took {elapsed_ms:.2f}ms")
                    self.assertNotIn("web_relay", sys.modules)

                    # Now bind a real listening loopback socket and verify DevToolsActivePort discovery
                    srv = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
                    srv.bind(("127.0.0.1", 0))
                    srv.listen(8)
                    try:
                        live_port = srv.getsockname()[1]
                        dtp_file = self.fake_home / "DevToolsActivePort"
                        dtp_file.write_text(f"{live_port}\n/devtools/browser/test-id-123\n", encoding="utf-8")
                        with mock.patch.dict(os.environ, {"AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT": str(dtp_file)}):
                            ok_dtp, info_dtp = autopilot.probe_existing_chrome_ready(timeout_s=0.01, cfg=cfg_in)
                            self.assertTrue(ok_dtp, info_dtp)
                            self.assertEqual(info_dtp["source"], "DevToolsActivePort")
                            self.assertEqual(info_dtp["port"], live_port)

                            ok_bg, reason_bg = autopilot.is_safe_for_background_predispatch(
                                "Explain Raft vs Paxos",
                                tier="everyday",
                                browser_policy="existing-only",
                                cfg=cfg_in,
                            )
                            self.assertTrue(ok_bg, reason_bg)
                    finally:
                        srv.close()
        finally:
            if saved_wr is not None:
                sys.modules["web_relay"] = saved_wr

    def test_v2101_slot_pool_fallback_heavy_locks_and_is_heavy_request(self) -> None:
        import fcntl as _fcntl

        self.assertTrue(autopilot.is_heavy_request("4 Neon", "Medium"))
        self.assertTrue(autopilot.is_heavy_request("4 Hydrogen", "XHigh"))
        self.assertTrue(autopilot.is_heavy_request("4 Carbon", "High"))
        self.assertTrue(autopilot.is_heavy_request("4 Carbon", "xhigh"))
        self.assertFalse(autopilot.is_heavy_request("4 Carbon", "Low"))
        self.assertFalse(autopilot.is_heavy_request("4 Hydrogen", "High"))

        slots_dir = self.bridge_root / "00_STATE" / "browser_slots"
        slots_dir.mkdir(parents=True, exist_ok=True)
        fds: List[int] = []
        saved_wr = sys.modules.pop("web_relay", None)
        try:
            for i in range(2):
                lp = slots_dir / f"heavy_{i}.lock"
                fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600)
                _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
                fds.append(fd)

            with mock.patch.dict(sys.modules, {"web_relay": None}):
                st = autopilot.get_browser_slot_pool_status(
                    bridge_root=self.bridge_root,
                    max_slots=6,
                    max_heavy_slots=2,
                )
            self.assertEqual(st["max_heavy_slots"], 2)
            self.assertEqual(st["heavy_busy_slots"], 2)
            self.assertEqual(st["heavy_free_slots"], 0)
            self.assertTrue(st["heavy_all_busy"])
            self.assertFalse(st["all_busy"])

            with mock.patch.dict(os.environ, {"AGY_BRIDGE_MAX_HEAVY_TABS": "2"}):
                with mock.patch.object(
                    autopilot,
                    "are_all_browser_slots_busy",
                    side_effect=AttributeError("missing"),
                ):
                    with mock.patch.object(
                        autopilot,
                        "is_browser_harness_lock_busy",
                        side_effect=AttributeError("missing"),
                    ):
                        self.assertTrue(
                            self.mcp_server._are_all_browser_slots_busy(
                                autopilot,
                                self.bridge_root,
                                model="4 Carbon",
                                thinking="High",
                            )
                        )
                        self.assertFalse(
                            self.mcp_server._are_all_browser_slots_busy(
                                autopilot,
                                self.bridge_root,
                                model="4 Hydrogen",
                                thinking="High",
                            )
                        )
        finally:
            for fd in fds:
                try:
                    _fcntl.flock(fd, _fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass
            if saved_wr is not None:
                sys.modules["web_relay"] = saved_wr

    def test_v2101_jobs_wait_still_running_non_error_and_schema(self) -> None:
        tools_by_name = {t["name"]: t for t in self.mcp_server.TOOL_DEFINITIONS}
        run_desc = tools_by_name["run"]["description"]
        timeout_desc = tools_by_name["run"]["inputSchema"]["properties"]["timeout_seconds"]["description"]
        self.assertIn("heavy_free_slots == 0", run_desc)
        self.assertIn("360", timeout_desc)
        self.assertIn("900", timeout_desc)
        self.assertIn("180", timeout_desc)

        for live_status in ("queued", "running"):
            with mock.patch.object(
                autopilot,
                "wait_job",
                return_value={
                    "ok": False,
                    "timed_out": True,
                    "job_id": "bg-live-1",
                    "status": live_status,
                    "model": "4 Neon",
                    "thinking": "XHigh",
                    "chat_url": "https://gemini.google.com/app/live123",
                    "error": f"Job bg-live-1 is still {live_status} after 120.0s",
                },
            ):
                out_txt, is_err = self.mcp_server._handle_jobs_tool(
                    {"action": "wait", "job_id": "bg-live-1", "timeout_seconds": 1}
                )
            self.assertFalse(is_err)
            payload = json.loads(out_txt)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["timed_out"])
            self.assertEqual(payload["status"], "still_running")
            self.assertEqual(payload["job_status"], live_status)
            self.assertEqual(payload["chat_url"], "https://gemini.google.com/app/live123")
            self.assertIn("wait", payload["hint"].lower())
            self.assertNotIn("error", payload)

        for term_status in ("error", "cancelled"):
            with mock.patch.object(
                autopilot,
                "wait_job",
                return_value={
                    "ok": False,
                    "job_id": "bg-term-1",
                    "status": term_status,
                    "error": f"Job {term_status}",
                },
            ):
                out_txt, is_err = self.mcp_server._handle_jobs_tool(
                    {"action": "wait", "job_id": "bg-term-1"}
                )
            self.assertTrue(is_err)
            self.assertEqual(json.loads(out_txt)["status"], term_status)

    def test_v2101_legacy_timeout_upgrade_volume_scaling_and_flat_files(self) -> None:
        import bridge  # noqa: E402

        cfg = autopilot.load_autopilot_config()
        # files/diff with High thinking or Neon/Carbon defaults to 360s
        self.assertEqual(
            autopilot.resolve_model_routing(
                cfg, model="4 Hydrogen", thinking="High", files=["a.py"]
            ),
            ("4 Hydrogen", "High", 360),
        )
        self.assertEqual(
            autopilot.resolve_model_routing(
                cfg, model="4 Carbon", thinking="Low", diff=True
            ),
            ("4 Carbon", "Low", 360),
        )

        # Create a 192 KiB file under project -> 360 + 2*60 = 480s
        proj_dir = self.tmp_root / "vol_proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        big_file = proj_dir / "big_input.py"
        big_file.write_bytes(b"x" * (192 * 1024))
        self.assertEqual(
            autopilot.compute_volume_aware_timeout(360, files=["big_input.py"], project=str(proj_dir)),
            480,
        )
        huge_file = proj_dir / "huge_input.py"
        huge_file.write_bytes(b"y" * (2 * 1024 * 1024))
        self.assertEqual(
            autopilot.compute_volume_aware_timeout(360, files=["huge_input.py"], project=str(proj_dir)),
            900,
        )

        fake_proc = mock.MagicMock(pid=777777)
        fake_proc.poll.return_value = 0
        with mock.patch("subprocess.Popen", return_value=fake_proc):
            disp_legacy = autopilot.spawn_background_job(
                prompt="Legacy Carbon High with big file",
                model="4 Carbon",
                thinking="High",
                project=str(proj_dir),
                files=["big_input.py"],
                dedup_window_s=0,
            )
            disp_explicit = autopilot.spawn_background_job(
                prompt="Explicit timeout preserved",
                model="4 Neon",
                thinking="XHigh",
                timeout_seconds=750,
                dedup_window_s=0,
            )
        self.assertTrue(disp_legacy["dispatched"])
        self.assertTrue(disp_explicit["dispatched"])

        legacy_id = disp_legacy["job_id"]
        legacy_path = autopilot._job_file_path(legacy_id)

        # Simulate stale v2.9.0 parent stamping 240 without timeout_source
        def _stamp_legacy(rec: Dict[str, Any]) -> None:
            rec["timeout_seconds"] = 240
            rec.pop("timeout_source", None)

        autopilot._mutate_job(legacy_path, _stamp_legacy)

        explicit_id = disp_explicit["job_id"]
        explicit_rec = autopilot.get_job(explicit_id)
        assert explicit_rec is not None
        self.assertEqual(explicit_rec["timeout_source"], "explicit")
        self.assertEqual(explicit_rec["timeout_seconds"], 750)

        captured_ns: List[argparse.Namespace] = []

        def _fake_cmd_run(ns: argparse.Namespace) -> Dict[str, Any]:
            captured_ns.append(ns)
            return {"status": "OK", "task_id": "t-vol", "channel": "cdp", "result_md": "OK"}

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run):
            rc1 = autopilot._execute_worker_job(legacy_id)
            rc2 = autopilot._execute_worker_job(explicit_id)
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)
        self.assertEqual(captured_ns[0].timeout, 540)
        self.assertEqual(captured_ns[0].files, ["big_input.py"])
        self.assertEqual(captured_ns[1].timeout, 750)

    def test_v2101_execute_worker_preserves_partial_on_timeout(self) -> None:
        import bridge  # noqa: E402

        fake_proc = mock.MagicMock(pid=777778)
        fake_proc.poll.return_value = 0
        with mock.patch("subprocess.Popen", return_value=fake_proc):
            disp = autopilot.spawn_background_job(
                prompt="Timeout with partial markdown",
                model="4 Neon",
                thinking="XHigh",
                dedup_window_s=0,
            )
        self.assertTrue(disp["dispatched"])
        job_id = disp["job_id"]

        outbox_dir = self.bridge_root / "02_OUTBOX"
        outbox_dir.mkdir(parents=True, exist_ok=True)
        task_id = "20261205_partial_test"
        partial_file = outbox_dir / f"{task_id}.partial.md"
        partial_file.write_text("# Partial\n\nhello", encoding="utf-8")
        long_partial = "A" * 5000

        def _raise_bridge_timeout(_ns: argparse.Namespace) -> Dict[str, Any]:
            raise bridge.BridgeTimeoutError(
                "Timed out mid-stream while Gemini was still generating",
                partial_md=long_partial,
                partial_chars=len(long_partial),
                chat_url="https://gemini.google.com/app/partial-chat",
                timeout_s=360,
                task_id=task_id,
            )

        with mock.patch.object(bridge, "cmd_run", side_effect=_raise_bridge_timeout):
            rc = autopilot._execute_worker_job(job_id)
        self.assertEqual(rc, 1)

        rec = autopilot.get_job(job_id)
        assert rec is not None
        self.assertEqual(rec["status"], "error")
        self.assertEqual(rec["partial_chars"], 5000)
        self.assertEqual(len(rec["partial_preview"]), 4000)
        self.assertEqual(Path(rec["partial_path"]).resolve(), partial_file.resolve())

        waited = autopilot.wait_job(job_id, timeout_s=0.2)
        self.assertFalse(waited["ok"])
        self.assertEqual(waited["partial_chars"], 5000)
        self.assertEqual(len(waited["partial_preview"]), 4000)
        self.assertEqual(Path(waited["partial_path"]).resolve(), partial_file.resolve())

    def test_v2101_prune_old_jobs_sidecars_and_wait_stat_cache(self) -> None:
        import fcntl as _fcntl

        jdir = autopilot.jobs_dir()
        jdir.mkdir(parents=True, exist_ok=True)

        # 1) Expired job with unheld .lock and .chat_url -> all 3 removed
        unheld_json = jdir / "bg-expired-unheld.json"
        unheld_chat = jdir / "bg-expired-unheld.chat_url"
        unheld_lock = jdir / "bg-expired-unheld.lock"
        unheld_json.write_text('{"job_id":"bg-expired-unheld","status":"done"}', encoding="utf-8")
        unheld_chat.write_text("https://gemini.google.com/app/old1\n", encoding="utf-8")
        unheld_lock.write_text("", encoding="utf-8")
        old_ts = time.time() - (autopilot.JOB_TTL_SECONDS + 120)
        os.utime(unheld_json, (old_ts, old_ts))

        # 2) Expired job with held .lock -> .json & .chat_url removed, held .lock kept
        held_json = jdir / "bg-expired-held.json"
        held_chat = jdir / "bg-expired-held.chat_url"
        held_lock = jdir / "bg-expired-held.lock"
        held_json.write_text('{"job_id":"bg-expired-held","status":"done"}', encoding="utf-8")
        held_chat.write_text("https://gemini.google.com/app/old2\n", encoding="utf-8")
        held_fd = os.open(str(held_lock), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _fcntl.flock(held_fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            os.utime(held_json, (old_ts, old_ts))
            autopilot._prune_old_jobs()
            self.assertFalse(unheld_json.exists())
            self.assertFalse(unheld_chat.exists())
            self.assertFalse(unheld_lock.exists())
            self.assertFalse(held_json.exists())
            self.assertFalse(held_chat.exists())
            self.assertTrue(held_lock.exists())
        finally:
            try:
                _fcntl.flock(held_fd, _fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(held_fd)

        # 3) MAX_JOB_FILES eviction also removes .chat_url and unheld .lock
        evict_ids = ["bg-evict-1", "bg-evict-2", "bg-evict-3"]
        base_ts = time.time() - 100.0
        for idx, eid in enumerate(evict_ids):
            ej = jdir / f"{eid}.json"
            ec = jdir / f"{eid}.chat_url"
            el = jdir / f"{eid}.lock"
            ej.write_text(json.dumps({"job_id": eid, "status": "done"}), encoding="utf-8")
            ec.write_text(f"https://gemini.google.com/app/{eid}\n", encoding="utf-8")
            el.write_text("", encoding="utf-8")
            os.utime(ej, (base_ts + idx * 10.0, base_ts + idx * 10.0))
        with mock.patch.object(autopilot, "MAX_JOB_FILES", 2):
            autopilot._prune_old_jobs()
        self.assertFalse((jdir / "bg-evict-1.json").exists())
        self.assertFalse((jdir / "bg-evict-1.chat_url").exists())
        self.assertFalse((jdir / "bg-evict-1.lock").exists())
        self.assertTrue((jdir / "bg-evict-2.json").exists())
        self.assertTrue((jdir / "bg-evict-3.json").exists())

        # 4) wait_job skips redundant JSON re-parse when mtime_ns/inode is unchanged
        wait_id = "bg-stat-cache-1"
        wait_json = autopilot._job_file_path(wait_id)
        autopilot._atomic_write_json(
            wait_json,
            {
                "job_id": wait_id,
                "status": "running",
                "pid": os.getpid(),
                "created_at_ts": time.time(),
            },
        )
        with mock.patch.object(
            autopilot,
            "_read_job_file",
            wraps=autopilot._read_job_file,
        ) as spy_read:
            res = autopilot.wait_job(wait_id, timeout_s=0.35, poll_interval=0.05)
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["status"], "running")
        self.assertEqual(spy_read.call_count, 1)

    def test_c8_unknown_tool_returns_dynamic_tools_and_close_match_hint(self) -> None:
        valid_tools = [t["name"] for t in self.mcp_server.TOOL_DEFINITIONS]
        resp = self.mcp_server.handle_jsonrpc_message({
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {"name": "bridge_run", "arguments": {}},
        })
        assert resp is not None
        self.assertEqual(resp["error"]["code"], -32602)
        msg = resp["error"]["message"]
        self.assertIn("Unknown tool: bridge_run", msg)
        self.assertIn("Did you mean 'run'?", msg)
        for tname in valid_tools:
            self.assertIn(tname, msg)

        resp_prefixed = self.mcp_server.handle_jsonrpc_message({
            "jsonrpc": "2.0",
            "id": 100,
            "method": "tools/call",
            "params": {"name": "mcp_agy-gemini-bridge_bridge_usage", "arguments": {}},
        })
        assert resp_prefixed is not None
        self.assertEqual(resp_prefixed["error"]["code"], -32602)
        self.assertIn("Did you mean 'usage'?", resp_prefixed["error"]["message"])

        resp_far = self.mcp_server.handle_jsonrpc_message({
            "jsonrpc": "2.0",
            "id": 101,
            "method": "tools/call",
            "params": {"name": "zzz_totally_unknown", "arguments": {}},
        })
        assert resp_far is not None
        self.assertEqual(resp_far["error"]["code"], -32602)
        for tname in valid_tools:
            self.assertIn(tname, resp_far["error"]["message"])

    def test_g3_protocol_2025_11_25_and_error_hint_formatting(self) -> None:
        init_resp = self.mcp_server.handle_jsonrpc_message({
            "jsonrpc": "2.0",
            "id": 200,
            "method": "initialize",
            "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "agy-cli", "version": "3.2.0"}},
        })
        assert init_resp is not None
        self.assertEqual(init_resp["result"]["protocolVersion"], "2025-11-25")

        unk_resp = self.mcp_server.handle_jsonrpc_message({
            "jsonrpc": "2.0",
            "id": 201,
            "method": "tools/call",
            "params": {"name": "bridge_run", "arguments": {}},
        })
        assert unk_resp is not None
        self.assertIn("Did you mean 'run'?", unk_resp["error"]["message"])
        self.assertIn("Hint:", unk_resp["error"]["message"])

        for req_id, tool_name, tool_args in (
            (202, "run", {}),
            (203, "jobs", {"action": "status"}),
            (204, "autopilot", {"action": "bogus"}),
        ):
            resp = self.mcp_server.handle_jsonrpc_message({
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": tool_args},
            })
            assert resp is not None
            self.assertTrue(resp["result"]["isError"])
            err_text = resp["result"]["content"][0]["text"]
            hint_lines = [ln for ln in err_text.splitlines() if ln.startswith("Hint:")]
            self.assertEqual(len(hint_lines), 1, f"Expected single-line Hint in {err_text!r}")

    def test_all_tiers_default_neon_xhigh_and_hydrogen_keeps_high(self) -> None:
        for tt in ("research", "content-draft", "design-canvas", "data-analysis", "architecture", "blind-audit"):
            m, th, tmo = autopilot.resolve_model_routing({}, task_type=tt)
            self.assertEqual((m, th, tmo), ("4 Neon", "XHigh", 420), tt)
        self.assertEqual(autopilot.resolve_model_routing({}, model="4 Hydrogen"), ("4 Hydrogen", "High", 240))
        for tier, extra, expected in (
            ("everyday", {}, ("4 Hydrogen", "High")),
            ("research", {}, ("4 Hydrogen", "High")),
            ("research", {"repo_planning": True}, ("4 Neon", "XHigh")),
            ("everyday", {"execution_writing": True}, ("4 Hydrogen", "High")),
            ("heavy", {"repo_planning": True}, ("4 Neon", "XHigh")),
            ("everyday", {"model": "4 Neon"}, ("4 Neon", "XHigh")),
        ):
            plan = autopilot.evaluate_predispatch_plan(
                "Analyze trade-offs of distributed consensus protocols in detail.",
                tier=tier,
                chrome_ready=True,
                local_llm_healthy=False,
                **extra,
            )
            self.assertTrue(plan["dispatch"], (tier, extra, plan))
            self.assertEqual((plan["model"], plan["thinking"]), expected, (tier, extra))
        plan_h = autopilot.evaluate_predispatch_plan(
            "Explain TCP vs UDP.",
            tier="everyday",
            chrome_ready=True,
            local_llm_healthy=False,
            model="4 Hydrogen",
        )
        self.assertEqual((plan_h["model"], plan_h["thinking"]), ("4 Hydrogen", "High"))

    def test_b27_worker_forwards_explicit_flags_and_correlation_ids(self) -> None:
        import bridge  # noqa: E402

        fake_proc = mock.MagicMock(pid=777791)
        fake_proc.poll.return_value = 0
        with mock.patch("subprocess.Popen", return_value=fake_proc):
            disp_exp = autopilot.spawn_background_job(
                prompt="Explain TCP vs UDP.",
                model="4 Hydrogen",
                thinking=None,
                timeout_seconds=321,
                pool="web-gemini",
                source="autopilot_hook",
                decision_id="dec-b27-1",
                trigger_id="trig-b27-1",
                session_hash="sess-b27-1",
                offload_id="off-b27-1",
                attempt_id="att-b27-1",
                caller_kind="coordinator",
                dedup_window_s=0,
            )
            disp_def = autopilot.spawn_background_job(
                prompt="Audit consensus edge cases",
                model=None,
                thinking=None,
                dedup_window_s=0,
            )
        self.assertTrue(disp_exp["dispatched"])
        self.assertTrue(disp_def["dispatched"])

        rec_exp = autopilot.get_job(disp_exp["job_id"])
        rec_def = autopilot.get_job(disp_def["job_id"])
        assert rec_exp is not None and rec_def is not None
        self.assertTrue(rec_exp["model_explicit"])
        self.assertFalse(rec_exp["thinking_explicit"])
        self.assertEqual(rec_exp["caller_kind"], "coordinator")
        self.assertEqual(rec_exp["timeout_source"], "explicit")
        self.assertFalse(rec_def["model_explicit"])
        self.assertFalse(rec_def["thinking_explicit"])

        seen_ns: List[argparse.Namespace] = []

        def _fake_cmd_run(ns: argparse.Namespace) -> Dict[str, Any]:
            seen_ns.append(ns)
            return {"status": "OK", "task_id": "t-b27", "channel": "cdp", "result_md": "OK"}

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run):
            rc1 = autopilot._execute_worker_job(disp_exp["job_id"])
            rc2 = autopilot._execute_worker_job(disp_def["job_id"])
        self.assertEqual(rc1, 0)
        self.assertEqual(rc2, 0)

        ns1, ns2 = seen_ns[0], seen_ns[1]
        self.assertTrue(ns1.timeout_explicit)
        self.assertEqual(ns1.timeout, 321)
        self.assertTrue(ns1.model_explicit)
        self.assertFalse(ns1.thinking_explicit)
        self.assertEqual(ns1.pool, "web-gemini")
        self.assertEqual(ns1.source, "autopilot_hook")
        self.assertEqual(ns1.caller_kind, "coordinator")
        self.assertEqual(
            bridge._extract_correlation_kwargs(ns1),
            {
                "trigger_id": "trig-b27-1",
                "decision_id": "dec-b27-1",
                "session_hash": "sess-b27-1",
                "offload_id": "off-b27-1",
                "attempt_id": "att-b27-1",
            },
        )
        self.assertTrue(ns2.timeout_explicit)
        self.assertFalse(ns2.model_explicit)
        self.assertFalse(ns2.thinking_explicit)
        self.assertEqual(ns2.source, "mcp_background")
        self.assertEqual(bridge._extract_correlation_kwargs(ns2), {})

    def test_b32_probe_existing_chrome_ready_uses_effective_max_slots_and_is_heavy(self) -> None:
        import web_relay  # noqa: E402

        with mock.patch.object(
            web_relay,
            "discover_cdp_endpoint",
            return_value={"reachable": True, "state": "http_ok", "source": "http_json_version", "port": 9222},
        ):
            with mock.patch.object(
                autopilot,
                "get_browser_slot_summary",
                return_value={
                    "max_slots": 6,
                    "effective_max_slots": 2,
                    "busy_slots": 2,
                    "free_slots": 0,
                    "all_busy": False,
                    "heavy_all_busy": False,
                    "legacy_lock_held": False,
                },
            ):
                ok_eff, info_eff = autopilot.probe_existing_chrome_ready(timeout_s=0.05)
                self.assertFalse(ok_eff)
                self.assertEqual(info_eff["reason"], "no_free_browser_slot")
                self.assertEqual(info_eff["max_parallel_tabs"], 2)

            with mock.patch.object(
                autopilot,
                "get_browser_slot_summary",
                return_value={
                    "max_slots": 6,
                    "effective_max_slots": 4,
                    "busy_slots": 1,
                    "free_slots": 3,
                    "all_busy": False,
                    "heavy_all_busy": True,
                    "legacy_lock_held": False,
                },
            ):
                ok_light, _ = autopilot.probe_existing_chrome_ready(timeout_s=0.05, is_heavy=False)
                ok_heavy, info_heavy = autopilot.probe_existing_chrome_ready(timeout_s=0.05, is_heavy=True)
                self.assertTrue(ok_light)
                self.assertFalse(ok_heavy)
                self.assertEqual(info_heavy["reason"], "no_free_browser_slot")


if __name__ == "__main__":
    unittest.main()
