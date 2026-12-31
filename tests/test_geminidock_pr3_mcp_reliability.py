#!/usr/bin/env python3
"""PR-3 router & MCP reliability tests for opt-in gemini-app channel and durable lifecycle."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import autopilot  # noqa: E402
import mcp_server as mcp  # noqa: E402
import pool_router  # noqa: E402


class PR3BaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_ctx = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp_ctx.name)
        self.b_root = self.tmp / "bridge_state"
        self.b_root.mkdir(parents=True, exist_ok=True)
        self.guard_path = self.tmp / "guard.json"

    def tearDown(self) -> None:
        self._tmp_ctx.cleanup()

    def _ctx(self, extra=None, cfg=None):
        base = {"bridge_root": str(self.b_root), "platform_name": "darwin", "env": {}}
        if extra:
            base.update(extra)
        cfg_dict = cfg if cfg is not None else {"gemini_app": {"enabled": True}}
        patches = [
            mock.patch.object(autopilot, "load_autopilot_config", return_value=dict(cfg_dict)),
            mock.patch.object(autopilot, "guard_config_path", return_value=self.guard_path),
            mock.patch.object(autopilot, "effective_no_launch", return_value=False),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return base

    def _run(self, args, ctx):
        return mcp._handle_run_tool(args, ctx=ctx)


class TestCommit1RouterAndMCP(PR3BaseTest):
    def test_is_gemini_app_enabled_strict_bool_negative_controls(self) -> None:
        bad_cfgs = [
            None,
            "invalid",
            {},
            {"gemini_app": {"enabled": False}},
            {"gemini_app": {"enabled": "true"}},
            {"gemini_app": {"enabled": 1}},
            {"gemini_app": {"enabled": "1"}},
            {"gemini_app": True},
            {"gemini_app": "enabled"},
            {"gemini_app_enabled": False},
            {"gemini_app_enabled": "true"},
            {"gemini_app_enabled": 1},
            {"gemini_app_enabled": "yes"},
        ]
        for cfg in bad_cfgs:
            with self.subTest(cfg=cfg):
                self.assertIs(pool_router.is_gemini_app_enabled(cfg), False)
        self.assertIs(pool_router.is_gemini_app_enabled({"gemini_app": {"enabled": True}}), True)
        self.assertIs(pool_router.is_gemini_app_enabled({"gemini_app_enabled": True}), True)

    def test_explicit_gemini_app_plan_darwin_only_empty_fallbacks_and_airgap(self) -> None:
        plan = pool_router.select_execution_plan(
            prompt="summarize repo",
            mode="gemini-app",
            cfg={"gemini_app": {"enabled": True}},
            platform_name="darwin",
            allow_live_probe=False,
        )
        self.assertEqual(plan.primary.pool, "gemini-app")
        self.assertEqual(plan.primary.channel, "gemini-app")
        self.assertEqual(plan.fallbacks, ())

        for cfg in ({}, {"gemini_app": {"enabled": False}}, {"gemini_app": {"enabled": "true"}}):
            with self.assertRaises(ValueError):
                pool_router.select_execution_plan(prompt="x", mode="gemini-app", cfg=cfg, platform_name="darwin", allow_live_probe=False)

        for plat in ("linux", "win32"):
            with self.assertRaises(ValueError):
                pool_router.select_execution_plan(prompt="x", mode="gemini-app", cfg={"gemini_app": {"enabled": True}}, platform_name=plat, allow_live_probe=False)

        with self.assertRaises(ValueError):
            pool_router.select_execution_plan(prompt="x", mode="gemini-app", cfg={"gemini_app": {"enabled": True}, "airgap": True}, platform_name="darwin", allow_live_probe=False)

    def test_auto_mode_never_selects_gemini_app_even_all_pools_down_and_cb_open(self) -> None:
        cfg = {
            "gemini_app": {"enabled": True},
            "gemini_app_enabled": True,
            "model_cascade_enabled": True,
            "prefer_http_api": True,
        }
        with mock.patch.object(pool_router, "is_web_circuit_breaker_open_fast", return_value=True), \
                mock.patch.object(pool_router, "probe_local_llm_with_fallbacks", return_value=(False, {})), \
                mock.patch.object(pool_router, "check_http_api_available", return_value=(False, {})), \
                mock.patch.object(pool_router, "detect_host_capability_profile", return_value={"local_llm_source": "none", "auto_channel": "browser-harness"}), \
                mock.patch.object(pool_router, "resolve_account_urls", return_value=[(0, "https://gemini.google.com/app")]):
            for model in (None, "gemini-app"):
                plan = pool_router.select_execution_plan(prompt="heavy architecture question", task_type="architecture", mode="auto", model=model, cfg=cfg, bridge_root=str(self.b_root), allow_live_probe=False, platform_name="darwin")
                self.assertNotEqual(plan.primary.pool, "gemini-app")
                self.assertNotEqual(plan.primary.channel, "gemini-app")
                self.assertTrue(all(f.pool != "gemini-app" and f.channel != "gemini-app" for f in plan.fallbacks))
        casc = pool_router.build_model_cascade("gemini-app", "High", primary_pool="gemini-app", cfg=cfg)
        self.assertTrue(all(p != "gemini-app" for p, _m, _t in casc))

    def test_mcp_tool_cap_and_public_mode_enum_excludes_gemini_app(self) -> None:
        self.assertLessEqual(len(mcp.TOOL_DEFINITIONS), 8)
        self.assertEqual(len(mcp.TOOL_DEFINITIONS), 4)
        names = [t["name"] for t in mcp.TOOL_DEFINITIONS]
        self.assertEqual(sorted(names), ["autopilot", "jobs", "run", "usage"])
        run_tool = next(t for t in mcp.TOOL_DEFINITIONS if t["name"] == "run")
        self.assertNotIn("gemini-app", run_tool["inputSchema"]["properties"]["mode"]["enum"])

    def test_mcp_explicit_mode_disabled_or_invalid_config_rejected(self) -> None:
        for cfg in ({"gemini_app": {"enabled": False}}, {"gemini_app": {"enabled": "true"}}, {"gemini_app_enabled": 1}, {}):
            runner = mock.Mock(return_value={"ok": True})
            ctx = self._ctx({"gemini_app_dispatcher": runner}, cfg=cfg)
            out, is_err = self._run({"prompt": "hello", "mode": "gemini-app"}, ctx)
            self.assertTrue(is_err)
            self.assertIn("gemini_app_disabled", out)
            runner.assert_not_called()

    def test_mcp_explicit_mode_non_darwin_and_airgap_rejected(self) -> None:
        runner = mock.Mock(return_value={"ok": True})
        ctx = self._ctx({"gemini_app_dispatcher": runner, "platform_name": "linux"})
        out, is_err = self._run({"prompt": "hello", "mode": "gemini-app"}, ctx)
        self.assertTrue(is_err)
        self.assertIn("unsupported_platform", out)
        runner.assert_not_called()

        air_ctx = self._ctx({"gemini_app_dispatcher": runner}, cfg={"gemini_app": {"enabled": True}, "airgap": True})
        out2, is_err2 = self._run({"prompt": "hello", "mode": "gemini-app"}, air_ctx)
        self.assertTrue(is_err2)
        self.assertIn("airgap", out2)
        runner.assert_not_called()

    def test_mcp_task_mode_single_dispatch_gate(self) -> None:
        ctx = self._ctx()
        out, is_err = self._run({"prompt": "task mode run", "mode": "gemini-app", "session_id": "s1"}, ctx)
        self.assertTrue(is_err)
        payload = json.loads(out)
        self.assertEqual(payload["error"], "single_dispatch_unavailable")
        self.assertFalse(payload["ok"])

        runner = mock.Mock(return_value={"ok": True, "conv_id": "c-gate"})
        ctx_allow = self._ctx({"gemini_app_runner": runner})
        out2, is_err2 = self._run({"prompt": "task mode run", "mode": "gemini-app", "session_id": "s1", "allow_upstream_autocontinue": True}, ctx_allow)
        self.assertFalse(is_err2, out2)
        self.assertEqual(runner.call_count, 1)

        runner_sd = mock.Mock(return_value={"ok": True, "conv_id": "c-sd"})
        ctx_sd = self._ctx({"gemini_app_dispatcher": runner_sd})
        out3, is_err3 = self._run({"prompt": "task mode run", "mode": "gemini-app", "session_id": "s1"}, ctx_sd)
        self.assertFalse(is_err3, out3)
        self.assertEqual(runner_sd.call_count, 1)

    def test_mcp_followup_binding_and_mode_escalation_negative_controls(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "conv-1", "result": "done"})
        ctx = self._ctx({"gemini_app_dispatcher": runner})
        args1 = {
            "prompt": "first run",
            "mode": "gemini-app",
            "gemini_app_mode": "readonly",
            "session_id": "sess-A",
            "owner": "owner-A",
            "conv_id": "conv-1",
            "task_id": "task-1",
        }
        out1, err1 = self._run(args1, ctx)
        self.assertFalse(err1, out1)
        rec1 = json.loads(out1)
        self.assertTrue(rec1["ok"])
        jfiles = list((self.b_root / "00_STATE" / "gemini_app_jobs").glob("*.json"))
        self.assertEqual(len(jfiles), 1)
        self.assertEqual(stat.S_IMODE(jfiles[0].stat().st_mode), 0o600)
        rec_disk = json.loads(jfiles[0].read_text(encoding="utf-8"))
        for k, v in (("channel", "gemini-app"), ("mode", "readonly"), ("owner", "owner-A"), ("task_id", "task-1"), ("conv_id", "conv-1")):
            self.assertEqual(rec_disk[k], v)
        self.assertTrue(rec_disk["session_hash"])

        # Cross-session followup rejected
        out_s, err_s = self._run({**args1, "session_id": "sess-B"}, ctx)
        self.assertTrue(err_s)
        self.assertIn("followup_binding_mismatch", out_s)
        self.assertIn("session_hash", out_s)

        # Cross-owner followup rejected
        out_o, err_o = self._run({**args1, "owner": "owner-B"}, ctx)
        self.assertTrue(err_o)
        self.assertIn("followup_binding_mismatch", out_o)
        self.assertIn("owner", out_o)

        # readonly -> edit escalation on followup rejected
        out_e, err_e = self._run({**args1, "gemini_app_mode": "edit"}, ctx)
        self.assertTrue(err_e)
        self.assertIn("escalation", out_e)
        self.assertIn("readonly", out_e)

        # Cross-task mismatch on same conv rejected
        out_t, err_t = self._run({**args1, "task_id": "task-other"}, ctx)
        self.assertTrue(err_t)

        self.assertEqual(runner.call_count, 1)
        # Default gemini_app_mode is readonly when omitted on matching followup
        out_ok, err_ok = self._run({"prompt": "followup", "mode": "gemini-app", "session_id": "sess-A", "owner": "owner-A", "conv_id": "conv-1"}, ctx)
        self.assertFalse(err_ok, out_ok)
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(rec1["mode"], "readonly")


class TestCommit2LifecycleAndReliability(PR3BaseTest):
    def _jobs_call(self, args):
        return mcp._handle_jobs_tool({**args, "bridge_root": str(self.b_root)})

    def _write_prepared(self, jid, **extra):
        now = time.time()
        rec = {
            "job_id": jid,
            "channel": "gemini-app",
            "mode": "readonly",
            "session_hash": "sh1",
            "owner": "own1",
            "task_id": f"t-{jid}",
            "conv_id": None,
            "state": "PREPARED",
            "status": "running",
            "state_history": ["PREPARED"],
            "auto_retried": False,
            "created_ts": now,
            "updated_ts": now,
        }
        rec.update(extra)
        p = mcp._gemini_app_job_path(self.b_root, jid)
        mcp._write_json_0600(p, rec)
        return p, rec

    def test_lifecycle_succeeded_and_failed_transitions_0600_and_jobs_query(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "conv-life", "result": "answer text"})
        ctx = self._ctx({"gemini_app_dispatcher": runner})
        out, is_err = self._run({"prompt": "ok task", "mode": "gemini-app", "session_id": "s-life", "owner": "o-life", "task_id": "task-life"}, ctx)
        self.assertFalse(is_err, out)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertEqual(res["state"], "SUCCEEDED")
        self.assertEqual(runner.call_count, 1)

        jpath = mcp._gemini_app_job_path(self.b_root, res["job_id"])
        self.assertEqual(stat.S_IMODE(jpath.stat().st_mode), 0o600)
        disk = json.loads(jpath.read_text(encoding="utf-8"))
        self.assertEqual(disk["state_history"], ["PREPARED", "SENT", "RUNNING", "SUCCEEDED"])
        self.assertFalse(disk["auto_retried"])
        self.assertEqual(disk["channel"], "gemini-app")
        self.assertEqual(disk["conv_id"], "conv-life")
        self.assertEqual(disk["owner"], "o-life")

        st_out, st_err = self._jobs_call({"action": "status", "job_id": res["job_id"]})
        self.assertFalse(st_err)
        st_res = json.loads(st_out)
        self.assertEqual(st_res["state"], "SUCCEEDED")
        self.assertEqual(st_res["job"]["state"], "SUCCEEDED")

        fail_runner = mock.Mock(return_value={"ok": False, "status": "failed", "error": "clean failure"})
        ctx_f = self._ctx({"gemini_app_dispatcher": fail_runner})
        out_f, _ = self._run({"prompt": "fail task", "mode": "gemini-app", "session_id": "s-life"}, ctx_f)
        res_f = json.loads(out_f)
        self.assertFalse(res_f["ok"])
        self.assertEqual(res_f["state"], "FAILED")
        self.assertEqual(fail_runner.call_count, 1)
        disk_f = json.loads(mcp._gemini_app_job_path(self.b_root, res_f["job_id"]).read_text(encoding="utf-8"))
        self.assertEqual(disk_f["state_history"], ["PREPARED", "SENT", "RUNNING", "FAILED"])

    def test_lifecycle_cancelled_pre_submit_and_post_submit(self) -> None:
        p, rec = self._write_prepared("ga-cancel-pre")
        ev = mock.Mock()
        ev.is_set.return_value = True
        runner = mock.Mock(return_value={"ok": True})
        final = mcp._execute_gemini_app_job(self.b_root, "ga-cancel-pre", {"job_id": "ga-cancel-pre", "prompt": "x"}, runner=runner, cancel_event=ev)
        self.assertEqual(final["state"], "CANCELLED")
        self.assertEqual(final["state_history"], ["PREPARED", "CANCELLED"])
        runner.assert_not_called()

        runner_post = mock.Mock(return_value={"ok": False, "status": "cancelled", "cancelled": True})
        self._write_prepared("ga-cancel-post")
        final2 = mcp._execute_gemini_app_job(self.b_root, "ga-cancel-post", {"job_id": "ga-cancel-post", "prompt": "x"}, runner=runner_post)
        self.assertEqual(final2["state"], "CANCELLED")
        self.assertEqual(final2["state_history"], ["PREPARED", "SENT", "RUNNING", "CANCELLED"])
        self.assertEqual(runner_post.call_count, 1)

    def test_post_sent_crash_and_timeout_maybe_sent_zero_auto_retry(self) -> None:
        for label, exc in (("crash", RuntimeError("simulated crash after send")), ("timeout", TimeoutError("simulated upstream timeout"))):
            with self.subTest(label=label):
                runner = mock.Mock(side_effect=exc)
                jid = f"ga-post-{label}"
                self._write_prepared(jid)
                final = mcp._execute_gemini_app_job(self.b_root, jid, {"job_id": jid, "prompt": "x"}, runner=runner)
                self.assertEqual(final["state"], "MAYBE_SENT")
                self.assertEqual(final["state_history"], ["PREPARED", "SENT", "RUNNING", "MAYBE_SENT"])
                self.assertFalse(final["auto_retried"])
                self.assertEqual(runner.call_count, 1)

                # Re-execution attempts or recovery sweeps must never dispatch again
                again = mcp._execute_gemini_app_job(self.b_root, jid, {"job_id": jid, "prompt": "x"}, runner=runner)
                self.assertEqual(again["state"], "MAYBE_SENT")
                mcp._recover_gemini_app_jobs(self.b_root)
                st_out, _ = self._jobs_call({"action": "status", "job_id": jid})
                self.assertEqual(json.loads(st_out)["state"], "MAYBE_SENT")
                self.assertEqual(runner.call_count, 1)

        # Explicit maybe_sent status from runner also maps to MAYBE_SENT
        r_ms = mock.Mock(return_value={"ok": False, "status": "maybe_sent", "code": "maybe_sent"})
        self._write_prepared("ga-explicit-ms")
        final_ms = mcp._execute_gemini_app_job(self.b_root, "ga-explicit-ms", {"prompt": "x"}, runner=r_ms)
        self.assertEqual(final_ms["state"], "MAYBE_SENT")
        self.assertEqual(r_ms.call_count, 1)

    def test_crash_recovery_never_assumes_unsent(self) -> None:
        for jid, st in (("ga-crash-sent", "SENT"), ("ga-crash-run", "RUNNING")):
            p, _ = self._write_prepared(jid, state=st, state_history=["PREPARED", "SENT"] + (["RUNNING"] if st == "RUNNING" else []), sent_ts=time.time() - 5)
            disk = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(disk["state"], st)
        self._write_prepared("ga-crash-prep")

        # Stale records are not in _GA_LIVE_JOBS (simulating a crashed prior process)
        mcp._recover_gemini_app_jobs(self.b_root)
        d_sent = json.loads(mcp._gemini_app_job_path(self.b_root, "ga-crash-sent").read_text(encoding="utf-8"))
        d_run = json.loads(mcp._gemini_app_job_path(self.b_root, "ga-crash-run").read_text(encoding="utf-8"))
        d_prep = json.loads(mcp._gemini_app_job_path(self.b_root, "ga-crash-prep").read_text(encoding="utf-8"))
        self.assertEqual(d_sent["state"], "MAYBE_SENT")
        self.assertEqual(d_run["state"], "MAYBE_SENT")
        self.assertNotIn("SENT", d_prep["state_history"][1:])
        self.assertEqual(d_prep["state"], "PREPARED")

        # Invalid lifecycle transitions (terminal -> SENT or MAYBE_SENT -> PREPARED) are rejected
        jpath_ms = mcp._gemini_app_job_path(self.b_root, "ga-crash-sent")
        with self.assertRaises(ValueError):
            mcp._set_ga_state(jpath_ms, "SENT")
        self.assertEqual(json.loads(jpath_ms.read_text(encoding="utf-8"))["state"], "MAYBE_SENT")

    def test_wait_seconds_clamped_graceful_running_without_cancelling(self) -> None:
        self.assertEqual(mcp._clamp_gemini_app_wait_seconds(999.0), 145.0)
        self.assertEqual(mcp._clamp_gemini_app_wait_seconds(float("inf")), 145.0)
        self.assertEqual(mcp._clamp_gemini_app_wait_seconds(-3.0), 0.0)
        self.assertEqual(mcp._clamp_gemini_app_wait_seconds(None), 145.0)

        release = threading.Event()
        def _slow_runner(req):
            release.wait(timeout=3.0)
            return {"ok": True, "status": "ok", "conv_id": "conv-slow", "result": "slow done"}

        runner = mock.Mock(side_effect=_slow_runner)
        ctx = self._ctx({"gemini_app_dispatcher": runner})
        t0 = time.monotonic()
        out, is_err = self._run({"prompt": "slow task", "mode": "gemini-app", "wait_seconds": 0.08}, ctx)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.assertFalse(is_err, out)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "running")
        self.assertTrue(res["timed_out"])
        self.assertTrue(res["job_id"])
        self.assertEqual(res["wait_seconds"], 0.08)
        self.assertEqual(runner.call_count, 1)

        # Task is still running and completes later via jobs wait (never cancelled)
        release.set()
        w_out, w_err = self._jobs_call({"action": "wait", "job_id": res["job_id"], "wait_seconds": 5.0})
        self.assertTrue(w_err is False, w_out)
        w_res = json.loads(w_out)
        self.assertEqual(w_res["state"], "SUCCEEDED")
        self.assertEqual(runner.call_count, 1)

    def test_background_true_immediate_return(self) -> None:
        release = threading.Event()
        def _slow_bg(req):
            release.wait(timeout=3.0)
            return {"ok": True, "status": "ok", "conv_id": "conv-bg"}

        runner = mock.Mock(side_effect=_slow_bg)
        ctx = self._ctx({"gemini_app_dispatcher": runner})
        t0 = time.monotonic()
        out, is_err = self._run({"prompt": "bg task", "mode": "gemini-app", "background": True}, ctx)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.assertFalse(is_err, out)
        res = json.loads(out)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "running")
        self.assertTrue(res["job_id"])

        release.set()
        w_out, _ = self._jobs_call({"action": "wait", "job_id": res["job_id"], "wait_seconds": 5.0})
        self.assertEqual(json.loads(w_out)["state"], "SUCCEEDED")
        self.assertEqual(runner.call_count, 1)

    def test_timeout_min_alias_bounds_and_conflict_rejection(self) -> None:
        seen = []
        def _runner(req):
            seen.append(req)
            return {"ok": True, "status": "ok"}

        runner = mock.Mock(side_effect=_runner)
        ctx = self._ctx({"gemini_app_dispatcher": runner})
        out, is_err = self._run({"prompt": "tmo", "mode": "gemini-app", "timeout_min": 2.5}, ctx)
        self.assertFalse(is_err, out)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["timeout_min"], 2.5)
        self.assertEqual(seen[0]["timeout_seconds"], 150.0)
        self.assertEqual(runner.call_count, 1)

        # Default upstream runner receives timeout_min directly via gemini_app_backend
        import gemini_app_backend as gab
        with mock.patch.object(gab, "run_gemini_app_task", return_value={"ok": True, "status": "ok"}) as mock_upstream:
            out_up, err_up = self._run({"prompt": "upstream", "mode": "gemini-app", "timeout_min": 4, "allow_upstream_autocontinue": True}, self._ctx())
            self.assertFalse(err_up, out_up)
            self.assertEqual(mock_upstream.call_count, 1)
            self.assertEqual(mock_upstream.call_args.kwargs["timeout_min"], 4.0)

        # Conflict timeout_seconds + timeout_min
        conf_out, conf_err = self._run({"prompt": "conflict", "mode": "gemini-app", "timeout_seconds": 60, "timeout_min": 2}, ctx)
        self.assertTrue(conf_err)
        self.assertIn("conflicting_timeout", conf_out)
        self.assertIn("timeout_min", conf_out)
        self.assertIn("timeout_seconds", conf_out)

        for bad in (0, -1, float("nan"), float("inf"), "abc", True):
            with self.subTest(bad=bad):
                b_out, b_err = self._run({"prompt": "bad", "mode": "gemini-app", "timeout_min": bad}, ctx)
                self.assertTrue(b_err)
                self.assertIn("invalid_timeout_min", b_out)
        self.assertEqual(runner.call_count, 1)

    def test_pre_submit_pool_all_busy_backoff_3x10s_and_deadline(self) -> None:
        # 3 busy checks followed by free slot -> 3 sleeps of 10s while PREPARED, then SENT once
        p, _ = self._write_prepared("ga-bo-ok")
        sleeps = []
        observed_states = []
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        probe = mock.Mock(side_effect=[True, True, True, False])
        def _sleep(s):
            sleeps.append(s)
            observed_states.append(json.loads(p.read_text(encoding="utf-8"))["state"])
        final = mcp._execute_gemini_app_job(self.b_root, "ga-bo-ok", {"prompt": "x"}, runner=runner, pool_busy_fn=probe, sleep_fn=_sleep, total_timeout_s=120.0)
        self.assertEqual(sleeps, [10.0, 10.0, 10.0])
        self.assertEqual(observed_states, ["PREPARED", "PREPARED", "PREPARED"])
        self.assertEqual(final["state"], "SUCCEEDED")
        self.assertEqual(final["state_history"], ["PREPARED", "SENT", "RUNNING", "SUCCEEDED"])
        self.assertEqual(runner.call_count, 1)

        # Persistent busy with fake monotonic clock and 25s total deadline stays strictly inside deadline
        clock = {"t": 500.0}
        sleeps_dl = []
        def _sleep_fake(s):
            sleeps_dl.append(s)
            clock["t"] += float(s)
        runner_busy = mock.Mock(return_value={"ok": True})
        self._write_prepared("ga-bo-dl")
        with mock.patch("time.monotonic", side_effect=lambda: clock["t"]):
            final_dl = mcp._execute_gemini_app_job(self.b_root, "ga-bo-dl", {"prompt": "x"}, runner=runner_busy, pool_busy_fn=lambda: True, sleep_fn=_sleep_fake, deadline=clock["t"] + 25.0)
        self.assertAlmostEqual(clock["t"] - 500.0, sum(sleeps_dl), places=6)
        self.assertLessEqual(clock["t"], 525.0 + 1e-6)
        self.assertTrue(all(s <= 10.0 for s in sleeps_dl))
        self.assertLessEqual(len(sleeps_dl), 3)
        self.assertEqual(sum(sleeps_dl), 25.0)
        self.assertEqual(sleeps_dl, [10.0, 10.0, 5.0])
        self.assertEqual(final_dl["state"], "FAILED")
        self.assertEqual(final_dl["state_history"], ["PREPARED", "FAILED"])
        self.assertNotIn("SENT", final_dl["state_history"])
        runner_busy.assert_not_called()

        # Persistent busy with large deadline stops after max 3 retries x 10.0s
        clock2 = {"t": 100.0}
        sleeps3 = []
        def _sleep2(s):
            sleeps3.append(s)
            clock2["t"] += s
        self._write_prepared("ga-bo-exhaust")
        with mock.patch("time.monotonic", side_effect=lambda: clock2["t"]):
            fin_ex = mcp._execute_gemini_app_job(self.b_root, "ga-bo-exhaust", {"prompt": "x"}, runner=runner_busy, pool_busy_fn=lambda: True, sleep_fn=_sleep2, total_timeout_s=600.0)
        self.assertEqual(sleeps3, [10.0, 10.0, 10.0])
        self.assertEqual(fin_ex["state"], "FAILED")
        self.assertEqual(fin_ex["code"], "pool_all_busy")
        runner_busy.assert_not_called()

    def test_post_submit_zero_backoff_and_single_call(self) -> None:
        sleep_mock = mock.Mock()
        runner = mock.Mock(side_effect=TimeoutError("upstream timed out after send"))
        self._write_prepared("ga-post-nobackoff")
        fin = mcp._execute_gemini_app_job(
            self.b_root,
            "ga-post-nobackoff",
            {"prompt": "x"},
            runner=runner,
            pool_busy_fn=lambda: False,
            sleep_fn=sleep_mock,
            total_timeout_s=60.0,
        )
        self.assertEqual(fin["state"], "MAYBE_SENT")
        self.assertEqual(runner.call_count, 1)
        sleep_mock.assert_not_called()

        # Even an ambiguous post-submit error mentioning pool_all_busy never retries or sleeps post-SENT
        runner2 = mock.Mock(return_value={"ok": False, "code": "pool_all_busy", "error": "pool_all_busy"})
        self._write_prepared("ga-post-nobackoff-2")
        fin2 = mcp._execute_gemini_app_job(self.b_root, "ga-post-nobackoff-2", {"prompt": "x"}, runner=runner2, pool_busy_fn=lambda: False, sleep_fn=sleep_mock)
        self.assertIn(fin2["state"], ("MAYBE_SENT", "FAILED"))
        self.assertEqual(runner2.call_count, 1)
        sleep_mock.assert_not_called()

    def test_runner_none_autocontinue_fails_closed_without_prepared_or_cmd_run(self) -> None:
        import bridge

        orig_resolver = mcp._gemini_app_single_dispatch_runner
        mcp._gemini_app_single_dispatch_runner = lambda _ctx, _cfg: (None, False)
        try:
            with mock.patch.object(bridge, "cmd_run", side_effect=AssertionError("cmd_run must not be called")) as cmd_mock:
                out, is_err = self._run(
                    {"prompt": "no runner", "mode": "gemini-app", "allow_upstream_autocontinue": True},
                    self._ctx(),
                )
                self.assertTrue(is_err, out)
                self.assertEqual(json.loads(out)["error"], "single_dispatch_unavailable")
                cmd_mock.assert_not_called()
        finally:
            mcp._gemini_app_single_dispatch_runner = orig_resolver

        records = mcp._list_gemini_app_job_records(self.b_root)
        self.assertFalse(any(r.get("state") == "PREPARED" for r in records))

        self._write_prepared("ga-none-runner-direct")
        final = mcp._execute_gemini_app_job(
            self.b_root,
            "ga-none-runner-direct",
            {"prompt": "x"},
            runner=None,
            total_timeout_s=30.0,
        )
        self.assertEqual(final["state"], "FAILED")
        self.assertEqual(final["error"], "single_dispatch_unavailable")
        self.assertNotIn("SENT", final["state_history"])

    def test_concurrent_followups_serialized_by_state_lock(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "state": "SUCCEEDED", "result": "ok"})
        ctx = self._ctx({"gemini_app_dispatcher": runner})

        def _race(conv, arg_overrides):
            barrier = threading.Barrier(len(arg_overrides))
            results = [None] * len(arg_overrides)

            def _worker(i, extra):
                barrier.wait(timeout=5.0)
                results[i] = self._run(
                    {
                        "prompt": "race",
                        "mode": "gemini-app",
                        "session_id": "sess-race",
                        "conv_id": conv,
                        "wait_seconds": 5.0,
                        **extra,
                    },
                    ctx,
                )

            threads = [
                threading.Thread(target=_worker, args=(i, extra))
                for i, extra in enumerate(arg_overrides)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)
            return results

        owner_results = _race("conv-owner-race", [{"owner": f"owner-{i}"} for i in range(6)])
        self.assertTrue(all(r is not None for r in owner_results))
        owner_ok = [r for r in owner_results if not r[1]]
        owner_bad = [json.loads(r[0]) for r in owner_results if r[1]]
        self.assertEqual(len(owner_ok), 1)
        self.assertEqual(len(owner_bad), 5)
        self.assertTrue(all("followup_binding_mismatch:owner" in d["error"] for d in owner_bad))

        mode_results = _race(
            "conv-mode-race",
            [{"owner": "same-owner", "gemini_app_mode": mode} for mode in ("readonly", "edit")],
        )
        mode_ok = [r for r in mode_results if not r[1]]
        mode_bad = [json.loads(r[0]) for r in mode_results if r[1]]
        self.assertEqual(len(mode_ok), 1)
        self.assertEqual(len(mode_bad), 1)
        self.assertTrue(all("followup_" in d["error"] for d in mode_bad))

        recs = mcp._list_gemini_app_job_records(self.b_root)
        for conv in ("conv-owner-race", "conv-mode-race"):
            conv_recs = [r for r in recs if r.get("conv_id") == conv]
            self.assertEqual(len(conv_recs), 1)
        self.assertEqual(runner.call_count, 2)


if __name__ == "__main__":
    unittest.main()
