#!/usr/bin/env python3
"""Regression, safety, concurrency, and transport tests for Phase 1-3 10x upgrades."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import brain_handoff  # noqa: E402
import bridge  # noqa: E402
import github_mcp  # noqa: E402
import relay_daemon  # noqa: E402
import web_relay  # noqa: E402


class Phase1RelayScriptSafetyTests(unittest.TestCase):
    def test_ego_and_warm_scripts_guard_error_length_and_slice_eval(self) -> None:
        ego_js = web_relay._build_ego_browser_relay_script(
            task_id="arch_01",
            task_text="Prompt",
            attachments=[],
            assets_out_dir="",
            gemini_url=web_relay.DEFAULT_GEMINI_URL,
            candidates=["4 Neon", "4 Carbon"],
            thinking="XHigh",
            timeout=240,
        )
        warm_js = relay_daemon._build_warm_pool_worker_script(
            worker_sock_path="/tmp/test.sock",
            task_space_name="agy-bridge-warm-pool",
            pool_size=2,
            default_gemini_url=web_relay.DEFAULT_GEMINI_URL,
        )
        for label, src in (("ego", ego_js), ("warm", warm_js)):
            self.assertIn("t.length < 280", src, msg=label)
            self.assertIn("Math.min(8000", src, msg=label)
            self.assertIn("150000", src, msg=label)
            self.assertIn("Result:", src, msg=label)
            self.assertIn("NEW_CHAT_SELECTORS" if label == "warm" else "MutationObserver", src, msg=label)


class SmartPayloadAndBundleTests(unittest.TestCase):
    def test_single_bundle_redacts_secrets_and_rejects_excluded_or_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            f1 = tdir / "a.py"
            f2 = tdir / "b.txt"
            f1.write_text('API_KEY = "sk-proj-1234567890abcdefghijklmnop"\n', encoding="utf-8")
            f2.write_text("line one\n", encoding="utf-8")
            bundle_path = bridge._create_single_bundle_attachment("t_bundle_1", [f1, f2], tdir)
            bundled = bundle_path.read_text(encoding="utf-8")
            self.assertIn("=== FILE 1: a.py ===", bundled)
            self.assertIn("=== FILE 2: b.txt ===", bundled)
            self.assertNotIn("sk-proj-1234567890abcdefghijklmnop", bundled)
            self.assertIn("[REDACTED", bundled)

            env_file = tdir / ".env"
            env_file.write_text("SECRET=1\n", encoding="utf-8")
            with self.assertRaises(bridge.BridgeError):
                bridge._create_single_bundle_attachment("t_bundle_2", [env_file], tdir)

            bin_file = tdir / "blob.dat"
            bin_file.write_bytes(b"\x00\x01\x02binary")
            with self.assertRaises(bridge.BridgeError):
                bridge._create_single_bundle_attachment("t_bundle_3", [bin_file], tdir)


class WarmPoolFailClosedAndFallbackTests(unittest.TestCase):
    def test_warm_pool_auth_and_upload_errors_fail_closed_without_cold_fallback(self) -> None:
        with mock.patch.object(bridge, "_should_use_warm_pool", return_value=True), mock.patch.object(
            web_relay,
            "relay_via_ego_browser",
            side_effect=AssertionError("Must never fall back on auth/upload error"),
        ):
            with mock.patch.object(
                relay_daemon,
                "relay_via_warm_pool",
                side_effect=relay_daemon.RelayDaemonAuthError("signin_required"),
            ):
                with self.assertRaises(bridge.BridgeError) as ctx_auth:
                    bridge._relay_via_ego_browser(
                        "t_auth", "hello", None, (), None, web_relay.DEFAULT_GEMINI_URL
                    )
                self.assertIn("AUTH_ERROR", str(ctx_auth.exception))

            with mock.patch.object(
                relay_daemon,
                "relay_via_warm_pool",
                side_effect=relay_daemon.RelayDaemonUploadError("UPLOAD_ERROR:chip_timeout"),
            ):
                with self.assertRaises(bridge.BridgeUploadError):
                    bridge._relay_via_ego_browser(
                        "t_up", "hello", None, (), None, web_relay.DEFAULT_GEMINI_URL
                    )

    def test_warm_pool_transient_error_falls_back_to_cold_unless_strict(self) -> None:
        cold_calls = []

        def fake_cold(**kwargs):
            cold_calls.append(kwargs)
            return {
                "result_md": f"# Result: {kwargs['task_id']}\n\nCold fallback ok.",
                "selected_model": "4 Carbon",
                "fallback_used": False,
                "latency_s": 1.2,
                "saved_assets": [],
            }

        with mock.patch.object(bridge, "_should_use_warm_pool", return_value=True), mock.patch.object(
            relay_daemon,
            "relay_via_warm_pool",
            side_effect=relay_daemon.RelayDaemonError("socket unavailable", error_code="DAEMON_UNAVAILABLE"),
        ), mock.patch.object(web_relay, "relay_via_ego_browser", side_effect=fake_cold):
            md, meta = bridge._relay_via_ego_browser(
                "t_fb", "hello", None, (), None, web_relay.DEFAULT_GEMINI_URL
            )
            self.assertIn("Cold fallback ok.", md)
            self.assertEqual(meta["selected_model"], "4 Carbon")
            self.assertEqual(len(cold_calls), 1)

            with self.assertRaises(bridge.BridgeError):
                bridge._relay_via_ego_browser(
                    "t_strict",
                    "hello",
                    None,
                    (),
                    None,
                    web_relay.DEFAULT_GEMINI_URL,
                    strict_warm_pool=True,
                )


class FastRunFanoutAndAsyncSyncTests(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> dict:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(out.getvalue())

    def test_run_inline_fanout_scoped_leases_and_async_sync_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "bridge"
            repo = Path(tmp) / "sample_repo"
            repo.mkdir(parents=True)
            (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

            self._run_cli(["init", "--bridge-root", str(root), "--no-sync"])

            def fake_warm(**kwargs):
                return {
                    "result_md": f"# Result: {kwargs['task_id']}\n\nFast warm response.",
                    "selected_model": kwargs.get("model", "4 Carbon"),
                    "fallback_used": False,
                    "warm_pool": True,
                    "spa_reset_used": True,
                    "model_skipped": True,
                    "tab_id": "p1",
                    "timing_ms": {"new_chat_ms": 180, "model_ms": 12, "llm_and_wait_ms": 400},
                    "latency_s": 0.61,
                    "saved_assets": [],
                }

            with mock.patch.dict(
                os.environ,
                {
                    "HOME": tmp,
                    "AGY_BRIDGE_BROWSER_POLICY": "warm-pool",
                    "AGY_BRIDGE_NO_LAUNCH": "0",
                    "AGY_BRIDGE_AUTO_WARM": "0",
                },
            ), mock.patch.object(bridge, "_playwright_available", return_value=False), mock.patch.object(
                bridge, "_is_cdp_reachable", return_value=False
            ), mock.patch.object(
                bridge.web_relay, "is_browser_harness_available", return_value=False
            ), mock.patch.object(
                bridge.web_relay, "is_ego_browser_available", return_value=True
            ), mock.patch.object(
                bridge, "_should_use_warm_pool", return_value=True
            ), mock.patch.object(
                bridge, "_has_configured_rclone_remote", return_value=True
            ), mock.patch.object(
                bridge.shutil, "which", return_value="/usr/bin/rclone"
            ), mock.patch.object(
                bridge.relay_daemon, "relay_via_warm_pool", side_effect=fake_warm
            ):
                # 1) Single-command `run` with <=24KB snapshot -> zero upload (inline) + scoped lease + async sync queue
                res = self._run_cli([
                    "run", "--bridge-root", str(root), "--async-sync", "--synthetic",
                    "--type", "research", "--title", "Inline speed test",
                    "--project", str(repo), "--model", "4 Carbon", "--thinking", "Low",
                    "--instructions", "Summarize add().",
                ])
                self.assertEqual(res["transport"], "inline")
                self.assertEqual(res["attachment_mode"], "inline")
                self.assertTrue(res["warm_pool"])
                self.assertTrue(res["spa_reset_used"])
                self.assertTrue(res["sync_queued"])
                self.assertEqual(json.loads((root / "00_STATE" / "LEASE.json").read_text())["holder"], "idle")
                scoped_lease = json.loads(Path(res["task_lease_path"]).read_text())
                self.assertEqual(scoped_lease["holder"], "idle")
                self.assertEqual(scoped_lease["scope"], "task")

                # 2) `fanout` with 3 concurrent tasks
                specs_file = Path(tmp) / "specs.json"
                specs_file.write_text(json.dumps([
                    {"type": "research", "title": "F1", "instructions": "Task 1", "synthetic": True},
                    {"type": "research", "title": "F2", "instructions": "Task 2", "synthetic": True},
                    {"type": "research", "title": "F3", "instructions": "Task 3", "synthetic": True},
                ]), encoding="utf-8")
                fan_res = self._run_cli([
                    "fanout", "--bridge-root", str(root), "--no-sync", "--synthetic",
                    "--specs", str(specs_file), "--concurrency", "3",
                ])
                self.assertEqual(fan_res["status"], "OK")
                self.assertEqual(fan_res["succeeded"], 3)
                manifest = json.loads((root / "00_STATE" / "MANIFEST.json").read_text())
                self.assertEqual(manifest["completed_tasks"], 4)

            # 3) `sync-worker run-once` drains queued jobs cleanly
            st_before = self._run_cli(["sync-worker", "--bridge-root", str(root), "status"])
            self.assertEqual(st_before["pending_jobs"], 1)
            with mock.patch.object(bridge, "_rclone_mkdir"), mock.patch.object(
                bridge, "_rclone_copy_dir"
            ), mock.patch.object(bridge, "_rclone_copyto"):
                flush_res = self._run_cli(["sync-worker", "--bridge-root", str(root), "run-once"])
            self.assertEqual(flush_res["processed"], 1)
            self.assertEqual(flush_res["remaining"], 0)


class GitHubMcpDataPlaneTests(unittest.TestCase):
    def test_remote_parsing_eligibility_and_prompt_contract(self) -> None:
        ssh_parsed = github_mcp.parse_github_remote_url("git@github.com:tomato991/agy-gemini-bridge.git")
        self.assertTrue(ssh_parsed["is_github"])
        self.assertEqual(ssh_parsed["slug"], "tomato991/agy-gemini-bridge")

        https_parsed = github_mcp.parse_github_remote_url("https://github.com/tomato991/agy-gemini-bridge.git")
        self.assertTrue(https_parsed["is_github"])
        self.assertEqual(https_parsed["slug"], "tomato991/agy-gemini-bridge")

        self.assertFalse(github_mcp.parse_github_remote_url("https://gitlab.internal/team/repo.git")["is_github"])

        # Dirty excluded file blocks github-mcp fail-closed
        bad_repo = {
            "is_github": True,
            "slug": "tomato991/agy-gemini-bridge",
            "branch": "feat/test",
            "head_sha": "deadbeef1234",
            "is_dirty": True,
            "dirty_files": [".env"],
            "excluded_dirty_files": [".env"],
            "unpushed_commits": 0,
        }
        with self.assertRaises(github_mcp.GitHubMCPError):
            github_mcp.verify_github_mcp_eligibility(bad_repo, allow_dirty=True)

        # Protected branch writeback blocked fail-closed
        clean_repo = {
            "is_github": True,
            "slug": "tomato991/agy-gemini-bridge",
            "branch": "feat/test",
            "head_sha": "deadbeef1234",
            "is_dirty": False,
            "dirty_files": [],
            "excluded_dirty_files": [],
            "unpushed_commits": 0,
        }
        with self.assertRaises(github_mcp.GitHubMCPError):
            github_mcp.verify_github_mcp_eligibility(clean_repo, writeback_mode="github", target_branch="main")

        prompt = github_mcp.build_github_mcp_prompt(
            task_id="arch_gh_01",
            instructions="Audit web_relay.py",
            repo_info=clean_repo,
            files=["web_relay.py"],
            writeback_mode="github",
        )
        self.assertIn("api.githubcopilot.com/mcp/", prompt)
        self.assertIn("tomato991/agy-gemini-bridge", prompt)
        self.assertIn("agy-bridge/arch_gh_01", prompt)
        self.assertIn("NEVER commit or push directly to `main` or `master`", prompt)
        self.assertIn("# Result: arch_gh_01", prompt)


class BrainHandoffTests(unittest.TestCase):
    def _run_cli(self, argv: list[str]) -> dict:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = bridge.main(argv)
        self.assertEqual(rc, 0)
        return json.loads(out.getvalue())

    def test_tail_window_redaction_budget_and_cli_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain_root = Path(tmp) / "brain"
            conv_id = "conv-test-1234"
            conv_dir = brain_root / conv_id
            logs_dir = conv_dir / ".system_generated" / "logs"
            logs_dir.mkdir(parents=True)

            # Oversized transcript.jsonl (>600 KiB) + secrets + host paths
            tpath = logs_dir / "transcript.jsonl"
            filler = json.dumps({"type": "tool", "text": "x" * 10000}) + "\n"
            tail_records = [
                json.dumps({
                    "type": "user",
                    "text": "<CONTEXT_SUMMARY><summary>Working on /Users/alice/secret-repo with key sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456</summary></CONTEXT_SUMMARY>",
                }),
                json.dumps({
                    "type": "user",
                    "text": "<USER_REQUEST>Please finish Phase 3 handoff and verify /Users/alice/app.py</USER_REQUEST>",
                }),
                json.dumps({
                    "type": "assistant",
                    "text": "Completed sanitizer check; token AIzaSyDummyKeyValue1234567890123456789 must be redacted.",
                }),
            ]
            tpath.write_text(filler * 65 + "\n".join(tail_records) + "\n", encoding="utf-8")

            # Huge transcript_full.jsonl that must NEVER be read
            full_path = logs_dir / "transcript_full.jsonl"
            full_path.write_text("MUST_NEVER_BE_INCLUDED_MARKER\n", encoding="utf-8")

            # Markdown artifact + excluded .env file
            (conv_dir / "plan.md").write_text(
                "# Plan\nStep 1: ship cleanly. Do not leak AIzaSyDummyKeyValue1234567890123456789.\n",
                encoding="utf-8",
            )
            (conv_dir / ".env").write_text("TOP_SECRET=SHOULD_NOT_APPEAR\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"AGY_BRAIN_ROOTS": str(brain_root)}):
                res = brain_handoff.build_brain_handoff("latest", max_bytes=8192, max_turns=4)
                self.assertEqual(res["conversation_id"], conv_id)
                self.assertLessEqual(res["bytes"], 8192)
                self.assertTrue(res["has_checkpoint"])
                self.assertIn("Please finish Phase 3 handoff", res["handoff_md"])
                self.assertIn("plan.md", res["artifacts_included"])
                self.assertNotIn(".env", res["artifacts_included"])
                self.assertNotIn("sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", res["handoff_md"])
                self.assertNotIn("AIzaSyDummyKeyValue1234567890123456789", res["handoff_md"])
                self.assertNotIn("/Users/alice/", res["handoff_md"])
                self.assertNotIn("MUST_NEVER_BE_INCLUDED_MARKER", res["handoff_md"])
                self.assertNotIn("TOP_SECRET", res["handoff_md"])
                self.assertGreaterEqual(res["redaction_count"], 2)

                # CLI `handoff` command + file export
                bridge_root = Path(tmp) / "bridge_work"
                out_md = Path(tmp) / "HANDOFF.md"
                cli_res = self._run_cli([
                    "handoff", "--bridge-root", str(bridge_root), "--no-sync", "--synthetic",
                    "--from-brain", "latest", "--max-kb", "8", "--out", str(out_md),
                ])
                self.assertEqual(cli_res["status"], "OK")
                self.assertTrue(out_md.is_file())
                self.assertLessEqual(out_md.stat().st_size, 8192)

                # CLI `pack --from-brain` embeds sanitized handoff into 05_CONTEXT_EXTRA.txt
                self._run_cli(["init", "--bridge-root", str(bridge_root), "--no-sync"])
                pack_res = self._run_cli([
                    "pack", "--bridge-root", str(bridge_root), "--no-sync", "--synthetic",
                    "--type", "research", "--title", "Brain handoff pack",
                    "--from-brain", conv_id, "--instructions", "Continue from handoff.",
                ])
                self.assertGreater(pack_res["extra_context_bytes"], 0)
                slot_extra = (bridge_root / "06_GEM_SLOTS" / "05_CONTEXT_EXTRA.txt").read_text(encoding="utf-8")
                self.assertIn("Antigravity Session Handoff", slot_extra)
                self.assertNotIn("sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", slot_extra)

            # Path traversal rejected fail-closed
            with self.assertRaises(brain_handoff.BrainHandoffError):
                brain_handoff.build_brain_handoff("../../etc")


class WarmPoolMultiTabTests(unittest.TestCase):
    def test_pool_size_resolution_precedence_and_guard_config(self) -> None:
        import _bridge_util

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "guard.json"
            cfg_path.write_text(json.dumps({"relay_pool_size": 3}), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_BRIDGE_RELAY_POOL_SIZE", None)
                cfg = _bridge_util.load_guard_config_normalized(cfg_path, env={})
                self.assertEqual(cfg["relay_pool_size"], 3)
                with mock.patch.object(_bridge_util, "load_guard_config_file", return_value={"relay_pool_size": 3}):
                    self.assertEqual(relay_daemon._resolve_pool_size(), 3)
                    self.assertEqual(relay_daemon._resolve_pool_size(4), 4)
                with mock.patch.object(_bridge_util, "load_guard_config_file", return_value={}):
                    self.assertEqual(relay_daemon._resolve_pool_size(), 2)
                with mock.patch.dict(os.environ, {"AGY_BRIDGE_RELAY_POOL_SIZE": "5"}):
                    with mock.patch.object(_bridge_util, "load_guard_config_file", return_value={"relay_pool_size": 3}):
                        self.assertEqual(relay_daemon._resolve_pool_size(), 5)
                        self.assertEqual(relay_daemon._resolve_pool_size(2), 2)
            with self.assertRaises(relay_daemon.RelayDaemonError):
                relay_daemon._resolve_pool_size(0)
            with self.assertRaises(relay_daemon.RelayDaemonError):
                relay_daemon._resolve_pool_size(9)

    def test_two_slot_concurrent_acquire_avoids_pool_busy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock = Path(tmp) / "relay.sock"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_BRIDGE_RELAY_POOL_SIZE", None)
                daemon = relay_daemon.WarmPoolDaemon(sock_path=sock, pool_size=2, prewarm_on_start=False)
            daemon._tabs["p1"].warm = True
            daemon._tabs["p1"].healthy = True
            daemon._tabs["p2"].warm = False
            daemon._tabs["p2"].healthy = True

            s1 = daemon._acquire_tab(preferred_tab=None, model="4 Hydrogen", thinking="High", gemini_url=web_relay.DEFAULT_GEMINI_URL, task_id="t1", wait_timeout=1.0)
            s2 = daemon._acquire_tab(preferred_tab=None, model="4 Hydrogen", thinking="High", gemini_url=web_relay.DEFAULT_GEMINI_URL, task_id="t2", wait_timeout=1.0)
            self.assertEqual(s1.tab_id, "p1")
            self.assertEqual(s2.tab_id, "p2")
            self.assertTrue(s1.busy and s2.busy)
            with self.assertRaises(relay_daemon.RelayDaemonError) as ctx:
                daemon._acquire_tab(preferred_tab=None, model="4 Hydrogen", thinking="High", gemini_url=web_relay.DEFAULT_GEMINI_URL, task_id="t3", wait_timeout=0.05)
            self.assertEqual(ctx.exception.error_code, "POOL_BUSY")
            daemon._release_tab(s1)
            s3 = daemon._acquire_tab(preferred_tab=None, model="4 Hydrogen", thinking="High", gemini_url=web_relay.DEFAULT_GEMINI_URL, task_id="t3", wait_timeout=1.0)
            self.assertEqual(s3.tab_id, "p1")
            daemon._release_tab(s2)
            daemon._release_tab(s3)

    def test_worker_script_creates_extra_tabs_via_new_page_in_node(self) -> None:
        import shutil
        import socket

        node_bin = shutil.which("node")
        if not node_bin or sys.platform == "win32" or not hasattr(socket, "AF_UNIX"):
            self.skipTest("Node.js + AF_UNIX required")

        with tempfile.TemporaryDirectory() as tmp:
            wsock = Path(tmp) / "w.sock"
            script = relay_daemon._build_warm_pool_worker_script(
                worker_sock_path=str(wsock),
                task_space_name="test-warm-pool",
                pool_size=2,
                default_gemini_url=web_relay.DEFAULT_GEMINI_URL,
                prewarm_on_start=False,
            )
            self.assertIn("task.newPage", script)
            self.assertIn("task.pages", script)

            preamble = """
