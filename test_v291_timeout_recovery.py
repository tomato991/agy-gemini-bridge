#!/usr/bin/env python3
"""Deterministic tests for agy-gemini-bridge v2.9.1 timeout recovery, defaults, heavy-tab routing, and MCP exposure."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, Optional
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import analytics  # noqa: E402
import autopilot  # noqa: E402
import bridge  # noqa: E402
import dx_ops  # noqa: E402
import guard_ops  # noqa: E402
import web_relay  # noqa: E402

MCP_SERVER_SCRIPT = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py"


def _load_mcp_server():
    spec = importlib.util.spec_from_file_location("mcp_server_v291_test", str(MCP_SERVER_SCRIPT))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _IsolatedV291EnvMixin:
    def _setup_isolated_env(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_v291_tr_")
        self.tmp_root = Path(self._tmp.name)
        self.fake_home = self.tmp_root / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.ws_dir = self.tmp_root / "workspace"
        self.ws_dir.mkdir(parents=True, exist_ok=True)
        self.bridge_root = self.tmp_root / "bridge_work"
        self.bridge_root.mkdir(parents=True, exist_ok=True)
        self.telemetry_dir = self.tmp_root / "telemetry"
        self.telemetry_dir.mkdir(parents=True, exist_ok=True)
        self.jobs_dir = self.tmp_root / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.relay_sock = self.tmp_root / "relay.sock"

        self._saved_env: Dict[str, Optional[str]] = {}
        overrides: Dict[str, Optional[str]] = {
            "HOME": str(self.fake_home),
            "AGY_GEMINI_BRIDGE_ROOT": str(self.bridge_root),
            "AGY_BRIDGE_ROOT": None,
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
            "AGY_BRIDGE_MAX_PARALLEL_TABS": None,
            "AGY_BRIDGE_MAX_HEAVY_TABS": None,
            "AGY_BRIDGE_LAUNCH_PACE_SECONDS": None,
            "AGY_BRIDGE_LOCK_FAST_FAIL_S": None,
            "AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE": None,
            "AGY_BRIDGE_MCP_SYNC_DIRECT": None,
            "AGY_BRIDGE_MOCK_WORKER_REPLY": None,
            "AGY_BRIDGE_MOCK_WORKER_DELAY_S": None,
            "AGY_BRIDGE_SYNTHETIC": "1",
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


class TimeoutRecoveryAndLivenessTests(_IsolatedV291EnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    def _spawn_mocked_job(self, prompt: str = "Recoverable job") -> str:
        with mock.patch("subprocess.Popen") as spy_popen:
            spy_popen.return_value = mock.MagicMock(pid=999999)
            disp = autopilot.spawn_background_job(
                prompt=prompt,
                trigger_id="trig-v291",
                decision_id="dec-v291",
                synthetic=True,
                dedup_window_s=0,
            )
        self.assertTrue(disp["dispatched"], disp)
        return str(disp["job_id"])

    def test_execute_worker_job_timeout_and_runtime_error_recover_chat_url(self) -> None:
        # Case 1: TimeoutError carrying .chat_url (plus optional slot_id/queue_wait_ms)
        job_id_1 = self._spawn_mocked_job("Timeout recovery with exc.chat_url")

        err_url_1 = "https://gemini.google.com/app/recovered-timeout-1"

        def _raise_timeout(_ns: Any) -> Dict[str, Any]:
            exc = TimeoutError("Timed out waiting for response")
            setattr(exc, "chat_url", err_url_1)
            setattr(exc, "slot_id", 3)
            setattr(exc, "queue_wait_ms", 125)
            raise exc

        with mock.patch.object(bridge, "cmd_run", side_effect=_raise_timeout):
            with mock.patch.object(analytics, "record_bridge_run_event", return_value={}):
                rc1 = autopilot._execute_worker_job(job_id_1)

        self.assertEqual(rc1, 1)
        rec1 = autopilot.get_job(job_id_1)
        assert rec1 is not None
        self.assertEqual(rec1["status"], "error")
        self.assertEqual(rec1["chat_url"], err_url_1)
        self.assertEqual(rec1["slot_id"], 3)
        self.assertEqual(rec1["queue_wait_ms"], 125)
        self.assertIn("TimeoutError: Timed out waiting for response", rec1["error"])
        self.assertIn(f"(chat_url={err_url_1})", rec1["error"])

        # Case 2: RuntimeError without .chat_url, but sidecar .chat_url file was persisted mid-run
        job_id_2 = self._spawn_mocked_job("RuntimeError recovery with sidecar")
        job_path_2 = autopilot._job_file_path(job_id_2)
        sidecar_url_2 = "https://gemini.google.com/app/sidecar-recovered-2"

        def _raise_runtime_after_sidecar(_ns: Any) -> Dict[str, Any]:
            job_path_2.with_suffix(".chat_url").write_text(sidecar_url_2 + "\n", encoding="utf-8")
            raise RuntimeError("DOM poll failed after reply generated")

        with mock.patch.object(bridge, "cmd_run", side_effect=_raise_runtime_after_sidecar):
            with mock.patch.object(analytics, "record_bridge_run_event", return_value={}):
                rc2 = autopilot._execute_worker_job(job_id_2)

        self.assertEqual(rc2, 1)
        rec2 = autopilot.get_job(job_id_2)
        assert rec2 is not None
        self.assertEqual(rec2["status"], "error")
        self.assertEqual(rec2["chat_url"], sidecar_url_2)
        self.assertIn("RuntimeError: DOM poll failed after reply generated", rec2["error"])
        self.assertIn(f"(chat_url={sidecar_url_2})", rec2["error"])

        # Case 3: chat_url already embedded in exception text is NOT duplicated
        job_id_3 = self._spawn_mocked_job("No duplicate chat_url in error")
        err_url_3 = "https://gemini.google.com/app/already-in-msg-3"

        def _raise_with_inline_url(_ns: Any) -> Dict[str, Any]:
            exc = TimeoutError(f"Timed out mid-stream; chat_url={err_url_3}")
            setattr(exc, "chat_url", err_url_3)
            raise exc

        with mock.patch.object(bridge, "cmd_run", side_effect=_raise_with_inline_url):
            with mock.patch.object(analytics, "record_bridge_run_event", return_value={}):
                rc3 = autopilot._execute_worker_job(job_id_3)

        self.assertEqual(rc3, 1)
        rec3 = autopilot.get_job(job_id_3)
        assert rec3 is not None
        self.assertEqual(rec3["status"], "error")
        self.assertEqual(rec3["chat_url"], err_url_3)
        self.assertEqual(rec3["error"].count(err_url_3), 1)

    def test_reconcile_job_liveness_dead_pid_no_name_error_and_populates_sidecar(self) -> None:
        job_id = self._spawn_mocked_job("Dead PID liveness recovery")
        job_path = autopilot._job_file_path(job_id)
        sidecar_url = "https://gemini.google.com/app/dead-pid-sidecar-99"
        job_path.with_suffix(".chat_url").write_text(sidecar_url + "\n", encoding="utf-8")

        def _prep_dead_running(rec: Dict[str, Any]) -> None:
            rec["status"] = "running"
            rec["pid"] = 99999999
            rec["created_at_ts"] = time.time() - 10.0

        autopilot._mutate_job(job_path, _prep_dead_running)

        with mock.patch.object(autopilot, "_pid_alive", return_value=False):
            rec = autopilot.get_job(job_id)

        assert rec is not None
        self.assertEqual(rec["status"], "error")
        self.assertEqual(rec["chat_url"], sidecar_url)
        self.assertIn("Background bridge worker exited unexpectedly.", rec["error"])
        self.assertIn(sidecar_url, rec["error"])


class RoutingAndDefaultsTests(_IsolatedV291EnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()
        self.mcp = _load_mcp_server()

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    def test_resolve_model_routing_deep_thinking_timeouts(self) -> None:
        cfg = autopilot.load_autopilot_config()

        self.assertEqual(
            autopilot.resolve_model_routing(cfg, model="4 Neon", thinking="XHigh"),
            ("4 Neon", "XHigh", 360),
        )
        self.assertEqual(
            autopilot.resolve_model_routing(cfg, model="4 Neon", thinking="High"),
            ("4 Neon", "High", 360),
        )
        self.assertEqual(
            autopilot.resolve_model_routing(cfg, model="4 Carbon", thinking="High"),
            ("4 Carbon", "High", 420),
        )
        self.assertEqual(
            autopilot.resolve_model_routing(cfg, model="4 Carbon", thinking="XHigh"),
            ("4 Carbon", "XHigh", 420),
        )
        self.assertEqual(
            autopilot.resolve_model_routing(cfg, model="4 Hydrogen", thinking="High"),
            ("4 Hydrogen", "High", 240),
        )
        self.assertEqual(
            autopilot.resolve_model_routing(cfg, model="4 Hydrogen", thinking="XHigh"),
            ("4 Hydrogen", "XHigh", 360),
        )
        self.assertEqual(
            autopilot.resolve_model_routing(cfg, model="4 Neon", thinking="Low"),
            ("4 Neon", "Low", 240),
        )
        self.assertEqual(
            autopilot.resolve_model_routing(cfg, model="4 Carbon", thinking="Low"),
            ("4 Carbon", "Low", 180),
        )

    def test_v291_defaults_clamping_env_overrides_and_doctor_formatting(self) -> None:
        self.assertEqual(autopilot.DEFAULT_MAX_PARALLEL_TABS, 6)
        self.assertEqual(autopilot.DEFAULT_MAX_CONCURRENT_BG_JOBS, 12)
        self.assertEqual(autopilot.DEFAULT_MAX_HEAVY_TABS, 4)
        self.assertAlmostEqual(autopilot.DEFAULT_LAUNCH_PACE_SECONDS, 1.5)

        cfg = autopilot.load_autopilot_config()
        self.assertEqual(cfg["max_parallel_tabs"], 6)
        self.assertEqual(cfg["max_concurrent_bg_jobs"], 12)
        self.assertEqual(cfg["max_heavy_tabs"], 4)
        self.assertAlmostEqual(cfg["launch_pace_seconds"], 1.5)

        st_default = guard_ops.guard_status(workspace=str(self.ws_dir))
        self.assertEqual(st_default["max_parallel_tabs"], 6)
        self.assertEqual(st_default["max_concurrent_bg_jobs"], 12)
        self.assertEqual(st_default["max_heavy_tabs"], 4)
        self.assertAlmostEqual(st_default["launch_pace_seconds"], 1.5)
        self.assertEqual(st_default["max_heavy_tabs_source"], "default")
        self.assertEqual(st_default["launch_pace_seconds_source"], "default")

        # Clamping via guard.json: max_heavy_tabs clamped to [1, max_parallel_tabs]; launch_pace_seconds [0.0, 10.0]
        autopilot.save_guard_config_patch({
            "max_parallel_tabs": 2,
            "max_heavy_tabs": 99,
            "launch_pace_seconds": 99.0,
        })
        cfg_hi = autopilot.load_autopilot_config()
        self.assertEqual(cfg_hi["max_parallel_tabs"], 2)
        self.assertEqual(cfg_hi["max_heavy_tabs"], 2)
        self.assertAlmostEqual(cfg_hi["launch_pace_seconds"], 10.0)

        autopilot.save_guard_config_patch({
            "max_parallel_tabs": 6,
            "max_heavy_tabs": 0,
            "launch_pace_seconds": -2.5,
        })
        cfg_lo = autopilot.load_autopilot_config()
        self.assertEqual(cfg_lo["max_heavy_tabs"], 1)
        self.assertAlmostEqual(cfg_lo["launch_pace_seconds"], 0.0)

        # Env overrides AGY_BRIDGE_MAX_HEAVY_TABS & AGY_BRIDGE_LAUNCH_PACE_SECONDS
        with mock.patch.dict(
            os.environ,
            {
                "AGY_BRIDGE_MAX_HEAVY_TABS": "3",
                "AGY_BRIDGE_LAUNCH_PACE_SECONDS": "2.25",
            },
        ):
            cfg_env = autopilot.load_autopilot_config()
            self.assertEqual(cfg_env["max_heavy_tabs"], 3)
            self.assertAlmostEqual(cfg_env["launch_pace_seconds"], 2.25)

            st_env = guard_ops.guard_status(workspace=str(self.ws_dir))
            self.assertEqual(st_env["max_heavy_tabs"], 3)
            self.assertEqual(st_env["max_heavy_tabs_source"], "env")
            self.assertAlmostEqual(st_env["launch_pace_seconds"], 2.25)
            self.assertEqual(st_env["launch_pace_seconds_source"], "env")

        # Reset guard.json to clean defaults for doctor output verification
        guard_ops.guard_config_path().unlink(missing_ok=True)
        fake_browser = {
            "cdp_url": web_relay.DEFAULT_CDP_URL,
            "cdp_reachable": False,
            "authorization_required": False,
            "playwright_available": True,
            "existing_chrome": {"state": "none", "reachable": False},
            "host_devtools_active_port": {"exists": False},
            "browser_harness": {"executable": "/usr/bin/browser-harness"},
            "browser_harness_status": {"installed": True, "daemon_alive": True, "chrome_running": True, "ready_for_relay": True},
            "ego_browser": {"executable": None},
            "recommended_action": None,
        }

        # Case 1: Older slot pool status dict without heavy_busy_slots / max_heavy_slots
        legacy_pool_status = {
            "max_slots": 6,
            "busy_slots": 2,
            "free_slots": 4,
            "busy_slot_ids": [0, 1],
            "legacy_lock_held": False,
            "all_busy": False,
        }
        with mock.patch.object(web_relay, "browser_status", return_value=fake_browser):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                with mock.patch.object(autopilot, "get_browser_slot_pool_status", return_value=legacy_pool_status):
                    rep_legacy = dx_ops.run_doctor(
                        offline=True,
                        workspace=str(self.ws_dir),
                        cli_root=str(self.bridge_root),
                        repo_root=REPO_ROOT,
                    )

        guard_chk_legacy = rep_legacy["checks_by_id"]["guard_config"]
        self.assertIn("parallel_tabs=6 (busy=2/6, heavy=0/4), max_bg_jobs=12", guard_chk_legacy["detail"])
        self.assertIn("parallel_tabs=6 (busy=2/6, heavy=0/4)", rep_legacy["checks_by_id"]["browser_channels"]["detail"])

        # Case 2: New slot pool status dict with heavy_busy_slots / max_heavy_slots
        heavy_pool_status = {
            "max_slots": 6,
            "busy_slots": 4,
            "free_slots": 2,
            "busy_slot_ids": [0, 1, 2, 3],
            "legacy_lock_held": False,
            "all_busy": False,
            "heavy_busy_slots": 3,
            "max_heavy_slots": 4,
            "heavy_all_busy": False,
        }
        with mock.patch.object(web_relay, "browser_status", return_value=fake_browser):
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                with mock.patch.object(autopilot, "get_browser_slot_pool_status", return_value=heavy_pool_status):
                    rep_new = dx_ops.run_doctor(
                        offline=True,
                        workspace=str(self.ws_dir),
                        cli_root=str(self.bridge_root),
                        repo_root=REPO_ROOT,
                    )

        guard_chk_new = rep_new["checks_by_id"]["guard_config"]
        self.assertIn("parallel_tabs=6 (busy=4/6, heavy=3/4), max_bg_jobs=12", guard_chk_new["detail"])
        self.assertEqual(guard_chk_new["data"]["max_heavy_tabs"], 4)
        self.assertAlmostEqual(guard_chk_new["data"]["launch_pace_seconds"], 1.5)

    def test_heavy_vs_light_slot_probing_and_mcp_wait_chat_url_exposure(self) -> None:
        # 4 heavy slots full (all_busy=False, heavy_all_busy=True) -> light allowed, heavy queued
        pool_heavy_full = {
            "max_slots": 6,
            "busy_slots": 4,
            "free_slots": 2,
            "busy_slot_ids": [0, 1, 2, 3],
            "legacy_lock_held": False,
            "all_busy": False,
            "heavy_busy_slots": 4,
            "max_heavy_slots": 4,
            "heavy_all_busy": True,
        }
        with mock.patch.object(autopilot, "get_browser_slot_pool_status", return_value=pool_heavy_full):
            self.assertFalse(autopilot.are_all_browser_slots_busy(self.bridge_root, is_heavy=False))
            self.assertTrue(autopilot.are_all_browser_slots_busy(self.bridge_root, is_heavy=True))

            with mock.patch.dict(
                os.environ,
                {
                    "AGY_BRIDGE_LOCK_FAST_FAIL_S": "0.02",
                    "AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE": "1",
                },
            ):
                # Heavy request ("4 Neon") hits heavy_all_busy -> queued_async
                with mock.patch.object(
                    autopilot,
                    "spawn_background_job",
                    return_value={"dispatched": True, "job_id": "bg-heavy-q"},
                ):
                    out_heavy, err_heavy = self.mcp._handle_run_tool(
                        {"prompt": "Heavy audit", "model": "4 Neon", "thinking": "XHigh"}
                    )
                self.assertFalse(err_heavy)
                heavy_payload = json.loads(out_heavy)
                self.assertEqual(heavy_payload["status"], "queued_async")
                self.assertEqual(heavy_payload["job_id"], "bg-heavy-q")

                # Light request ("4 Hydrogen" / "High") uses the 2 free fast slots -> runs normally
                with mock.patch.object(
                    autopilot,
                    "spawn_background_job",
                    return_value={"dispatched": True, "job_id": "bg-light-run"},
                ):
                    with mock.patch.object(
                        autopilot,
                        "wait_job",
                        return_value={
                            "ok": True,
                            "job_id": "bg-light-run",
                            "status": "done",
                            "task_id": "t-light-1",
                            "channel": "browser-harness",
                            "result_text": "Light reply on fast slot",
                            "elapsed_ms": 50,
                        },
                    ):
                        out_light, err_light = self.mcp._handle_run_tool(
                            {"prompt": "Light question", "model": "4 Hydrogen", "thinking": "High"}
                        )
                self.assertFalse(err_light)
                self.assertIn("Light reply on fast slot", out_light)

        # bridge_jobs(action="wait") while running/queued returns isError=False + still_running,
        # while exposing chat_url; true error status returns isError=True + chat_url in error
        wait_err_url = "https://gemini.google.com/app/wait-err-chat-7"
        with mock.patch.object(
            autopilot,
            "wait_job",
            return_value={
                "ok": False,
                "timed_out": True,
                "job_id": "bg-wait-err",
                "status": "running",
                "chat_url": wait_err_url,
                "error": "Job bg-wait-err is still running after 120.0s",
            },
        ):
            wait_txt, wait_is_err = self.mcp._handle_jobs_tool({"action": "wait", "job_id": "bg-wait-err"})
        self.assertFalse(wait_is_err)
        wait_payload = json.loads(wait_txt)
        self.assertTrue(wait_payload["ok"])
        self.assertTrue(wait_payload["timed_out"])
        self.assertEqual(wait_payload["status"], "still_running")
        self.assertEqual(wait_payload["job_status"], "running")
        self.assertEqual(wait_payload["chat_url"], wait_err_url)
        self.assertIn("wait", wait_payload["hint"].lower())

        with mock.patch.object(
            autopilot,
            "wait_job",
            return_value={
                "ok": False,
                "job_id": "bg-wait-fail",
                "status": "error",
                "chat_url": wait_err_url,
                "error": "BridgeTimeoutError: stalled",
            },
        ):
            fail_txt, fail_is_err = self.mcp._handle_jobs_tool({"action": "wait", "job_id": "bg-wait-fail"})
        self.assertTrue(fail_is_err)
        fail_payload = json.loads(fail_txt)
        self.assertEqual(fail_payload["chat_url"], wait_err_url)
        self.assertIn(wait_err_url, fail_payload["error"])


if __name__ == "__main__":
    unittest.main()
