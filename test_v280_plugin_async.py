#!/usr/bin/env python3
"""Deterministic unit tests for agy-gemini-bridge v2.8.0 PR #2 (plugin/async/dx)."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import agy_guard  # noqa: E402
import autopilot  # noqa: E402
import bridge  # noqa: E402
import dx_ops  # noqa: E402
import guard_ops  # noqa: E402
import mcp_server  # noqa: E402
import web_relay  # noqa: E402


class _IsolatedTmpMixin:
    def _setup_tmp(self) -> Path:
        import tempfile

        self._td = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._td.name)
        self.home_dir = self.tmp_path / "home"
        self.home_dir.mkdir(parents=True, exist_ok=True)
        self.ws_dir = self.tmp_path / "workspace"
        self.ws_dir.mkdir(parents=True, exist_ok=True)
        self.bridge_root = self.tmp_path / "bridge_work"
        self.bridge_root.mkdir(parents=True, exist_ok=True)
        self.cache_dir = self.tmp_path / "agy_guard_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "AGY_BRIDGE_ROOT": str(self.bridge_root),
                "AGY_GUARD_CACHE_DIR": str(self.cache_dir),
                "AGY_BRIDGE_SYNTHETIC": "1",
            },
            clear=False,
        )
        self._env_patch.start()
        for k in ("ANTIGRAVITY_CONVERSATION_ID", "AGY_BRIDGE_TRIGGER_ID", "AGY_BRIDGE_DECISION_ID"):
            os.environ.pop(k, None)
        return self.tmp_path

    def _teardown_tmp(self) -> None:
        self._env_patch.stop()
        self._td.cleanup()


def _write_fake_proc_node(
    proc_root: Path,
    pid: int,
    comm: str,
    ppid: int,
    starttime: str,
    cmdline_args: List[str],
) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    # Field index 19 after last ')': rest[0]=state, rest[1]=ppid, rest[2..18]=17 fields, rest[19]=starttime
    filler = ["0"] * 17
    rest = ["S", str(ppid)] + filler + [starttime, "0", "0"]
    (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(rest) + "\n", encoding="utf-8")
    (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in cmdline_args) + b"\x00")


class MultiSessionAttributionTests(_IsolatedTmpMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_tmp()

    def tearDown(self) -> None:
        self._teardown_tmp()

    def test_proc_ancestor_walk_and_non_linux_fallback(self) -> None:
        fake_proc = self.tmp_path / "proc"
        _write_fake_proc_node(fake_proc, 100, "systemd", 1, "1000", ["/lib/systemd/systemd"])
        _write_fake_proc_node(
            fake_proc,
            200,
            "agy",
            100,
            "555111",
            ["/usr/local/bin/agy", "--conversation=11112222-3333-4444-5555-666677778888"],
        )
        _write_fake_proc_node(fake_proc, 300, "sh", 200, "555222", ["/bin/sh", "-c", "hook"])

        with mock.patch("os.getppid", return_value=300):
            pid_g, st_g, conv_g = agy_guard._resolve_agy_ancestor_identity(proc_root=str(fake_proc))
            pid_m, st_m, conv_m = mcp_server._resolve_agy_ancestor_identity(proc_root=str(fake_proc))

        self.assertEqual((pid_g, st_g, conv_g), (200, "555111", "11112222-3333-4444-5555-666677778888"))
        self.assertEqual((pid_m, st_m, conv_m), (200, "555111", "11112222-3333-4444-5555-666677778888"))

        # Non-Linux / missing /proc fallback
        with mock.patch("os.getppid", return_value=4321):
            self.assertEqual(
                agy_guard._resolve_agy_ancestor_identity(proc_root=str(self.tmp_path / "missing_proc")),
                (4321, "noproc", None),
            )
            self.assertEqual(
                mcp_server._resolve_agy_ancestor_identity(proc_root=str(self.tmp_path / "missing_proc")),
                (4321, "noproc", None),
            )

    def test_two_sessions_same_workspace_zero_collision_and_nudge_decision_id(self) -> None:
        # Session A: (agy_pid=1001, starttime="70001")
        # Session B: (agy_pid=1002, starttime="70002")
        # Both share the exact same workspace cwd!
        payload_a = {
            "conversationId": "conv-alpha-1111",
            "cwd": str(self.ws_dir),
            "lastUserInput": "Compare Raft vs Paxos consensus tradeoffs and write a detailed summary",
        }
        payload_b = {
            "conversationId": "conv-beta-2222",
            "cwd": str(self.ws_dir),
            "lastUserInput": "Compare Redis vs Memcached eviction policies and write a detailed summary",
        }

        with mock.patch.object(agy_guard, "_resolve_agy_ancestor_identity", return_value=(1001, "70001", "conv-alpha-1111")):
            out_a = agy_guard.evaluate_hook("agy", "PreInvocation", payload_a)
        with mock.patch.object(agy_guard, "_resolve_agy_ancestor_identity", return_value=(1002, "70002", "conv-beta-2222")):
            out_b = agy_guard.evaluate_hook("agy", "PreInvocation", payload_b)

        smap_a_path = self.cache_dir / "session_map" / "1001_70001.json"
        smap_b_path = self.cache_dir / "session_map" / "1002_70002.json"
        self.assertTrue(smap_a_path.is_file())
        self.assertTrue(smap_b_path.is_file())

        smap_a = json.loads(smap_a_path.read_text(encoding="utf-8"))
        smap_b = json.loads(smap_b_path.read_text(encoding="utf-8"))
        self.assertEqual(smap_a["workspace_hash"], smap_b["workspace_hash"])
        self.assertNotEqual(smap_a["session_hash"], smap_b["session_hash"])
        self.assertNotEqual(smap_a["latest_decision_id"], smap_b["latest_decision_id"])

        # Rendered <SYSTEM_MESSAGE> nudge carries (decision_id=<decision_id>)
        msg_a = out_a["injectSteps"][0]["systemMessage"]["systemMessage"]
        msg_b = out_b["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(f"(decision_id={smap_a['latest_decision_id']})", msg_a)
        self.assertIn(f"(decision_id={smap_b['latest_decision_id']})", msg_b)

        # Resolve attribution independently from mcp_server for Session A vs Session B
        with mock.patch.object(mcp_server, "_resolve_agy_ancestor_identity", return_value=(1001, "70001", "conv-alpha-1111")):
            trig_a, dec_a, sh_a, off_a = mcp_server._resolve_attribution_ids(None, None)
        with mock.patch.object(mcp_server, "_resolve_agy_ancestor_identity", return_value=(1002, "70002", "conv-beta-2222")):
            trig_b, dec_b, sh_b, off_b = mcp_server._resolve_attribution_ids(None, None)

        self.assertNotEqual(trig_a, "agent-unknown")
        self.assertNotEqual(trig_b, "agent-unknown")
        self.assertNotEqual(trig_a, trig_b)
        self.assertEqual(trig_a, f"agent:{smap_a['session_hash'][:12]}")
        self.assertEqual(trig_b, f"agent:{smap_b['session_hash'][:12]}")
        self.assertEqual(dec_a, smap_a["latest_decision_id"])
        self.assertEqual(dec_b, smap_b["latest_decision_id"])
        self.assertEqual(sh_a, smap_a["session_hash"])
        self.assertEqual(sh_b, smap_b["session_hash"])
        self.assertNotEqual(off_a, off_b)

        # Stale session_map (>300s) still uses session_hash trigger_id, but mints fresh decision_id
        smap_a["updated_ts"] = time.time() - 600.0
        smap_a_path.write_text(json.dumps(smap_a), encoding="utf-8")
        with mock.patch.object(mcp_server, "_resolve_agy_ancestor_identity", return_value=(1001, "70001", "conv-alpha-1111")):
            trig_stale, dec_stale, _, _ = mcp_server._resolve_attribution_ids(None, None)
        self.assertEqual(trig_stale, f"agent:{smap_a['session_hash'][:12]}")
        self.assertNotEqual(dec_stale, smap_a["latest_decision_id"])

    def test_attribution_fallback_priority_and_env_non_mutation(self) -> None:
        # Priority 2: /proc/<agy_pid>/cmdline --conversation
        with mock.patch.object(mcp_server, "_resolve_agy_ancestor_identity", return_value=(9001, "8888", "abcd1234-ef56")):
            trig2, dec2, sh2, _ = mcp_server._resolve_attribution_ids(None, None)
        self.assertEqual(trig2, "agent:abcd1234")
        self.assertIsNone(sh2)
        self.assertTrue(len(dec2) == 16)

        # Priority 3: ANTIGRAVITY_CONVERSATION_ID env var
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "ef998877-0000"}):
            with mock.patch.object(mcp_server, "_resolve_agy_ancestor_identity", return_value=(9002, "noproc", None)):
                trig3, _, _, _ = mcp_server._resolve_attribution_ids(None, None)
        self.assertEqual(trig3, "agent:ef998877")

        # Priority 4: fallback agent-unknown
        with mock.patch.object(mcp_server, "_resolve_agy_ancestor_identity", return_value=(9003, "noproc", None)):
            trig4, dec4, _, _ = mcp_server._resolve_attribution_ids(None, None)
        self.assertEqual(trig4, "agent-unknown")
        self.assertTrue(len(dec4) == 16)

        # _handle_run_tool passes correlation IDs without mutating global os.environ
        captured_env: Dict[str, Any] = {}

        def _fake_cmd_run(ns: Any) -> Dict[str, Any]:
            captured_env["trigger"] = os.environ.get("AGY_BRIDGE_TRIGGER_ID")
            captured_env["decision"] = os.environ.get("AGY_BRIDGE_DECISION_ID")
            captured_env["offload"] = os.environ.get("AGY_BRIDGE_OFFLOAD_ID")
            captured_env["ns_trigger"] = getattr(ns, "trigger_id", None)
            return {"status": "OK", "task_id": "t-env-1", "channel": "cdp", "result_md": "ok"}

        with mock.patch.object(mcp_server, "_resolve_agy_ancestor_identity", return_value=(9001, "8888", "abcd1234-ef56")):
            with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run):
                _, is_err = mcp_server._handle_run_tool({"prompt": "Hello world"})
        self.assertFalse(is_err)
        self.assertEqual(captured_env["trigger"], "agent:abcd1234")
        self.assertEqual(captured_env["ns_trigger"], "agent:abcd1234")
        self.assertTrue(captured_env["decision"])
        self.assertTrue(captured_env["offload"])
        self.assertIsNone(os.environ.get("AGY_BRIDGE_TRIGGER_ID"))
        self.assertIsNone(os.environ.get("AGY_BRIDGE_OFFLOAD_ID"))


class McpAutoPromoteAndEarlyChatUrlTests(_IsolatedTmpMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_tmp()

    def tearDown(self) -> None:
        self._teardown_tmp()

    def test_lock_busy_fast_fail_queues_async(self) -> None:
        state_dir = self.bridge_root / "00_STATE"
        state_dir.mkdir(parents=True, exist_ok=True)
        lock_file = state_dir / "browser_harness.lock"
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with mock.patch.dict(
                os.environ,
                {
                    "AGY_BRIDGE_LOCK_FAST_FAIL_S": "0.05",
                    "AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE": "1",
                },
            ):
                with mock.patch.object(
                    autopilot,
                    "spawn_background_job",
                    return_value={"dispatched": True, "job_id": "bg-busy-123"},
                ) as spy_spawn:
                    out_txt, is_err = mcp_server._handle_run_tool({"prompt": "Analyze architecture"})
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

        self.assertFalse(is_err)
        self.assertEqual(spy_spawn.call_count, 1)
        payload = json.loads(out_txt)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "queued_async")
        self.assertEqual(payload["reason"], "browser_busy")
        self.assertEqual(payload["job_id"], "bg-busy-123")
        self.assertIn("bridge_jobs", payload["hint"])

    def test_sync_budget_exceeded_promotes_without_killing_and_fast_returns_markdown(self) -> None:
        # 1. Slow job exceeds 0.05s sync budget -> promoted_to_async without cancel_job
        with mock.patch.dict(
            os.environ,
            {
                "AGY_BRIDGE_MCP_SYNC_BUDGET_S": "0.05",
                "AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE": "1",
            },
        ):
            with mock.patch.object(
                autopilot,
                "spawn_background_job",
                return_value={"dispatched": True, "job_id": "bg-slow-1"},
            ):
                with mock.patch.object(
                    autopilot,
                    "wait_job",
                    return_value={"ok": False, "timed_out": True, "job_id": "bg-slow-1", "status": "running"},
                ) as spy_wait:
                    with mock.patch.object(autopilot, "cancel_job") as spy_cancel:
                        out_txt, is_err = mcp_server._handle_run_tool({"prompt": "Deep research question"})

        self.assertFalse(is_err)
        self.assertEqual(spy_cancel.call_count, 0)
        self.assertEqual(spy_wait.call_count, 1)
        data = json.loads(out_txt)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "promoted_to_async")
        self.assertEqual(data["reason"], "sync_budget_exceeded")
        self.assertEqual(data["job_id"], "bg-slow-1")

        # 2. Fast completion returns transparent Markdown result
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE": "1"}):
            with mock.patch.object(
                autopilot,
                "spawn_background_job",
                return_value={"dispatched": True, "job_id": "bg-fast-1"},
            ):
                with mock.patch.object(
                    autopilot,
                    "wait_job",
                    return_value={
                        "ok": True,
                        "job_id": "bg-fast-1",
                        "status": "done",
                        "task_id": "task-fast-1",
                        "channel": "browser-harness",
                        "model": "4 Hydrogen",
                        "thinking": "High",
                        "elapsed_ms": 88,
                        "result_text": "Transparent Markdown Answer",
                    },
                ):
                    md_txt, md_err = mcp_server._handle_run_tool({"prompt": "Explain CAP theorem"})

        self.assertFalse(md_err)
        self.assertTrue(md_txt.startswith("[agy-bridge] task_id=task-fast-1"))
        self.assertIn("Transparent Markdown Answer", md_txt)

    def test_web_relay_early_chat_url_capture_and_syntax(self) -> None:
        script = web_relay._build_browser_harness_relay_script(
            task_id="t-chat-1",
            task_text="Hello",
        )
        # Generated script must compile cleanly
        compile(script, "<browser_harness_relay_script>", "exec")
        self.assertIn("captured_chat_url", script)
        self.assertIn("/app/[A-Za-z0-9_-]{6,}", script)
        self.assertIn("AGY_BRIDGE_CHAT_URL_FILE", script)

        # Verify _persist_chat_url logic extracted from script atomically writes file
        chat_url_file = self.tmp_path / "job.chat_url"
        ns: Dict[str, Any] = {}
        marker = "def _infer_target_url"
        header_code = script.split(marker, 1)[0]
        exec(compile(header_code, "<relay_header>", "exec"), ns)
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_CHAT_URL_FILE": str(chat_url_file)}):
            ns["_persist_chat_url"]("https://gemini.google.com/app/abc123def456")
        self.assertTrue(chat_url_file.is_file())
        self.assertEqual(chat_url_file.read_text(encoding="utf-8").strip(), "https://gemini.google.com/app/abc123def456")


class DoctorPluginDriftAndStaleMcpTests(_IsolatedTmpMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_tmp()

    def tearDown(self) -> None:
        self._teardown_tmp()

    def test_doctor_detects_plugin_sha256_drift_as_warn(self) -> None:
        plugin_dir = self.home_dir / guard_ops.PLUGIN_INSTALL_REL
        scripts_dir = plugin_dir / "scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "plugin.json").write_text(
            json.dumps({"name": "agy-gemini-bridge", "version": dx_ops.DX_OPS_VERSION}),
            encoding="utf-8",
        )
        (plugin_dir / "mcp_config.json").write_text(
            json.dumps({"mcpServers": {"bridge": {"command": "python3"}}}),
            encoding="utf-8",
        )
        (plugin_dir / "hooks.json").write_text(
            json.dumps({"agy-gemini-bridge-guard": {}}),
            encoding="utf-8",
        )
        # Copy matching mcp_server.py, but introduce drift in agy_guard.py
        (scripts_dir / "mcp_server.py").write_text(
            (REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (scripts_dir / "agy_guard.py").write_text("# drifted guard copy\n", encoding="utf-8")

        with mock.patch.object(
            web_relay,
            "browser_status",
            return_value={
                "cdp_reachable": False,
                "existing_chrome": {"reachable": False, "state": "none"},
                "browser_harness": {"installed": False},
                "browser_harness_status": {"daemon_alive": False, "usable": False},
                "host_devtools_active_port": {"exists": False},
            },
        ):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                rep = dx_ops.run_doctor(
                    offline=True,
                    workspace=str(self.ws_dir),
                    repo_root=REPO_ROOT,
                )

        plug = rep["checks_by_id"]["agy_plugin"]
        self.assertEqual(plug["status"], "WARN")
        self.assertFalse(plug["data"]["version_mismatch"])
        self.assertEqual(plug["data"]["drifted_files"], ["agy_guard.py"])
        self.assertIn("agy_guard.py", plug["detail"])
        self.assertIn("install.sh", plug["detail"])

    def test_doctor_stale_mcp_processes_warn_and_pass(self) -> None:
        fake_repo = self.tmp_path / "repo"
        fake_repo.mkdir(parents=True, exist_ok=True)
        now = time.time()
        (fake_repo / "bridge.py").write_text("# bridge\n", encoding="utf-8")
        (fake_repo / "autopilot.py").write_text("# autopilot\n", encoding="utf-8")
        os.utime(fake_repo / "bridge.py", (now - 100.0, now - 100.0))
        os.utime(fake_repo / "autopilot.py", (now - 50.0, now - 50.0))

        fake_proc = self.tmp_path / "proc"
        fake_proc.mkdir(parents=True, exist_ok=True)
        btime = int(now - 3600)
        (fake_proc / "stat").write_text(f"cpu 0 0 0 0\nbtime {btime}\n", encoding="utf-8")

        # PID 41001: started at btime + 10s (stale relative to code_mtime = now - 50s)
        _write_fake_proc_node(
            fake_proc,
            41001,
            "python3",
            1,
            "1000",  # 1000 ticks @ 100Hz = 10s after btime
            ["python3", "-B", "/tmp/mounted/scripts/mcp_server.py"],
        )
        # PID 41002: started at btime + 3590s (fresh, newer than code_mtime)
        _write_fake_proc_node(
            fake_proc,
            41002,
            "python3",
            1,
            "359000",  # 3590s after btime = now - 10s
            ["python3", "-B", "/tmp/mounted/scripts/mcp_server.py"],
        )

        with mock.patch("os.sysconf", return_value=100):
            chk_warn = dx_ops._check_stale_mcp_processes(fake_repo, proc_root=fake_proc)
        self.assertEqual(chk_warn["status"], "WARN")
        self.assertEqual(chk_warn["data"]["stale_count"], 1)
        self.assertEqual(chk_warn["data"]["stale_pids"], [41001])
        self.assertEqual(chk_warn["data"]["running_count"], 2)

        # Remove stale PID -> PASS
        for child in (fake_proc / "41001").iterdir():
            child.unlink()
        (fake_proc / "41001").rmdir()
        with mock.patch("os.sysconf", return_value=100):
            chk_pass = dx_ops._check_stale_mcp_processes(fake_repo, proc_root=fake_proc)
        self.assertEqual(chk_pass["status"], "PASS")
        self.assertEqual(chk_pass["data"]["stale_count"], 0)
        self.assertEqual(chk_pass["data"]["running_count"], 1)


if __name__ == "__main__":
    unittest.main()