const _mockPages = new Map();
function _makePage(label) {
  return {
    label,
    async url() { return "https://gemini.google.com/app"; },
    async goto() {},
    async evaluate() { return null; },
  };
}
_mockPages.set("p1", _makePage("p1"));
let _newPageCalls = 0;
globalThis.taskSpace = async (_name) => ({
  async pages() { return Array.from(_mockPages.values()); },
  page(label) {
    if (!_mockPages.has(label)) throw new Error("missing page: " + label);
    return _mockPages.get(label);
  },
  async newPage() {
    _newPageCalls += 1;
    const lbl = "p" + String(_mockPages.size + 1);
    const pg = _makePage(lbl);
    _mockPages.set(lbl, pg);
    return pg;
  },
  async finish(opts) {
    process.stderr.write("FINISH:" + JSON.stringify({ newPageCalls: _newPageCalls, keep: opts && opts.keep }) + "\\n");
  },
});
"""
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(wsock))
            srv.listen(1)
            srv.settimeout(10.0)
            proc = subprocess.Popen(
                [node_bin, "--input-type=module"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdin is not None
                proc.stdin.write(preamble + "\n" + script)
                proc.stdin.close()
                proc.stdin = None
                conn, _ = srv.accept()
                conn.settimeout(10.0)
                with conn:
                    with conn.makefile("r", encoding="utf-8") as rfile:
                        ready = json.loads(rfile.readline())
                        self.assertEqual(ready.get("event"), "ready")
                        tabs = ready.get("tabs") or {}
                        self.assertEqual(sorted(tabs.keys()), ["p1", "p2"])
                        self.assertEqual(tabs["p1"].get("page_label"), "p1")
                        self.assertEqual(tabs["p2"].get("page_label"), "p2")
                        conn.sendall((json.dumps({"req_id": "s1", "op": "shutdown", "params": {"keep_tabs": True}}) + "\n").encode("utf-8"))
                        shut = json.loads(rfile.readline())
                        self.assertTrue(shut.get("ok"))
                        self.assertEqual(shut.get("keep"), ["p1", "p2"])
                proc.wait(timeout=10.0)
                err_out = proc.stderr.read() if proc.stderr is not None else ""
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
                self.assertEqual(proc.returncode, 0, msg=err_out)
                self.assertIn('"newPageCalls":1', err_out)
                self.assertIn('"keep":["p1","p2"]', err_out)
            finally:
                srv.close()
                if proc.poll() is None:
                    proc.kill()

    def test_worker_adopts_unclaimed_non_p2_page_and_dynamic_acquire_timeout(self) -> None:
        import shutil
        import socket

        with tempfile.TemporaryDirectory() as tmp:
            sock = Path(tmp) / "relay.sock"
            daemon = relay_daemon.WarmPoolDaemon(sock_path=sock, pool_size=2, prewarm_on_start=False)
            seen_waits = []

            def fake_acquire(*, preferred_tab, model, thinking, gemini_url, task_id, wait_timeout=30.0):
                seen_waits.append(wait_timeout)
                raise relay_daemon.RelayDaemonError("stop", error_code="POOL_BUSY")

            with mock.patch.object(daemon, "_ensure_worker_alive"), mock.patch.object(daemon, "_acquire_tab", side_effect=fake_acquire):
                for params, expected in (({"timeout": 120}, 60.0), ({"timeout": 360}, 90.0), ({"timeout": 600}, 90.0), ({"timeout": 240, "acquire_timeout": 12}, 12.0)):
                    with self.assertRaises(relay_daemon.RelayDaemonError):
                        daemon.handle_relay({"task_id": "t_wait", **params})
                    self.assertEqual(seen_waits[-1], expected)

            node_bin = shutil.which("node")
            if not node_bin or sys.platform == "win32" or not hasattr(socket, "AF_UNIX"):
                return
            wsock = Path(tmp) / "w2.sock"
            script = relay_daemon._build_warm_pool_worker_script(
                worker_sock_path=str(wsock),
                task_space_name="test-warm-adopt",
                pool_size=2,
                default_gemini_url=web_relay.DEFAULT_GEMINI_URL,
                prewarm_on_start=False,
            )
            preamble = """
