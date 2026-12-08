#!/usr/bin/env python3
"""Deterministic tests for agy-gemini-bridge v2.9.0 Multi-Tab Queue, MCP Multi-Slot Fast-Fail, and Doctor Diagnostics."""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import sys
import tempfile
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
    spec = importlib.util.spec_from_file_location("mcp_server_v290_test", str(MCP_SERVER_SCRIPT))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _IsolatedV290EnvMixin:
    def _setup_isolated_env(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_v290_qp_")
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


class QueueAndConfigTests(_IsolatedV290EnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    def test_defaults_clamping_and_guard_ops_surface(self) -> None:
        cfg = autopilot.load_autopilot_config()
        self.assertEqual(cfg["max_parallel_tabs"], 4)
        self.assertEqual(cfg["max_concurrent_bg_jobs"], 12)

        st_default = guard_ops.guard_status(workspace=str(self.ws_dir))
        self.assertEqual(st_default["max_parallel_tabs"], 4)
        self.assertEqual(st_default["max_concurrent_bg_jobs"], 12)
        self.assertEqual(st_default["max_parallel_tabs_source"], "default")

        # Clamping in guard.json: [1, 12] for max_parallel_tabs, [1, 16] for max_concurrent_bg_jobs
        autopilot.save_guard_config_patch({"max_parallel_tabs": 99, "max_concurrent_bg_jobs": 25})
        cfg_hi = autopilot.load_autopilot_config()
        self.assertEqual(cfg_hi["max_parallel_tabs"], 12)
        self.assertEqual(cfg_hi["max_concurrent_bg_jobs"], 16)

        autopilot.save_guard_config_patch({"max_parallel_tabs": 0, "max_concurrent_bg_jobs": 0})
        cfg_lo = autopilot.load_autopilot_config()
        self.assertEqual(cfg_lo["max_parallel_tabs"], 1)
        self.assertEqual(cfg_lo["max_concurrent_bg_jobs"], 1)

        # Env override AGY_BRIDGE_MAX_PARALLEL_TABS wins over guard.json
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_MAX_PARALLEL_TABS": "5"}):
            cfg_env = autopilot.load_autopilot_config()
            self.assertEqual(cfg_env["max_parallel_tabs"], 5)
            st_env = guard_ops.guard_status(workspace=str(self.ws_dir))
            self.assertEqual(st_env["max_parallel_tabs"], 5)
            self.assertEqual(st_env["max_parallel_tabs_source"], "env")

        # guard_set_mode preserves max_parallel_tabs and max_concurrent_bg_jobs
        autopilot.save_guard_config_patch({"max_parallel_tabs": 3, "max_concurrent_bg_jobs": 10})
        guard_ops.guard_set_mode("shadow")
        disk = json.loads(guard_ops.guard_config_path().read_text(encoding="utf-8"))
        self.assertEqual(disk["max_parallel_tabs"], 3)
        self.assertEqual(disk["max_concurrent_bg_jobs"], 10)
        st_saved = guard_ops.guard_status(workspace=str(self.ws_dir))
        self.assertEqual(st_saved["max_parallel_tabs"], 3)
        self.assertEqual(st_saved["max_concurrent_bg_jobs"], 10)

    def test_multi_slot_pool_probe_and_legacy_lock_compat(self) -> None:
        slots_dir = self.bridge_root / "00_STATE" / "browser_slots"
        # Read-only probe when nothing exists must not create lock files
        st0 = autopilot.get_browser_slot_pool_status(self.bridge_root)
        self.assertEqual(st0["max_slots"], 4)
        self.assertEqual(st0["busy_slots"], 0)
        self.assertEqual(st0["free_slots"], 4)
        self.assertEqual(st0["busy_slot_ids"], [])
        self.assertFalse(st0["legacy_lock_held"])
        self.assertFalse(st0["all_busy"])
        self.assertFalse(autopilot.are_all_browser_slots_busy(self.bridge_root))
        self.assertFalse(slots_dir.exists())

        # Lock 1 of 4 slots -> all_busy is False, free_slots == 3
        slots_dir.mkdir(parents=True, exist_ok=True)
        fd0 = os.open(str(slots_dir / "slot_0.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd0, fcntl.LOCK_EX)
            st1 = autopilot.get_browser_slot_pool_status(self.bridge_root)
            self.assertEqual(st1["busy_slots"], 1)
            self.assertEqual(st1["free_slots"], 3)
            self.assertEqual(st1["busy_slot_ids"], [0])
            self.assertFalse(st1["all_busy"])
            self.assertFalse(autopilot.are_all_browser_slots_busy(self.bridge_root))

            # Lock 2 of 2 slots -> all_busy is True, free_slots == 0
            fd1 = os.open(str(slots_dir / "slot_1.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd1, fcntl.LOCK_EX)
                st2 = autopilot.get_browser_slot_pool_status(self.bridge_root, max_slots=2)
                self.assertEqual(st2["max_slots"], 2)
                self.assertEqual(st2["busy_slots"], 2)
                self.assertEqual(st2["free_slots"], 0)
                self.assertEqual(st2["busy_slot_ids"], [0, 1])
                self.assertTrue(st2["all_busy"])
                self.assertTrue(autopilot.are_all_browser_slots_busy(self.bridge_root, max_slots=2))
            finally:
                fcntl.flock(fd1, fcntl.LOCK_UN)
                os.close(fd1)
        finally:
            fcntl.flock(fd0, fcntl.LOCK_UN)
            os.close(fd0)

        # Legacy browser_harness.lock held -> legacy_lock_held=True, all_busy=True
        legacy_lock = self.bridge_root / "00_STATE" / "browser_harness.lock"
        fd_leg = os.open(str(legacy_lock), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd_leg, fcntl.LOCK_EX)
            st_leg = autopilot.get_browser_slot_pool_status(self.bridge_root)
            self.assertTrue(st_leg["legacy_lock_held"])
            self.assertTrue(st_leg["all_busy"])
            self.assertEqual(st_leg["free_slots"], 0)
            self.assertTrue(autopilot.are_all_browser_slots_busy(self.bridge_root))
        finally:
            fcntl.flock(fd_leg, fcntl.LOCK_UN)
            os.close(fd_leg)

    def test_saturated_queue_zero_rejection_and_default_cap_8(self) -> None:
        os.environ["AGY_BRIDGE_MOCK_WORKER_REPLY"] = "slow reply"
        os.environ["AGY_BRIDGE_MOCK_WORKER_DELAY_S"] = "4.0"

        # 1. With max_parallel_tabs=2, max_concurrent_bg_jobs=6, 5 distinct jobs succeed without cap
        autopilot.save_guard_config_patch({"max_parallel_tabs": 2, "max_concurrent_bg_jobs": 6})
        spawned_ids = []
        try:
            for idx in range(6):
                res = autopilot.spawn_background_job(
                    prompt=f"Distinct topic alpha-{idx}",
                    dedup_window_s=0,
                    synthetic=True,
                )
                self.assertTrue(res["dispatched"], msg=f"Job {idx} failed: {res}")
                spawned_ids.append(res["job_id"])
            self.assertEqual(len(set(spawned_ids)), 6)

            # 7th job hits concurrency_cap
            res7 = autopilot.spawn_background_job(
                prompt="Distinct topic overflow-7",
                dedup_window_s=0,
                synthetic=True,
            )
            self.assertFalse(res7["dispatched"])
            self.assertEqual(res7["reason"], "concurrency_cap")
            self.assertEqual(res7["max_concurrent_bg_jobs"], 6)
        finally:
            for jid in spawned_ids:
                autopilot.cancel_job(jid)

        # 2. Default max_concurrent_bg_jobs == 12 allows 12 concurrent jobs, 13th hits cap
        guard_ops.guard_config_path().unlink(missing_ok=True)
        default_ids = []
        try:
            for idx in range(12):
                res = autopilot.spawn_background_job(
                    prompt=f"Default queue topic beta-{idx}",
                    dedup_window_s=0,
                    synthetic=True,
                )
                self.assertTrue(res["dispatched"], msg=f"Default job {idx} failed: {res}")
                default_ids.append(res["job_id"])
            self.assertEqual(len(set(default_ids)), 12)

            res13 = autopilot.spawn_background_job(
                prompt="Default queue overflow-13",
                dedup_window_s=0,
                synthetic=True,
            )
            self.assertFalse(res13["dispatched"])
            self.assertEqual(res13["reason"], "concurrency_cap")
            self.assertEqual(res13["max_concurrent_bg_jobs"], 12)
        finally:
            for jid in default_ids:
                autopilot.cancel_job(jid)

    def test_worker_persists_and_emits_slot_telemetry(self) -> None:
        with mock.patch("subprocess.Popen") as spy_popen:
            spy_popen.return_value = mock.MagicMock(pid=999999)
            disp = autopilot.spawn_background_job(
                prompt="Slot telemetry persistence test",
                trigger_id="trig-slot-1",
                decision_id="dec-slot-1",
                synthetic=True,
                dedup_window_s=0,
            )
        self.assertTrue(disp["dispatched"])
        job_id = disp["job_id"]

        def _fake_cmd_run(_ns: Any) -> Dict[str, Any]:
            return {
                "status": "OK",
                "task_id": "task-slot-2",
                "channel": "browser-harness",
                "result_md": "Completed on slot 2",
                "slot_id": 2,
                "queue_wait_ms": 47,
            }

        recorded_calls = []

        def _fake_record_event(*args: Any, **kwargs: Any) -> Dict[str, Any]:
            recorded_calls.append((args, kwargs))
            return {}

        # Case A: analytics.record_bridge_run_event accepts slot_id & queue_wait_ms
        def _fake_record_with_slot(
            bridge_root: Optional[Path] = None,
            *,
            status: str,
            role: str = "",
            model: str = "",
            thinking: str = "",
            task_type: str = "",
            task_id: Optional[str] = None,
            channel: Optional[str] = None,
            trigger_id: Optional[str] = None,
            decision_id: Optional[str] = None,
            elapsed_ms: Optional[int] = None,
            synthetic: bool = False,
            note: str = "",
            slot_id: Optional[int] = None,
            queue_wait_ms: Optional[int] = None,
        ) -> Dict[str, Any]:
            return _fake_record_event(
                bridge_root,
                status=status,
                task_id=task_id,
                slot_id=slot_id,
                queue_wait_ms=queue_wait_ms,
            )

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run):
            with mock.patch.object(analytics, "record_bridge_run_event", _fake_record_with_slot):
                rc = autopilot._execute_worker_job(job_id)

        self.assertEqual(rc, 0)
        job_rec = autopilot.get_job(job_id)
        assert job_rec is not None
        self.assertEqual(job_rec["status"], "done")
        self.assertEqual(job_rec["slot_id"], 2)
        self.assertEqual(job_rec["queue_wait_ms"], 47)
        self.assertEqual(len(recorded_calls), 1)
        self.assertEqual(recorded_calls[0][1]["slot_id"], 2)
        self.assertEqual(recorded_calls[0][1]["queue_wait_ms"], 47)

        # Case B: backward-compatible when analytics.record_bridge_run_event lacks slot_id/queue_wait_ms
        def _fake_record_legacy(
            bridge_root: Optional[Path] = None,
            *,
            status: str,
            role: str = "",
            model: str = "",
            thinking: str = "",
            task_type: str = "",
            task_id: Optional[str] = None,
            channel: Optional[str] = None,
            trigger_id: Optional[str] = None,
            decision_id: Optional[str] = None,
            elapsed_ms: Optional[int] = None,
            synthetic: bool = False,
            note: str = "",
        ) -> Dict[str, Any]:
            recorded_calls.append(((), {"legacy_status": status, "task_id": task_id}))
            return {}

        with mock.patch.object(analytics, "record_bridge_run_event", _fake_record_legacy):
            autopilot._emit_worker_correlation(job_rec, status="complete", elapsed_ms=10)
        self.assertEqual(len(recorded_calls), 2)
        self.assertEqual(recorded_calls[1][1]["legacy_status"], "complete")


class McpMultiSlotAndDoctorTests(_IsolatedV290EnvMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._setup_isolated_env()
        self.mcp = _load_mcp_server()

    def tearDown(self) -> None:
        self._teardown_isolated_env()

    def test_mcp_multi_slot_fast_fail_behavior(self) -> None:
        slots_dir = self.bridge_root / "00_STATE" / "browser_slots"
        slots_dir.mkdir(parents=True, exist_ok=True)

        # 1. With 1 of 4 slots locked, mcp_server MUST NOT fast-fail to queued_async
        fd0 = os.open(str(slots_dir / "slot_0.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd0, fcntl.LOCK_EX)
            with mock.patch.dict(
                os.environ,
                {
                    "AGY_BRIDGE_MAX_PARALLEL_TABS": "4",
                    "AGY_BRIDGE_LOCK_FAST_FAIL_S": "0.05",
                    "AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE": "1",
                },
            ):
                with mock.patch.object(
                    autopilot,
                    "spawn_background_job",
                    return_value={"dispatched": True, "job_id": "bg-parallel-ok"},
                ) as spy_spawn:
                    with mock.patch.object(
                        autopilot,
                        "wait_job",
                        return_value={
                            "ok": True,
                            "job_id": "bg-parallel-ok",
                            "status": "done",
                            "task_id": "t-par-1",
                            "channel": "browser-harness",
                            "result_text": "Parallel slot 1 reply",
                            "elapsed_ms": 120,
                            "slot_id": 1,
                            "queue_wait_ms": 0,
                        },
                    ):
                        out_txt, is_err = self.mcp._handle_run_tool({"prompt": "Parallel test"})
            self.assertFalse(is_err)
            self.assertEqual(spy_spawn.call_count, 1)
            self.assertEqual(spy_spawn.call_args.kwargs.get("source"), "mcp_run")
            self.assertIn("[agy-bridge] task_id=t-par-1", out_txt)
            self.assertIn("slot=1", out_txt)
            self.assertIn("Parallel slot 1 reply", out_txt)

            # 2. With all 2 of 2 slots locked > fast-fail, returns status="queued_async"
            fd1 = os.open(str(slots_dir / "slot_1.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd1, fcntl.LOCK_EX)
                with mock.patch.dict(
                    os.environ,
                    {
                        "AGY_BRIDGE_MAX_PARALLEL_TABS": "2",
                        "AGY_BRIDGE_LOCK_FAST_FAIL_S": "0.05",
                        "AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE": "1",
                    },
                ):
                    with mock.patch.object(
                        autopilot,
                        "spawn_background_job",
                        return_value={"dispatched": True, "job_id": "bg-full-slots"},
                    ):
                        out_busy, is_err_busy = self.mcp._handle_run_tool({"prompt": "Saturated test"})
                self.assertFalse(is_err_busy)
                payload = json.loads(out_busy)
                self.assertTrue(payload["ok"])
                self.assertEqual(payload["status"], "queued_async")
                self.assertEqual(payload["reason"], "browser_busy")
                self.assertEqual(payload["job_id"], "bg-full-slots")
            finally:
                fcntl.flock(fd1, fcntl.LOCK_UN)
                os.close(fd1)
        finally:
            fcntl.flock(fd0, fcntl.LOCK_UN)
            os.close(fd0)

    def test_mcp_sync_direct_forwards_slot_telemetry_and_preserves_schema(self) -> None:
        recorded = []

        def _fake_record_with_slot(
            bridge_root: Optional[Path] = None,
            *,
            status: str,
            role: str = "",
            model: str = "",
            thinking: str = "",
            task_type: str = "",
            task_id: Optional[str] = None,
            channel: Optional[str] = None,
            trigger_id: Optional[str] = None,
            decision_id: Optional[str] = None,
            elapsed_ms: Optional[int] = None,
            synthetic: bool = False,
            note: str = "",
            slot_id: Optional[int] = None,
            queue_wait_ms: Optional[int] = None,
        ) -> Dict[str, Any]:
            recorded.append((status, slot_id, queue_wait_ms))
            return {}

        def _fake_cmd_run(_ns: Any) -> Dict[str, Any]:
            return {
                "status": "OK",
                "task_id": "t-direct-1",
                "channel": "browser-harness",
                "result_md": "Direct ok",
                "slot_id": 3,
                "queue_wait_ms": 15,
            }

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run):
            with mock.patch.object(analytics, "record_bridge_run_event", _fake_record_with_slot):
                out_txt, is_err = self.mcp._handle_run_tool({"prompt": "Direct telemetry test"})

        self.assertFalse(is_err)
        self.assertIn("slot=3", out_txt)
        self.assertIn("queue_wait_ms=15", out_txt)
        self.assertIn(("complete", 3, 15), recorded)

        tool_names = [t["name"] for t in self.mcp.TOOL_DEFINITIONS]
        self.assertEqual(tool_names, ["autopilot", "run", "jobs", "usage"])

    def test_doctor_reports_parallel_tabs_and_max_bg_jobs(self) -> None:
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
        slots_dir = self.bridge_root / "00_STATE" / "browser_slots"
        slots_dir.mkdir(parents=True, exist_ok=True)
        fd0 = os.open(str(slots_dir / "slot_0.lock"), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd0, fcntl.LOCK_EX)
            with mock.patch.object(web_relay, "browser_status", return_value=fake_browser):
                with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                    rep = dx_ops.run_doctor(
                        offline=True,
                        workspace=str(self.ws_dir),
                        cli_root=str(self.bridge_root),
                        repo_root=REPO_ROOT,
                    )
        finally:
            fcntl.flock(fd0, fcntl.LOCK_UN)
            os.close(fd0)

        guard_chk = rep["checks_by_id"]["guard_config"]
        browser_chk = rep["checks_by_id"]["browser_channels"]
        self.assertIn("parallel_tabs=4 (busy=1/4, heavy=0/2)", guard_chk["detail"])
        self.assertIn("max_bg_jobs=12", guard_chk["detail"])
        self.assertIn("parallel_tabs=4 (busy=1/4, heavy=0/2)", browser_chk["detail"])
        self.assertEqual(guard_chk["data"]["max_parallel_tabs"], 4)
        self.assertEqual(guard_chk["data"]["max_concurrent_bg_jobs"], 12)

        human = dx_ops.format_doctor_human_summary(rep)
        self.assertIn("parallel_tabs=4 (busy=1/4, heavy=0/2)", human)
        self.assertIn("max_bg_jobs=12", human)


if __name__ == "__main__":
    unittest.main()