const _mockPages = new Map();
function _makePage(label) {
  return { label, async url() { return "https://gemini.google.com/app"; }, async goto() {}, async evaluate() { return null; } };
}
_mockPages.set("p1", _makePage("p1"));
_mockPages.set("tab-auto-2", _makePage("tab-auto-2"));
let _newPageCalls = 0;
globalThis.taskSpace = async (_name) => ({
  async pages() { return Array.from(_mockPages.values()); },
  page(label) { return _mockPages.get(label); },
  async newPage() { _newPageCalls += 1; return _makePage("p_extra"); },
  async finish(opts) { process.stderr.write("FINISH:" + JSON.stringify({ newPageCalls: _newPageCalls, keep: opts && opts.keep }) + "\\n"); },
});
"""
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(wsock))
            srv.listen(1)
            srv.settimeout(10.0)
            proc = subprocess.Popen([node_bin, "--input-type=module"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                assert proc.stdin is not None
                proc.stdin.write(preamble + "\n" + script)
                proc.stdin.close()
                proc.stdin = None
                conn, _ = srv.accept()
                conn.settimeout(10.0)
                with conn:
                    with conn.makefile("r", encoding="utf-8") as rfile:
                        ready = json.loads(rfile.readline())
                        self.assertEqual((ready.get("tabs") or {})["p2"].get("page_label"), "tab-auto-2")
                        conn.sendall((json.dumps({"req_id": "s2", "op": "shutdown", "params": {"keep_tabs": True}}) + "\n").encode("utf-8"))
                        shut = json.loads(rfile.readline())
                        self.assertEqual(shut.get("keep"), ["p1", "tab-auto-2"])
                proc.wait(timeout=10.0)
                err_out = proc.stderr.read() if proc.stderr is not None else ""
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()
                self.assertEqual(proc.returncode, 0, msg=err_out)
                self.assertIn('"newPageCalls":0', err_out)
                self.assertIn('"keep":["p1","tab-auto-2"]', err_out)
            finally:
                srv.close()
                if proc.poll() is None:
                    proc.kill()


if __name__ == "__main__":
    unittest.main()
