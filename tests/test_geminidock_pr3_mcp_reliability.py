#!/usr/bin/env python3
"""PR-3 tests covering all 12 Dot Astra NO_GO invariants for router & MCP reliability."""
from __future__ import annotations

import contextlib
import copy
import json
import os
import select
import stat
import subprocess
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
import gemini_app_backend as gab  # noqa: E402
import mcp_server as mcp  # noqa: E402
import pool_router  # noqa: E402


class PR3BaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp_ctx = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp_ctx.name).resolve()
        self.b_root = self.tmp / "bridge_state"
        self.b_root.mkdir(parents=True, exist_ok=True)
        self.guard_path = self.tmp / "guard.json"
        self._cfg = {"gemini_app": {"enabled": True}}
        self._patches = [
            mock.patch.object(autopilot, "load_autopilot_config", side_effect=lambda: copy.deepcopy(self._cfg)),
            mock.patch.object(autopilot, "guard_config_path", return_value=self.guard_path),
            mock.patch.object(autopilot, "effective_no_launch", return_value=False),
            mock.patch.object(autopilot, "list_jobs", return_value=[]),
            mock.patch.dict(os.environ, {
                "AGY_GEMINI_BRIDGE_ROOT": str(self.b_root),
                "AGY_BRIDGE_ROOT": str(self.b_root),
            }, clear=False),
        ]
        for p in self._patches:
            p.start()
        self.ctx_a = {"owner": "owner-A", "session_id": "sess-A", "env": {}}
        self.ctx_b = {"owner": "owner-B", "session_id": "sess-B", "env": {}}

    def tearDown(self) -> None:
        mcp.shutdown_gemini_app_workers(timeout_s=3.0)
        for p in reversed(self._patches):
            p.stop()
        self._tmp_ctx.cleanup()

    @contextlib.contextmanager
    def _guard_cfg(self, cfg):
        prev = self._cfg
        self._cfg = cfg
        try:
            yield
        finally:
            self._cfg = prev

    def _run(self, args, ctx=None, platform_name=None):
        if platform_name is None:
            return mcp._handle_run_tool(args, ctx=ctx if ctx is not None else self.ctx_a)
        return mcp._handle_run_tool(args, ctx=ctx if ctx is not None else self.ctx_a, _platform_name=platform_name)

    def _jobs(self, args, ctx=None):
        return mcp._handle_jobs_tool(args, ctx=ctx if ctx is not None else self.ctx_a)

    def _write_prepared(self, jid, ctx=None, **extra):
        now = time.time()
        c = ctx if ctx is not None else self.ctx_a
        owner, shash = mcp._ga_caller_identity(c)
        rec = {
            "job_id": jid,
            "channel": "gemini-app",
            "mode": "readonly",
            "session_hash": shash,
            "owner": owner,
            "task_id": f"t-{jid}",
            "conv_id": None,
            "state": "PREPARED",
            "status": "running",
            "state_history": ["PREPARED"],
            "auto_retried": None,
            "retry_status": "UNKNOWN",
            "created_ts": now,
            "updated_ts": now,
        }
        rec.update(extra)
        p = mcp._gemini_app_job_path(self.b_root, jid)
        mcp._write_json_0600(p, rec)
        return p, rec

    def _seed_completed_run(self, runner=None, ctx=None, conv_id="conv-seed"):
        r = runner or mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": conv_id, "result": "seed ok"})
        base_ctx = ctx if ctx is not None else self.ctx_a
        out, is_err = self._run({"prompt": "seed run", "mode": "gemini-app"}, ctx={"gemini_app_dispatcher": r, **base_ctx})
        if is_err:
            raise AssertionError(f"seed run failed: {out}")
        res = json.loads(out)
        return r, res


class TestRouterAndExplicitModeGates(PR3BaseTest):
    def test_p07_router_strict_nested_bool_flag(self) -> None:
        bad_cfgs = [
            None,
            "invalid",
            {},
            {"gemini_app": {"enabled": False}},
            {"gemini_app": {"enabled": False}, "gemini_app_enabled": True},
            {"gemini_app_enabled": True},
            {"gemini_app": {"enabled": "true"}},
            {"gemini_app": {"enabled": 1}},
            {"gemini_app": {"enabled": "1"}},
            {"gemini_app": True},
        ]
        for cfg in bad_cfgs:
            with self.subTest(cfg=cfg):
                self.assertIs(pool_router.is_gemini_app_enabled(cfg), False)
        self.assertIs(pool_router.is_gemini_app_enabled({"gemini_app": {"enabled": True}}), True)

    def test_router_auto_mode_never_selects_gemini_app_and_explicit_plan(self) -> None:
        cfg = {"gemini_app": {"enabled": True}, "gemini_app_enabled": True}
        with mock.patch.object(pool_router, "is_web_circuit_breaker_open_fast", return_value=True), \
                mock.patch.object(pool_router, "probe_local_llm_with_fallbacks", return_value=(False, {})), \
                mock.patch.object(pool_router, "check_http_api_available", return_value=(False, {})), \
                mock.patch.object(pool_router, "detect_host_capability_profile", return_value={"local_llm_source": "none", "auto_channel": "browser-harness"}), \
                mock.patch.object(pool_router, "resolve_account_urls", return_value=[(0, "https://gemini.google.com/app")]):
            for model in (None, "gemini-app"):
                plan = pool_router.select_execution_plan(prompt="arch", task_type="architecture", mode="auto", model=model, cfg=cfg, allow_live_probe=False, platform_name="darwin")
                self.assertNotEqual(plan.primary.pool, "gemini-app")
                self.assertNotEqual(plan.primary.channel, "gemini-app")
                self.assertTrue(all(f.pool != "gemini-app" for f in plan.fallbacks))
        casc = pool_router.build_model_cascade("gemini-app", "High", primary_pool="gemini-app", cfg=cfg)
        self.assertTrue(all(p != "gemini-app" for p, _m, _t in casc))

        plan = pool_router.select_execution_plan(prompt="ok", mode="gemini-app", cfg={"gemini_app": {"enabled": True}}, platform_name="darwin", allow_live_probe=False)
        self.assertEqual((plan.primary.pool, plan.primary.channel, plan.fallbacks), ("gemini-app", "gemini-app", ()))
        for plat in ("linux", "win32"):
            with self.assertRaises(ValueError):
                pool_router.select_execution_plan(prompt="x", mode="gemini-app", cfg={"gemini_app": {"enabled": True}}, platform_name=plat, allow_live_probe=False)
        with self.assertRaises(ValueError):
            pool_router.select_execution_plan(prompt="x", mode="gemini-app", cfg={"gemini_app": {"enabled": True}, "airgap": True}, platform_name="darwin", allow_live_probe=False)

    def test_tool_cap_public_mode_enum_and_clean_schema(self) -> None:
        self.assertEqual(len(mcp.TOOL_DEFINITIONS), 4)
        self.assertLessEqual(len(mcp.TOOL_DEFINITIONS), 8)
        self.assertEqual(sorted(t["name"] for t in mcp.TOOL_DEFINITIONS), ["autopilot", "jobs", "run", "usage"])
        run_tool = next(t for t in mcp.TOOL_DEFINITIONS if t["name"] == "run")
        self.assertNotIn("gemini-app", run_tool["inputSchema"]["properties"]["mode"]["enum"])
        self.assertNotIn("gemini-app", run_tool["inputSchema"]["properties"]["mode"]["description"])
        for k in ("owner", "session_id", "platform_name", "bridge_root"):
            self.assertNotIn(k, run_tool["inputSchema"]["properties"])
        jobs_tool = next(t for t in mcp.TOOL_DEFINITIONS if t["name"] == "jobs")
        sf_enum = jobs_tool["inputSchema"]["properties"]["status_filter"]["enum"]
        for sf in ("maybe_sent", "prepared", "sent", "succeeded", "failed", "cancelled", "running"):
            self.assertIn(sf, sf_enum)

    def test_mcp_explicit_disabled_or_invalid_nested_flag_rejected(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        for cfg in (
            {"gemini_app": {"enabled": False}, "gemini_app_enabled": True},
            {"gemini_app": {"enabled": "true"}},
            {"gemini_app_enabled": True},
            {},
        ):
            with self.subTest(cfg=cfg), self._guard_cfg(cfg):
                out, is_err = self._run({"prompt": "hello", "mode": "gemini-app"}, ctx={"gemini_app_dispatcher": runner, **self.ctx_a})
                self.assertTrue(is_err)
                self.assertIn("gemini_app_disabled", out)
        runner.assert_not_called()

    def test_p05_real_platform_and_caller_platform_forge_rejected(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        out, is_err = self._run({"prompt": "hi", "mode": "gemini-app", "platform_name": "darwin"}, ctx=ctx)
        self.assertTrue(is_err)
        self.assertIn("platform_name_argument_forbidden", out)
        runner.assert_not_called()

        out_l, err_l = self._run({"prompt": "hi", "mode": "gemini-app"}, ctx=ctx, platform_name="linux")
        self.assertTrue(err_l)
        self.assertEqual(json.loads(out_l)["code"], "gemini_app_unsupported_platform")
        runner.assert_not_called()

    def test_p12_unsupported_constraints_rejected_not_dropped(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        for extra, marker in (
            ({"files": "a.py"}, "files"),
            ({"files": ["a.py"]}, "files"),
            ({"diff": True}, "diff"),
            ({"no_launch": True}, "no_launch"),
        ):
            with self.subTest(extra=extra):
                out, is_err = self._run({"prompt": "x", "mode": "gemini-app", **extra}, ctx=ctx)
                self.assertTrue(is_err)
                self.assertIn("unsupported_constraint", out)
                self.assertIn(marker, out)
        runner.assert_not_called()


class TestSingleDispatchAndOutcomeClassification(PR3BaseTest):
    def test_p01_no_config_self_attested_single_dispatch(self) -> None:
        cfg = {"gemini_app": {"enabled": True, "single_dispatch_enabled": True}, "single_dispatch_enabled": True}
        with self._guard_cfg(cfg), mock.patch.object(mcp, "GEMINI_APP_SINGLE_DISPATCH_RUNNER", None), \
                mock.patch.object(gab, "run_gemini_app_task", return_value={"ok": True, "status": "ok"}) as upstream:
            out, is_err = self._run({"prompt": "self attest", "mode": "gemini-app"})
            self.assertTrue(is_err)
            self.assertEqual(json.loads(out)["error"], "single_dispatch_unavailable")
            upstream.assert_not_called()
            self.assertEqual(mcp._list_gemini_app_job_records(self.b_root), [])

    def test_p01_explicit_upstream_autocontinue_override_records_policy_and_retry(self) -> None:
        with self._guard_cfg({"gemini_app": {"enabled": True, "single_dispatch_enabled": True}}), \
                mock.patch.object(mcp, "GEMINI_APP_SINGLE_DISPATCH_RUNNER", None), \
                mock.patch.object(gab, "run_gemini_app_task", return_value={
                    "ok": True, "status": "ok", "conv_id": "c-up",
                    "continue_count": 1, "redispatch_count": 0, "quality_followups": 0,
                }) as upstream:
            out, is_err = self._run({"prompt": "explicit upstream", "mode": "gemini-app", "allow_upstream_autocontinue": True})
            self.assertFalse(is_err, out)
            res = json.loads(out)
            self.assertEqual(res["state"], "SUCCEEDED")
            self.assertEqual(res["upstream_retry_policy"], "upstream_auto_continue")
            self.assertIs(res["auto_retried"], True)
            self.assertEqual(upstream.call_count, 1)
            self.assertIs(upstream.call_args.kwargs["require_single_dispatch"], False)
            disk = json.loads(mcp._gemini_app_job_path(self.b_root, res["job_id"]).read_text(encoding="utf-8"))
            self.assertEqual(disk["upstream_retry_policy"], "upstream_auto_continue")
            self.assertIs(disk["auto_retried"], True)

        out2, err2 = self._run({"prompt": "blocked default", "mode": "gemini-app"}, ctx=self.ctx_a)
        self.assertTrue(err2)
        self.assertEqual(json.loads(out2)["code"], "single_dispatch_unavailable")
        self.assertEqual(upstream.call_count, 1)

    def test_p01_injected_single_dispatch_runner_and_none_runner_fail_closed(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-sd"})
        out, is_err = self._run({"prompt": "sd", "mode": "gemini-app"}, ctx={"gemini_app_dispatcher": runner, **self.ctx_a})
        self.assertFalse(is_err, out)
        self.assertEqual(json.loads(out)["upstream_retry_policy"], "single_dispatch")
        self.assertEqual(runner.call_count, 1)

        self._write_prepared("ga-none-runner")
        final = mcp._execute_gemini_app_job(self.b_root, "ga-none-runner", {"prompt": "x"}, runner=None)
        self.assertEqual(final["state"], "FAILED")
        self.assertEqual(final["error"], "single_dispatch_unavailable")
        self.assertNotIn("SENT", final["state_history"])

    def test_p02_strict_terminal_classification_and_auto_retried_receipt(self) -> None:
        cases = [
            ("run1", {"ok": True, "status": "running"}, "RUNNING", None),
            ("run2", {"ok": True, "status": "queued"}, "RUNNING", None),
            ("run3", {"ok": True, "status": "in_progress"}, "RUNNING", None),
            ("ok1", {"ok": True, "status": "ok"}, "SUCCEEDED", None),
            ("ok2", {"ok": True, "status": "succeeded", "continue_count": 0, "redispatch_count": 0, "quality_followups": 0}, "SUCCEEDED", False),
            ("ok3", {"ok": True, "status": "complete", "continue_count": 2, "redispatch_count": 0, "quality_followups": 0}, "SUCCEEDED", True),
            ("ok4", {"ok": True, "status": "done"}, "SUCCEEDED", None),
            ("fail1", {"ok": False, "status": "failed", "error": "clean failure"}, "FAILED", None),
            ("canc1", {"ok": False, "status": "cancelled", "cancelled": True}, "CANCELLED", None),
            ("ms1", {"ok": False, "status": "maybe_sent", "code": "maybe_sent"}, "MAYBE_SENT", None),
            ("ambig", {"foo": "bar"}, "MAYBE_SENT", None),
        ]
        for idx, (label, payload, expected_state, expected_retry) in enumerate(cases):
            jid = f"ga-cls-{idx}"
            self._write_prepared(jid)
            runner = mock.Mock(return_value=dict(payload))
            fin = mcp._execute_gemini_app_job(self.b_root, jid, {"prompt": "x"}, runner=runner)
            with self.subTest(label=label):
                self.assertEqual(fin["state"], expected_state)
                self.assertIs(fin.get("auto_retried"), expected_retry)
                self.assertEqual(runner.call_count, 1)
                disk = json.loads(mcp._gemini_app_job_path(self.b_root, jid).read_text(encoding="utf-8"))
                self.assertEqual(disk["state"], expected_state)
                if expected_state == "RUNNING":
                    self.assertEqual(disk["state_history"], ["PREPARED", "SENT", "RUNNING"])
                    reconciled = mcp._reconcile_gemini_app_job(mcp._gemini_app_job_path(self.b_root, jid))
                    self.assertEqual(reconciled["state"], "RUNNING")
                else:
                    again = mcp._execute_gemini_app_job(self.b_root, jid, {"prompt": "x"}, runner=runner)
                    self.assertEqual(again["state"], expected_state)
                    self.assertEqual(runner.call_count, 1)
                if expected_retry is None and expected_state != "SUCCEEDED":
                    self.assertEqual(fin.get("retry_status"), "UNKNOWN")

        for exc in (RuntimeError("post-send crash"), TimeoutError("post-send timeout")):
            jid = f"ga-exc-{type(exc).__name__}"
            self._write_prepared(jid)
            runner = mock.Mock(side_effect=exc)
            fin = mcp._execute_gemini_app_job(self.b_root, jid, {"prompt": "x"}, runner=runner)
            self.assertEqual(fin["state"], "MAYBE_SENT")
            self.assertEqual(fin["state_history"], ["PREPARED", "SENT", "RUNNING", "MAYBE_SENT"])
            self.assertIsNone(fin["auto_retried"])
            self.assertEqual(runner.call_count, 1)
            mcp._recover_gemini_app_jobs(self.b_root)
            again = mcp._execute_gemini_app_job(self.b_root, jid, {"prompt": "x"}, runner=runner)
            self.assertEqual(again["state"], "MAYBE_SENT")
            self.assertEqual(runner.call_count, 1)

    def test_lifecycle_cancellation_pre_and_post_submit(self) -> None:
        self._write_prepared("ga-cancel-pre")
        ev = mock.Mock()
        ev.is_set.return_value = True
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        fin = mcp._execute_gemini_app_job(self.b_root, "ga-cancel-pre", {"prompt": "x"}, runner=runner, cancel_event=ev)
        self.assertEqual(fin["state"], "CANCELLED")
        self.assertEqual(fin["state_history"], ["PREPARED", "CANCELLED"])
        runner.assert_not_called()

        runner_post = mock.Mock(return_value={"ok": False, "status": "cancelled", "cancelled": True})
        self._write_prepared("ga-cancel-post")
        fin2 = mcp._execute_gemini_app_job(self.b_root, "ga-cancel-post", {"prompt": "x"}, runner=runner_post)
        self.assertEqual(fin2["state"], "CANCELLED")
        self.assertEqual(fin2["state_history"], ["PREPARED", "SENT", "RUNNING", "CANCELLED"])
        self.assertEqual(runner_post.call_count, 1)


class TestFollowupBindingAndJobsAuthorization(PR3BaseTest):
    def test_p03_caller_forged_identity_root_args_rejected(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        for key, val in (("owner", "evil"), ("session_id", "evil"), ("bridge_root", str(self.tmp / "other")), ("platform_name", "darwin")):
            with self.subTest(key=key):
                out, is_err = self._run({"prompt": "x", "mode": "gemini-app", key: val}, ctx=ctx)
                self.assertTrue(is_err)
                self.assertEqual(json.loads(out)["code"], f"{key}_argument_forbidden")
        for key in ("bridge_root", "owner"):
            out, is_err = self._jobs({"action": "list", key: "forged"})
            self.assertTrue(is_err)
            self.assertEqual(json.loads(out)["code"], f"{key}_argument_forbidden")
        runner.assert_not_called()

    def test_p03_followup_binding_and_explicit_job_id_lookup(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "conv-1", "task_id": "task-1", "result": "done"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        out1, err1 = self._run({"prompt": "first", "mode": "gemini-app", "gemini_app_mode": "readonly"}, ctx=ctx)
        self.assertFalse(err1, out1)
        res1 = json.loads(out1)
        self.assertEqual(res1["state"], "SUCCEEDED")
        self.assertEqual(res1["conv_id"], "conv-1")
        self.assertEqual(res1["task_id"], "task-1")

        disk = json.loads(mcp._gemini_app_job_path(self.b_root, res1["job_id"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["owner"], "owner-A")
        self.assertTrue(disk["session_hash"])
        self.assertEqual(stat.S_IMODE(mcp._gemini_app_job_path(self.b_root, res1["job_id"]).stat().st_mode), 0o600)

        out_missing, err_missing = self._run({"prompt": "f", "mode": "gemini-app", "conv_id": "conv-missing"}, ctx=ctx)
        self.assertTrue(err_missing)
        self.assertIn("followup_missing_prior_record", out_missing)
        out_jmiss, err_jmiss = self._run({"prompt": "f", "mode": "gemini-app", "job_id": "ga-missing-job"}, ctx=ctx)
        self.assertTrue(err_jmiss)
        self.assertIn("followup_missing_prior_record", out_jmiss)

        cross_sess_ctx = {"gemini_app_dispatcher": runner, "owner": "owner-A", "session_id": "sess-B", "env": {}}
        out_s, err_s = self._run({"prompt": "f", "mode": "gemini-app", "conv_id": "conv-1"}, ctx=cross_sess_ctx)
        self.assertTrue(err_s)
        self.assertIn("followup_binding_mismatch:session_hash", out_s)

        out_o, err_o = self._run({"prompt": "f", "mode": "gemini-app", "conv_id": "conv-1"}, ctx={"gemini_app_dispatcher": runner, **self.ctx_b, "session_id": "sess-A"})
        self.assertTrue(err_o)
        self.assertIn("followup_binding_mismatch:owner", out_o)

        out_e, err_e = self._run({"prompt": "f", "mode": "gemini-app", "conv_id": "conv-1", "gemini_app_mode": "edit"}, ctx=ctx)
        self.assertTrue(err_e)
        self.assertIn("escalation", out_e)

        out_t, err_t = self._run({"prompt": "f", "mode": "gemini-app", "conv_id": "conv-1", "task_id": "task-other"}, ctx=ctx)
        self.assertTrue(err_t)
        self.assertIn("followup_binding_mismatch:task_id", out_t)

        out_c, err_c = self._run({"prompt": "f", "mode": "gemini-app", "job_id": res1["job_id"], "conv_id": "conv-other"}, ctx=ctx)
        self.assertTrue(err_c)
        self.assertIn("followup_binding_mismatch:conv_id", out_c)
        self.assertEqual(runner.call_count, 1)

        out_ok, err_ok = self._run({"prompt": "follow by job_id", "mode": "gemini-app", "job_id": res1["job_id"]}, ctx=ctx)
        self.assertFalse(err_ok, out_ok)
        self.assertEqual(runner.call_count, 2)
        req2 = runner.call_args_list[1][0][0]
        self.assertEqual(req2["conv_id"], "conv-1")
        self.assertEqual(req2["task_id"], "task-1")

    def test_p03_inflight_duplicate_followup_and_concurrent_lock_serialization(self) -> None:
        seed_runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "conv-race"})
        _r, seed = self._seed_completed_run(runner=seed_runner)
        self.assertEqual(seed["conv_id"], "conv-race")

        entered = threading.Event()
        release = threading.Event()

        def _blocking_runner(_req):
            entered.set()
            release.wait(timeout=10.0)
            return {"ok": True, "status": "ok", "conv_id": "conv-race", "result": "winner"}

        blocking = mock.Mock(side_effect=_blocking_runner)
        race_ctx = {"gemini_app_dispatcher": blocking, **self.ctx_a}
        n = 6
        barrier = threading.Barrier(n)
        results = [None] * n
        cond = threading.Condition()

        def _worker(i):
            barrier.wait(timeout=5.0)
            res = self._run({"prompt": "follow", "mode": "gemini-app", "conv_id": "conv-race", "wait_seconds": 5.0}, ctx=race_ctx)
            with cond:
                results[i] = res
                cond.notify_all()

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        self.assertTrue(entered.wait(timeout=5.0))
        with cond:
            self.assertTrue(cond.wait_for(lambda: sum(1 for r in results if r is not None) >= n - 1, timeout=5.0))
        done = [r for r in results if r is not None]
        self.assertEqual(len(done), n - 1)
        self.assertTrue(all(r[1] for r in done))
        self.assertTrue(all("followup_in_flight" in r[0] for r in done))
        self.assertEqual(blocking.call_count, 1)

        out_dup, err_dup = self._run({"prompt": "dup", "mode": "gemini-app", "conv_id": "conv-race"}, ctx=race_ctx)
        self.assertTrue(err_dup)
        self.assertIn("followup_in_flight", out_dup)
        release.set()
        for t in threads:
            t.join(timeout=10.0)
        final_results = [r for r in results if r is not None]
        ok_results = [r for r in final_results if not r[1]]
        self.assertEqual(len(ok_results), 1)
        self.assertEqual(json.loads(ok_results[0][0])["state"], "SUCCEEDED")
        self.assertEqual(blocking.call_count, 1)

    def test_p04_jobs_authz_trusted_root_list_filter_and_allowlist(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "conv-own", "result": "secret-free answer"})
        out, is_err = self._run({"prompt": "mine", "mode": "gemini-app"}, ctx={"gemini_app_dispatcher": runner, **self.ctx_a})
        self.assertFalse(is_err, out)
        jid = json.loads(out)["job_id"]
        jpath = mcp._gemini_app_job_path(self.b_root, jid)
        rec = json.loads(jpath.read_text(encoding="utf-8"))
        rec["runner_result"] = {"raw_token": "TOPSECRET_TOKEN"}
        rec["internal_state_dir"] = "/private/internal/path"
        mcp._write_json_0600(jpath, rec)

        st_out, st_err = self._jobs({"action": "status", "job_id": jid}, ctx=self.ctx_a)
        self.assertFalse(st_err, st_out)
        self.assertNotIn("TOPSECRET_TOKEN", st_out)
        self.assertNotIn("internal_state_dir", st_out)
        st_payload = json.loads(st_out)
        for k in ("job_id", "state", "status", "channel"):
            self.assertIn(k, st_payload["job"])
        for k in ("runner_result", "session_hash", "owner", "worker_pid"):
            self.assertNotIn(k, st_payload["job"])

        for act in ("status", "wait", "cancel"):
            out_x, err_x = self._jobs({"action": act, "job_id": jid, "wait_seconds": 0.05}, ctx=self.ctx_b)
            self.assertTrue(err_x, out_x)
            self.assertEqual(json.loads(out_x)["code"], "job_forbidden")

        list_a, err_la = self._jobs({"action": "list"}, ctx=self.ctx_a)
        self.assertFalse(err_la)
        self.assertIn(jid, [j["job_id"] for j in json.loads(list_a)["jobs"]])
        list_b, err_lb = self._jobs({"action": "list"}, ctx=self.ctx_b)
        self.assertFalse(err_lb)
        self.assertNotIn(jid, [j["job_id"] for j in json.loads(list_b)["jobs"]])
        self.assertNotIn("TOPSECRET_TOKEN", list_a)

        other_root = self.tmp / "victim_bridge"
        out_br, err_br = self._jobs({"action": "status", "job_id": jid, "bridge_root": str(other_root)})
        self.assertTrue(err_br)
        self.assertEqual(json.loads(out_br)["code"], "bridge_root_argument_forbidden")


class TestPolicyPersistenceAndCrossProcess(PR3BaseTest):
    def test_p05_fail_closed_guard_and_project_policies_and_predispatch_recheck(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        self.guard_path.write_text("{not valid json", encoding="utf-8")
        out, is_err = self._run({"prompt": "x", "mode": "gemini-app"}, ctx=ctx)
        self.assertTrue(is_err)
        self.assertEqual(json.loads(out)["code"], "policy_unreadable")
        self.guard_path.write_text("[]", encoding="utf-8")
        out2, err2 = self._run({"prompt": "x", "mode": "gemini-app"}, ctx=ctx)
        self.assertTrue(err2)
        self.assertEqual(json.loads(out2)["code"], "policy_unreadable")
        self.guard_path.unlink()

        pdir = self.tmp / "proj"
        pdir.mkdir()
        pol = pdir / ".agy-bridge-policy.toml"
        pol.write_text('tier = "airgap\nbroken = [', encoding="utf-8")
        out_t, err_t = self._run({"prompt": "x", "mode": "gemini-app", "project": str(pdir)}, ctx=ctx)
        self.assertTrue(err_t)
        self.assertEqual(json.loads(out_t)["code"], "policy_unreadable")

        pol.unlink()
        pol.symlink_to(self.tmp / "nonexistent-target.toml")
        out_sym, err_sym = self._run({"prompt": "x", "mode": "gemini-app", "project": str(pdir)}, ctx=ctx)
        self.assertTrue(err_sym)
        self.assertEqual(json.loads(out_sym)["code"], "policy_unreadable")
        pol.unlink()
        pol.write_text('tier = "airgap"\n', encoding="utf-8")
        out_a, err_a = self._run({"prompt": "x", "mode": "gemini-app", "project": str(pdir)}, ctx=ctx)
        self.assertTrue(err_a)
        self.assertEqual(json.loads(out_a)["code"], "gemini_app_airgap_blocked")

        with self._guard_cfg({"gemini_app": {"enabled": True}, "airgap": True}):
            out_g, err_g = self._run({"prompt": "x", "mode": "gemini-app"}, ctx=ctx)
            self.assertTrue(err_g)
            self.assertEqual(json.loads(out_g)["code"], "gemini_app_airgap_blocked")
        runner.assert_not_called()

        self._write_prepared("ga-recheck-pre")
        fin_r = mcp._execute_gemini_app_job(
            self.b_root,
            "ga-recheck-pre",
            {"prompt": "pre-dispatch recheck"},
            runner=runner,
            pre_dispatch_fn=lambda: {"ok": False, "code": "gemini_app_airgap_blocked", "error": "gemini_app_airgap_blocked"},
        )
        self.assertEqual(fin_r["state"], "FAILED")
        self.assertEqual(fin_r["code"], "gemini_app_airgap_blocked")
        runner.assert_not_called()
        disk_r = json.loads(mcp._gemini_app_job_path(self.b_root, "ga-recheck-pre").read_text(encoding="utf-8"))
        self.assertEqual(disk_r["state_history"], ["PREPARED", "FAILED"])
        self.assertIs(disk_r["auto_retried"], False)

    def test_p06_hardened_persistence_modes_dir_permissions_and_fail_closed_write(self) -> None:
        os.chmod(self.b_root, 0o755)
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-perm"})
        out, is_err = self._run({"prompt": "perm", "mode": "gemini-app"}, ctx={"gemini_app_dispatcher": runner, **self.ctx_a})
        self.assertFalse(is_err, out)
        jid = json.loads(out)["job_id"]
        jpath = mcp._gemini_app_job_path(self.b_root, jid)
        self.assertEqual(stat.S_IMODE(jpath.stat().st_mode), 0o600)
        jdir = jpath.parent
        self.assertEqual(stat.S_IMODE(jdir.stat().st_mode), 0o700)
        if hasattr(os, "geteuid"):
            self.assertEqual(jdir.stat().st_uid, os.geteuid())
        self.assertEqual([p for p in jdir.iterdir() if p.name.endswith(".tmp")], [])

        jdir.mkdir(parents=True, exist_ok=True)
        with mcp._ga_jobs_flock(jdir):
            pass
        os.chmod(jdir, 0o500)
        try:
            out_w, err_w = self._run({"prompt": "fail write", "mode": "gemini-app"}, ctx={"gemini_app_dispatcher": runner, **self.ctx_a})
        finally:
            os.chmod(jdir, 0o700)
        self.assertTrue(err_w)
        self.assertEqual(json.loads(out_w)["code"], "persistence_failed")
        self.assertEqual(runner.call_count, 1)

    def test_p06_cross_process_live_worker_lease_not_flipped_and_stale_prepared_aborted(self) -> None:
        jid = "ga-xproc-live"
        self._write_prepared(jid)
        child_code = (
            "import sys\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import mcp_server as m\n"
            "from pathlib import Path\n"
            "b_root = Path(sys.argv[1])\n"
            "jid = sys.argv[2]\n"
            "def runner(req):\n"
            "    sys.stdout.write('READY\\n')\n"
            "    sys.stdout.flush()\n"
            "    sys.stdin.readline()\n"
            "    return {'ok': True, 'status': 'ok', 'conv_id': 'c-xproc'}\n"
            "fin = m._execute_gemini_app_job(b_root, jid, {'job_id': jid, 'prompt': 'child'}, runner=runner, total_timeout_s=30.0)\n"
            "assert fin['state'] == 'SUCCEEDED', fin\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", child_code, str(self.b_root), jid],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready, _, _ = select.select([proc.stdout], [], [], 10.0)
            self.assertTrue(ready, "child worker never reached RUNNING")
            line = proc.stdout.readline().strip()
            self.assertEqual(line, "READY")
            jpath = mcp._gemini_app_job_path(self.b_root, jid)
            self.assertEqual(json.loads(jpath.read_text(encoding="utf-8"))["state"], "RUNNING")

            recovered = mcp._recover_gemini_app_jobs(self.b_root)
            live_rec = next(r for r in recovered if r.get("job_id") == jid)
            self.assertEqual(live_rec["state"], "RUNNING")
            self.assertEqual(json.loads(jpath.read_text(encoding="utf-8"))["state"], "RUNNING")
            self.assertNotEqual(live_rec.get("code"), "pre_submit_aborted")

            proc.stdin.write("\n")
            proc.stdin.flush()
            proc.wait(timeout=10.0)
            stderr = proc.stderr.read()
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(json.loads(jpath.read_text(encoding="utf-8"))["state"], "SUCCEEDED")
        finally:
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s and not s.closed:
                    s.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)

        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = dead.pid
        dead.wait(timeout=5.0)
        p_stale, _ = self._write_prepared(
            "ga-stale-prepared",
            worker_pid=dead_pid,
            updated_ts=time.time() - 3600.0,
            created_ts=time.time() - 3600.0,
        )
        rec_stale = json.loads(p_stale.read_text(encoding="utf-8"))
        mcp._write_json_0600(p_stale, rec_stale)
        mcp._recover_gemini_app_jobs(self.b_root)
        after = json.loads(p_stale.read_text(encoding="utf-8"))
        self.assertEqual(after["state"], "FAILED")
        self.assertEqual(after["code"], "pre_submit_aborted")
        self.assertNotIn("SENT", after["state_history"])
        self.assertIs(after["auto_retried"], False)


class TestDeadlineLifecycleAndReliability(PR3BaseTest):
    def test_p08_final_monotonic_deadline_recheck_after_slow_pool_probe(self) -> None:
        clock = {"t": 100.0}
        self._write_prepared("ga-slow-probe-dl")

        def _slow_busy():
            clock["t"] = 106.0
            return False

        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        with mock.patch("time.monotonic", side_effect=lambda: clock["t"]):
            fin = mcp._execute_gemini_app_job(
                self.b_root, "ga-slow-probe-dl", {"prompt": "x"},
                runner=runner, pool_busy_fn=_slow_busy, sleep_fn=lambda _s: None, deadline=105.0,
            )
        self.assertEqual(fin["state"], "FAILED")
        self.assertEqual(fin["code"], "pre_submit_deadline_exceeded")
        self.assertEqual(fin["state_history"], ["PREPARED", "FAILED"])
        self.assertIs(fin["auto_retried"], False)
        runner.assert_not_called()

    def test_p08_pre_submit_backoff_3x10s_and_remaining_budget(self) -> None:
        p, _ = self._write_prepared("ga-bo-ok")
        sleeps = []
        states = []
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        probe = mock.Mock(side_effect=[True, True, True, False])
        def _sleep(s):
            sleeps.append(s)
            states.append(json.loads(p.read_text(encoding="utf-8"))["state"])
        fin = mcp._execute_gemini_app_job(self.b_root, "ga-bo-ok", {"prompt": "x"}, runner=runner, pool_busy_fn=probe, sleep_fn=_sleep, total_timeout_s=120.0)
        self.assertEqual(sleeps, [10.0, 10.0, 10.0])
        self.assertEqual(states, ["PREPARED", "PREPARED", "PREPARED"])
        self.assertEqual(fin["state"], "SUCCEEDED")
        self.assertEqual(fin["state_history"], ["PREPARED", "SENT", "RUNNING", "SUCCEEDED"])

        clock = {"t": 100.0}
        busy_calls = {"n": 0}
        def _busy_once():
            busy_calls["n"] += 1
            return busy_calls["n"] == 1
        def _fake_sleep(s):
            clock["t"] += s
        seen = {}
        def _budget_runner(req):
            seen.update(req)
            return {"ok": True, "status": "ok"}
        self._write_prepared("ga-rem-budget")
        with mock.patch("time.monotonic", side_effect=lambda: clock["t"]):
            fin_rem = mcp._execute_gemini_app_job(
                self.b_root, "ga-rem-budget", {"prompt": "x", "timeout_seconds": 60.0},
                runner=_budget_runner, pool_busy_fn=_busy_once, sleep_fn=_fake_sleep, total_timeout_s=60.0,
            )
        self.assertEqual(fin_rem["state"], "SUCCEEDED")
        self.assertAlmostEqual(clock["t"], 110.0)
        self.assertAlmostEqual(seen["timeout_seconds"], 50.0)
        self.assertLess(seen["timeout_seconds"], 60.0)
        self.assertAlmostEqual(seen["remaining_timeout_s"], seen["timeout_seconds"])
        self.assertAlmostEqual(seen["timeout_min"], seen["timeout_seconds"] / 60.0)

        clock2 = {"t": 500.0}
        sleeps_dl = []
        def _sleep_dl(s):
            sleeps_dl.append(s)
            clock2["t"] += s
        self._write_prepared("ga-bo-dl25")
        with mock.patch("time.monotonic", side_effect=lambda: clock2["t"]):
            fin_dl = mcp._execute_gemini_app_job(self.b_root, "ga-bo-dl25", {"prompt": "x"}, runner=runner, pool_busy_fn=lambda: True, sleep_fn=_sleep_dl, deadline=525.0)
        self.assertEqual(sleeps_dl, [10.0, 10.0, 5.0])
        self.assertEqual(fin_dl["state"], "FAILED")
        self.assertEqual(fin_dl["state_history"], ["PREPARED", "FAILED"])

        sleep_post = mock.Mock()
        post_runner = mock.Mock(side_effect=TimeoutError("upstream timeout post send"))
        self._write_prepared("ga-post-no-backoff")
        fin_post = mcp._execute_gemini_app_job(self.b_root, "ga-post-no-backoff", {"prompt": "x"}, runner=post_runner, pool_busy_fn=lambda: False, sleep_fn=sleep_post)
        self.assertEqual(fin_post["state"], "MAYBE_SENT")
        self.assertEqual(post_runner.call_count, 1)
        sleep_post.assert_not_called()

    def test_timeout_min_alias_bounds_conflict_and_remaining_budget(self) -> None:
        seen = []
        def _runner(req):
            seen.append(req)
            return {"ok": True, "status": "ok"}
        runner = mock.Mock(side_effect=_runner)
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        out, is_err = self._run({"prompt": "tmo", "mode": "gemini-app", "timeout_min": 2.5}, ctx=ctx)
        self.assertFalse(is_err, out)
        self.assertEqual(len(seen), 1)
        self.assertGreater(seen[0]["timeout_seconds"], 149.0)
        self.assertLessEqual(seen[0]["timeout_seconds"], 150.0)
        self.assertGreater(seen[0]["timeout_min"], 2.49)
        self.assertLessEqual(seen[0]["timeout_min"], 2.5)

        with mock.patch.object(gab, "run_gemini_app_task", return_value={"ok": True, "status": "ok"}) as up:
            out_up, err_up = self._run({"prompt": "up", "mode": "gemini-app", "timeout_min": 4, "allow_upstream_autocontinue": True})
            self.assertFalse(err_up, out_up)
            self.assertEqual(up.call_count, 1)
            tm = up.call_args.kwargs["timeout_min"]
            self.assertLessEqual(tm, 4.0)
            self.assertGreater(tm, 3.99)

        conf_out, conf_err = self._run({"prompt": "c", "mode": "gemini-app", "timeout_seconds": 60, "timeout_min": 2}, ctx=ctx)
        self.assertTrue(conf_err)
        self.assertIn("conflicting_timeout", conf_out)
        for bad in (0, -1, float("nan"), float("inf"), "abc", True, 121):
            with self.subTest(bad=bad):
                b_out, b_err = self._run({"prompt": "b", "mode": "gemini-app", "timeout_min": bad}, ctx=ctx)
                self.assertTrue(b_err)
                self.assertIn("invalid_timeout_min", b_out)
        self.assertEqual(runner.call_count, 1)

    def test_p09_managed_worker_threads_concurrency_bound_and_shutdown_hook(self) -> None:
        self.assertTrue(callable(mcp.shutdown_gemini_app_workers))
        started = threading.Event()
        release = threading.Event()
        def _slow_runner(_req):
            started.set()
            release.wait(timeout=5.0)
            return {"ok": True, "status": "ok", "conv_id": "c-shut"}
        runner = mock.Mock(side_effect=_slow_runner)
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        with self._guard_cfg({"gemini_app": {"enabled": True, "max_workers": 1}}):
            t0 = time.monotonic()
            out1, err1 = self._run({"prompt": "bg1", "mode": "gemini-app", "background": True}, ctx=ctx)
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertFalse(err1, out1)
            jid1 = json.loads(out1)["job_id"]
            self.assertTrue(started.wait(timeout=5.0))

            out2, err2 = self._run({"prompt": "bg2", "mode": "gemini-app", "background": True}, ctx=ctx)
            self.assertTrue(err2)
            self.assertIn("gemini_app_workers_busy", out2)

            mid = mcp.shutdown_gemini_app_workers(timeout_s=0.05)
            self.assertIn("active_workers", mid)
            release.set()
            w_out, w_err = self._jobs({"action": "wait", "job_id": jid1, "wait_seconds": 5.0}, ctx=self.ctx_a)
            self.assertFalse(w_err, w_out)
            self.assertEqual(json.loads(w_out)["state"], "SUCCEEDED")
        res = mcp.shutdown_gemini_app_workers(timeout_s=2.0)
        self.assertEqual(res, {"ok": True, "active_workers": 0})
        self.assertFalse([t for t in mcp._GA_THREADS.values() if t.is_alive()])

    def test_p09_handle_jsonrpc_does_not_spawn_untracked_health_writer_threads(self) -> None:
        before = set(mcp._HEALTH_PROBE_THREADS)
        for msg in (
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "bridge_run", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "run", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "jobs", "arguments": {"action": "status"}}},
        ):
            mcp.handle_jsonrpc_message(msg)
        self.assertEqual(set(mcp._HEALTH_PROBE_THREADS), before)
        self.assertFalse([t for t in threading.enumerate() if t.name == "agy-local-llm-health" and t.is_alive()])

    def test_p10_jobs_wait_is_error_consistent_with_sync_run(self) -> None:
        runner_f = mock.Mock(return_value={"ok": False, "status": "failed", "error": "definite failure"})
        out_f, err_f = self._run({"prompt": "f", "mode": "gemini-app"}, ctx={"gemini_app_dispatcher": runner_f, **self.ctx_a})
        self.assertTrue(err_f)
        self.assertEqual(json.loads(out_f)["state"], "FAILED")

        runner_ms = mock.Mock(side_effect=TimeoutError("upstream timeout"))
        out_ms, err_ms = self._run({"prompt": "ms", "mode": "gemini-app"}, ctx={"gemini_app_dispatcher": runner_ms, **self.ctx_a})
        self.assertTrue(err_ms)
        self.assertEqual(json.loads(out_ms)["state"], "MAYBE_SENT")

        for state in ("FAILED", "MAYBE_SENT", "CANCELLED"):
            p, _ = self._write_prepared(f"ga-wait-{state}")
            rec = json.loads(p.read_text(encoding="utf-8"))
            rec["state"] = state
            rec["status"] = mcp._gemini_app_public_status(state)
            rec["state_history"] = ["PREPARED", "CANCELLED"] if state == "CANCELLED" else ["PREPARED", "SENT", "RUNNING", state]
            mcp._write_json_0600(p, rec)
            w_out, w_err = self._jobs({"action": "wait", "job_id": f"ga-wait-{state}", "wait_seconds": 1.0})
            self.assertTrue(w_err, f"{state} wait must set is_error=True: {w_out}")
            self.assertFalse(json.loads(w_out)["ok"])
            self.assertEqual(json.loads(w_out)["state"], state)

        self._write_prepared("ga-wait-ok")
        rec_ok = json.loads(mcp._gemini_app_job_path(self.b_root, "ga-wait-ok").read_text(encoding="utf-8"))
        rec_ok.update({"state": "SUCCEEDED", "status": "done", "state_history": ["PREPARED", "SENT", "RUNNING", "SUCCEEDED"]})
        mcp._write_json_0600(mcp._gemini_app_job_path(self.b_root, "ga-wait-ok"), rec_ok)
        s_out, s_err = self._jobs({"action": "wait", "job_id": "ga-wait-ok", "wait_seconds": 1.0})
        self.assertFalse(s_err, s_out)
        self.assertTrue(json.loads(s_out)["ok"])

    def test_p11_wait_conflict_clamp_and_deterministic_status_filters(self) -> None:
        out_c, err_c = self._jobs({"action": "wait", "job_id": "any-job", "timeout_seconds": 5, "wait_seconds": 5})
        self.assertTrue(err_c)
        self.assertIn("conflicting_timeout", out_c)

        self.assertEqual(mcp._clamp_gemini_app_wait_seconds(999.0), 145.0)
        self.assertEqual(mcp._clamp_gemini_app_wait_seconds(float("inf")), 145.0)
        self.assertEqual(mcp._clamp_gemini_app_wait_seconds(-3.0), 0.0)
        self.assertEqual(mcp._clamp_gemini_app_wait_seconds(None), 145.0)

        now = time.time()
        p_run, _ = self._write_prepared("ga-list-running", state="RUNNING", status="running", upstream_running=True, state_history=["PREPARED", "SENT", "RUNNING"])
        del p_run
        p_ms, _ = self._write_prepared("ga-list-ms", state="MAYBE_SENT", status="maybe_sent", state_history=["PREPARED", "SENT", "RUNNING", "MAYBE_SENT"])
        del p_ms
        self._write_prepared("ga-list-prep")
        self._write_prepared("ga-list-succ", state="SUCCEEDED", status="done", state_history=["PREPARED", "SENT", "RUNNING", "SUCCEEDED"])
        self._write_prepared("ga-list-fail", state="FAILED", status="error", state_history=["PREPARED", "SENT", "RUNNING", "FAILED"])
        self._write_prepared("ga-list-canc", state="CANCELLED", status="cancelled", state_history=["PREPARED", "CANCELLED"])
        psent, _ = self._write_prepared("ga-list-sent", state="SENT", status="running", sent_ts=now, state_history=["PREPARED", "SENT"])

        with mcp._ga_worker_file_lock(psent) as acq:
            self.assertTrue(acq)
            expected_single = {
                "maybe_sent": ["ga-list-ms"],
                "prepared": ["ga-list-prep"],
                "sent": ["ga-list-sent"],
                "succeeded": ["ga-list-succ"],
                "failed": ["ga-list-fail"],
                "cancelled": ["ga-list-canc"],
            }
            for sf, expected in expected_single.items():
                with self.subTest(sf=sf):
                    l_out, l_err = self._jobs({"action": "list", "status_filter": sf}, ctx=self.ctx_a)
                    self.assertFalse(l_err, l_out)
                    rows = json.loads(l_out)["jobs"]
                    self.assertEqual([r["job_id"] for r in rows], expected)
                    l_out2, _ = self._jobs({"action": "list", "status_filter": sf}, ctx=self.ctx_a)
                    self.assertEqual(json.loads(l_out2)["jobs"], rows)
            run_out, _ = self._jobs({"action": "list", "status_filter": "running"}, ctx=self.ctx_a)
            run_ids = [r["job_id"] for r in json.loads(run_out)["jobs"]]
            self.assertIn("ga-list-running", run_ids)
            self.assertIn("ga-list-sent", run_ids)

        w_out, w_err = self._jobs({"action": "wait", "job_id": "ga-list-running", "wait_seconds": 0.03})
        self.assertFalse(w_err, w_out)
        self.assertTrue(json.loads(w_out)["timed_out"])
        w_out2, w_err2 = self._jobs({"action": "wait", "job_id": "ga-list-running", "timeout_seconds": 0.03})
        self.assertFalse(w_err2, w_out2)
        self.assertTrue(json.loads(w_out2)["timed_out"])

    def test_p12_backend_task_id_persisted_and_returned_conv_id_cross_checked(self) -> None:
        runner1 = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "conv-real", "task_id": "backend-task-99", "result": "ok"})
        out1, err1 = self._run({"prompt": "first", "mode": "gemini-app"}, ctx={"gemini_app_dispatcher": runner1, **self.ctx_a})
        self.assertFalse(err1, out1)
        res1 = json.loads(out1)
        self.assertEqual(res1["task_id"], "backend-task-99")
        self.assertEqual(res1["conv_id"], "conv-real")

        runner2 = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "conv-different", "result": "ok"})
        out2, err2 = self._run({"prompt": "follow", "mode": "gemini-app", "conv_id": "conv-real"}, ctx={"gemini_app_dispatcher": runner2, **self.ctx_a})
        self.assertTrue(err2)
        res2 = json.loads(out2)
        self.assertEqual(res2["state"], "FAILED")
        self.assertEqual(res2["code"], "conv_id_mismatch")
        self.assertIn("followup_conv_id_mismatch", res2["error"])
        self.assertEqual(runner2.call_args[0][0]["conv_id"], "conv-real")
        disk = json.loads(mcp._gemini_app_job_path(self.b_root, res2["job_id"]).read_text(encoding="utf-8"))
        self.assertEqual(disk["conv_id"], "conv-real")
        self.assertEqual(disk["state_history"], ["PREPARED", "SENT", "RUNNING", "FAILED"])

    def test_wait_seconds_graceful_running_background_and_jobs_wait_completion(self) -> None:
        release = threading.Event()
        def _slow_runner(_req):
            release.wait(timeout=5.0)
            return {"ok": True, "status": "ok", "conv_id": "conv-slow", "result": "slow done"}
        runner = mock.Mock(side_effect=_slow_runner)
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        t0 = time.monotonic()
        out, is_err = self._run({"prompt": "slow", "mode": "gemini-app", "wait_seconds": 0.08}, ctx=ctx)
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertFalse(is_err, out)
        res = json.loads(out)
        self.assertEqual(res["status"], "running")
        self.assertTrue(res["timed_out"])
        self.assertEqual(res["wait_seconds"], 0.08)
        self.assertEqual(runner.call_count, 1)
        release.set()
        w_out, w_err = self._jobs({"action": "wait", "job_id": res["job_id"], "wait_seconds": 5.0})
        self.assertFalse(w_err, w_out)
        self.assertEqual(json.loads(w_out)["state"], "SUCCEEDED")
        self.assertEqual(runner.call_count, 1)


class TestDotAstraFinalNineFixes(PR3BaseTest):
    def test_generic_runner_requires_trusted_marker_and_upstream_policy(self) -> None:
        generic = mock.Mock(return_value={"ok": True, "status": "ok"})
        for key in ("runner", "gemini_app_runner"):
            with self.subTest(key=key):
                out, is_err = self._run({"prompt": "generic", "mode": "gemini-app"}, ctx={key: generic, **self.ctx_a})
                self.assertTrue(is_err, out)
                self.assertEqual(json.loads(out)["code"], "single_dispatch_unavailable")
        generic.assert_not_called()
        self.assertEqual(mcp._list_gemini_app_job_records(self.b_root), [])

        marked = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-marked"})
        marked.is_single_dispatch = True
        out_m, err_m = self._run({"prompt": "marked", "mode": "gemini-app"}, ctx={"runner": marked, **self.ctx_a})
        self.assertFalse(err_m, out_m)
        self.assertEqual(json.loads(out_m)["upstream_retry_policy"], "single_dispatch")
        self.assertEqual(marked.call_count, 1)

        ctx_marked = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-ctxmark"})
        out_c, err_c = self._run({"prompt": "ctx mark", "mode": "gemini-app"}, ctx={"runner": ctx_marked, "_trusted_single_dispatch": True, **self.ctx_a})
        self.assertFalse(err_c, out_c)
        self.assertEqual(json.loads(out_c)["upstream_retry_policy"], "single_dispatch")

        out_u, err_u = self._run({"prompt": "upstream generic", "mode": "gemini-app", "allow_upstream_autocontinue": True}, ctx={"runner": generic, **self.ctx_a})
        self.assertFalse(err_u, out_u)
        self.assertEqual(json.loads(out_u)["upstream_retry_policy"], "upstream_auto_continue")
        self.assertEqual(generic.call_count, 1)

    def test_orphan_running_dead_worker_and_expired_lease_becomes_maybe_sent(self) -> None:
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_pid = dead.pid
        dead.wait(timeout=5.0)
        now = time.time()
        paths = []
        for idx, extra in enumerate(({"upstream_running": True}, {})):
            jid = f"ga-orphan-run-{idx}"
            p, _ = self._write_prepared(
                jid, state="RUNNING", status="running", worker_pid=dead_pid,
                heartbeat_ts=now - 120.0, updated_ts=now - 120.0, lease_ttl_s=1.0,
                state_history=["PREPARED", "SENT", "RUNNING"], **extra,
            )
            paths.append(p)
        recovered = {r["job_id"]: r for r in mcp._recover_gemini_app_jobs(self.b_root) if r.get("job_id", "").startswith("ga-orphan-run-")}
        self.assertEqual(len(recovered), 2)
        for p in paths:
            rec = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(rec["state"], "MAYBE_SENT")
            self.assertEqual(rec["code"], "orphan_running_worker_dead")
            self.assertEqual(rec["state_history"], ["PREPARED", "SENT", "RUNNING", "MAYBE_SENT"])

    def test_job_id_followup_rejects_maybe_sent_empty_conv_and_unknown_task(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        self._write_prepared("ga-ms-prior", state="MAYBE_SENT", status="maybe_sent", conv_id="conv-ms", state_history=["PREPARED", "SENT", "RUNNING", "MAYBE_SENT"])
        self._write_prepared("ga-empty-conv", state="SUCCEEDED", status="done", conv_id="", task_id="t-empty", state_history=["PREPARED", "SENT", "RUNNING", "SUCCEEDED"])
        for jid in ("ga-ms-prior", "ga-empty-conv", "ga-does-not-exist"):
            out, is_err = self._run({"prompt": "follow", "mode": "gemini-app", "job_id": jid}, ctx=ctx)
            self.assertTrue(is_err, out)
        out_t, err_t = self._run({"prompt": "follow", "mode": "gemini-app", "task_id": "task-only-unknown"}, ctx=ctx)
        self.assertTrue(err_t, out_t)
        self.assertEqual(json.loads(out_t)["code"], "followup_missing_prior_record")
        runner.assert_not_called()

    def test_uds_bridge_jobs_passes_ctx_for_dual_identity_isolation(self) -> None:
        self._write_prepared("ga-uds-own", conv_id="conv-uds")
        prev = getattr(mcp._DISPATCH_CTX, "current", None)
        mcp._DISPATCH_CTX.current = dict(self.ctx_a)
        try:
            res_b = mcp._handle_uds_op("bridge_jobs", {"action": "status", "job_id": "ga-uds-own"}, self.ctx_b)
            self.assertFalse(res_b["ok"])
            self.assertIn("job_forbidden", res_b["text"])
            res_a = mcp._handle_uds_op("bridge_jobs", {"action": "status", "job_id": "ga-uds-own"}, self.ctx_a)
            self.assertTrue(res_a["ok"], res_a)
        finally:
            mcp._DISPATCH_CTX.current = prev

    def test_hot_revocation_from_disk_and_effective_no_launch_block_dispatch(self) -> None:
        import bridge
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        for disk_cfg, expected_code in (
            ({"airgap": True}, "gemini_app_airgap_blocked"),
            ({"gemini_app": {"enabled": False}}, "gemini_app_disabled"),
        ):
            self.guard_path.unlink(missing_ok=True)
            args = {"prompt": "revoke me", "mode": "gemini-app"}
            p, perr = mcp._parse_run_args(args, bridge, autopilot, ctx=ctx, _platform_name="darwin")
            self.assertIsNone(perr, perr)
            self.guard_path.write_text(json.dumps(disk_cfg), encoding="utf-8")
            out, is_err = mcp._handle_gemini_app_run(p, args, ctx)
            self.assertTrue(is_err, out)
            self.assertEqual(json.loads(out)["code"], expected_code)
            self.guard_path.unlink(missing_ok=True)
        runner.assert_not_called()

        with mock.patch.object(autopilot, "effective_no_launch", return_value=True):
            out_nl, err_nl = self._run({"prompt": "nl", "mode": "gemini-app"}, ctx=ctx)
            self.assertTrue(err_nl, out_nl)
            self.assertEqual(json.loads(out_nl)["code"], "unsupported_no_launch")
        with mock.patch.object(autopilot, "effective_no_launch", side_effect=[False, True]):
            out_hnl, err_hnl = self._run({"prompt": "hot nl", "mode": "gemini-app"}, ctx=ctx)
            self.assertTrue(err_hnl, out_hnl)
            self.assertEqual(json.loads(out_hnl)["code"], "unsupported_no_launch")
        runner.assert_not_called()

    def test_symlink_fifo_hardlink_oversize_job_json_rejected_and_no_fd_leak(self) -> None:
        real_p, _ = self._write_prepared("ga-real-read")
        self.assertEqual(mcp._read_json_file(real_p)["job_id"], "ga-real-read")
        jdir = real_p.parent
        sym_p = jdir / "ga-sym-read.json"
        sym_p.symlink_to(real_p)
        fifo_p = jdir / "ga-fifo-read.json"
        os.mkfifo(fifo_p)
        hard_p = jdir / "ga-hard-read.json"
        os.link(real_p, hard_p)
        big_p = mcp._gemini_app_job_path(self.b_root, "ga-big-read")
        with self.assertRaises(ValueError):
            mcp._write_json_0600(big_p, {"job_id": "ga-big-read", "pad": "x" * (300 * 1024)})
        big_p.write_bytes(json.dumps({"job_id": "ga-big-read", "pad": "x" * (300 * 1024)}).encode("utf-8"))

        for bad in (sym_p, fifo_p, hard_p, big_p):
            self.assertIsNone(mcp._read_json_file(bad), bad.name)

        fd_dir = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
        mcp._read_json_file(sym_p)
        mcp._ga_worker_lock_held(real_p)
        before = len(os.listdir(fd_dir))
        for _ in range(50):
            self.assertIsNone(mcp._read_json_file(sym_p))
            self.assertIsNone(mcp._read_json_file(fifo_p))
            self.assertFalse(mcp._ga_worker_lock_held(real_p))
        after = len(os.listdir(fd_dir))
        self.assertLessEqual(after, before, f"fd count grew from {before} to {after}")
        fifo_p.unlink()
        sym_p.unlink()
        hard_p.unlink()

    def test_expired_remaining_budget_and_missing_conv_pool_fail_before_runner(self) -> None:
        clock = {"t": 100.0}
        self._write_prepared("ga-rem-expire")
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})

        def _expire_gate():
            clock["t"] = 105.0
            return None

        with mock.patch("time.monotonic", side_effect=lambda: clock["t"]):
            fin = mcp._execute_gemini_app_job(
                self.b_root, "ga-rem-expire", {"prompt": "x"},
                runner=runner, pool_busy_fn=lambda: False, sleep_fn=lambda _s: None,
                deadline=105.0, pre_dispatch_fn=_expire_gate,
            )
        self.assertEqual(fin["state"], "FAILED")
        self.assertEqual(fin["code"], "pre_submit_deadline_exceeded")
        self.assertEqual(fin["state_history"], ["PREPARED", "FAILED"])
        runner.assert_not_called()

        sd = self.tmp / "empty_pool_state"
        sd.mkdir()
        busy_fn = mcp._resolve_ga_pool_busy_fn({"gemini_app_state_dir": str(sd)}, {"gemini_app": {"enabled": True}})
        self.assertIsNotNone(busy_fn)
        self.assertIs(busy_fn(), True)
        self._write_prepared("ga-missing-pool-file")
        fin_p = mcp._execute_gemini_app_job(
            self.b_root, "ga-missing-pool-file", {"prompt": "x"},
            runner=runner, pool_busy_fn=busy_fn, sleep_fn=lambda _s: None, total_timeout_s=60.0,
        )
        self.assertEqual(fin_p["state"], "FAILED")
        self.assertEqual(fin_p["code"], "pool_all_busy")
        runner.assert_not_called()

    def test_cancel_cas_refuses_submitted_and_cancels_prepared(self) -> None:
        for st in ("SENT", "RUNNING", "MAYBE_SENT"):
            jid = f"ga-cas-{st.lower()}"
            p, _ = self._write_prepared(jid, state=st, status=mcp._gemini_app_public_status(st))
            out, is_err = self._jobs({"action": "cancel", "job_id": jid})
            self.assertTrue(is_err, out)
            payload = json.loads(out)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "already_submitted_cannot_cancel")
            self.assertEqual(payload["state"], st)
            self.assertEqual(json.loads(p.read_text(encoding="utf-8"))["state"], st)

        self._write_prepared("ga-cas-prep")
        ok_out, ok_err = self._jobs({"action": "cancel", "job_id": "ga-cas-prep"})
        self.assertFalse(ok_err, ok_out)
        self.assertEqual(json.loads(ok_out)["state"], "CANCELLED")

    def test_thread_start_failure_updates_state_without_flock_deadlock(self) -> None:
        runner = mock.Mock(return_value={"ok": True, "status": "ok"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        proceed = threading.Event()
        done = threading.Event()
        box = []

        def _target():
            proceed.wait(timeout=5.0)
            try:
                box.append(self._run({"prompt": "x", "mode": "gemini-app"}, ctx=ctx))
            finally:
                done.set()

        outer = threading.Thread(target=_target, daemon=True)
        outer.start()
        try:
            with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("start boom")):
                proceed.set()
                finished = done.wait(timeout=5.0)
        finally:
            outer.join(timeout=5.0)
        self.assertTrue(finished, "thread.start failure handler deadlocked on jobs flock")
        self.assertEqual(len(box), 1)
        out, is_err = box[0]
        self.assertTrue(is_err, out)
        self.assertEqual(json.loads(out)["code"], "worker_start_failed")
        recs = mcp._list_gemini_app_job_records(self.b_root)
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["state"], "FAILED")
        self.assertEqual(rec["code"], "worker_start_failed")
        self.assertEqual(rec["state_history"], ["PREPARED", "FAILED"])
        self.assertNotIn(rec["job_id"], mcp._GA_THREADS)
        self.assertNotIn(rec["job_id"], mcp._GA_LIVE_JOBS)
        runner.assert_not_called()

    def test_returned_task_id_cross_checked_and_shutdown_tracks_health_threads(self) -> None:
        self._write_prepared("ga-task-bind", conv_id="c-bound", task_id="t-bound")
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-bound", "task_id": "t-other"})
        fin = mcp._execute_gemini_app_job(self.b_root, "ga-task-bind", {"prompt": "x", "conv_id": "c-bound", "task_id": "t-bound"}, runner=runner)
        self.assertEqual(fin["state"], "FAILED")
        self.assertEqual(fin["code"], "task_id_mismatch")
        self.assertEqual(fin["task_id"], "t-bound")

        stop_ev = threading.Event()
        t = threading.Thread(target=lambda: stop_ev.wait(timeout=10.0), daemon=True, name="test-health-probe")
        with mcp._LOCAL_HEALTH_LOCK:
            mcp._HEALTH_PROBE_THREADS.add(t)
        t.start()
        try:
            mid = mcp.shutdown_gemini_app_workers(timeout_s=0.05)
            self.assertFalse(mid["ok"], mid)
        finally:
            stop_ev.set()
            t.join(timeout=2.0)
            with mcp._LOCAL_HEALTH_LOCK:
                mcp._HEALTH_PROBE_THREADS.discard(t)
        self.assertEqual(mcp.shutdown_gemini_app_workers(timeout_s=1.0), {"ok": True, "active_workers": 0})


class TestDotAstraFinalFourEdgeCases(PR3BaseTest):
    def test_followup_latest_gen_blocks_older_job_and_all_entrypoints_reject(self) -> None:
        now = time.time()
        self._write_prepared(
            "ga-old-succ", state="SUCCEEDED", status="done", conv_id="conv-gen", task_id="task-gen",
            created_ts=now - 200.0, updated_ts=now - 100.0, state_history=["PREPARED", "SENT", "RUNNING", "SUCCEEDED"],
        )
        self._write_prepared(
            "ga-new-ms", state="MAYBE_SENT", status="maybe_sent", conv_id="conv-gen", task_id="task-gen",
            created_ts=now - 90.0, updated_ts=now - 50.0, state_history=["PREPARED", "SENT", "RUNNING", "MAYBE_SENT"],
        )
        self._write_prepared("ga-only-ms", state="MAYBE_SENT", status="maybe_sent", conv_id="conv-ms-only", task_id="t-ms-only")
        self._write_prepared("ga-succ-empty-conv", state="SUCCEEDED", status="done", conv_id="", task_id="t-empty-succ")
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "conv-gen"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        for key, val in (("job_id", "ga-old-succ"), ("conv_id", "conv-gen"), ("task_id", "task-gen")):
            with self.subTest(entry=key, target="latest-maybe-sent"):
                out, is_err = self._run({"prompt": "follow", "mode": "gemini-app", key: val}, ctx=ctx)
                self.assertTrue(is_err, out)
                self.assertIn("followup_binding_mismatch", out)
        for key, val in (("conv_id", "conv-ms-only"), ("task_id", "t-ms-only")):
            with self.subTest(entry=key, target="direct-maybe-sent"):
                out, is_err = self._run({"prompt": "follow", "mode": "gemini-app", key: val}, ctx=ctx)
                self.assertTrue(is_err, out)
                self.assertIn("followup_binding_mismatch", out)
        out_empty, err_empty = self._run({"prompt": "follow", "mode": "gemini-app", "task_id": "t-empty-succ"}, ctx=ctx)
        self.assertTrue(err_empty, out_empty)
        self.assertIn("followup_binding_mismatch:conv_id", out_empty)
        runner.assert_not_called()

    def test_write_cap_256kib_readable_truncated_and_mismatch_scrubs_result(self) -> None:
        big_p = mcp._gemini_app_job_path(self.b_root, "ga-big-result")
        orig_text = "é" * (300 * 1024)
        mcp._write_json_0600(big_p, {"job_id": "ga-big-result", "state": "SUCCEEDED", "result": orig_text})
        self.assertLessEqual(big_p.stat().st_size, 256 * 1024)
        read_back = mcp._read_json_file(big_p)
        self.assertIsNotNone(read_back)
        self.assertTrue(read_back["result_truncated"])
        self.assertEqual(read_back["result_orig_bytes"], len(orig_text.encode("utf-8")))
        self.assertTrue(read_back["result"])
        self.assertLessEqual(len(big_p.read_bytes()), 256 * 1024)

        with self.assertRaises(ValueError):
            mcp._write_json_0600(big_p, {"job_id": "ga-big-result", "result": "small", "pad": "x" * (300 * 1024)})
        self.assertTrue(mcp._read_json_file(big_p)["result_truncated"])

        for tag, reply, exp_code in (
            ("conv", {"ok": True, "status": "ok", "conv_id": "c-other", "task_id": "t-mm", "result": "SECRET CONV"}, "conv_id_mismatch"),
            ("task", {"ok": True, "status": "ok", "conv_id": "c-mm", "task_id": "t-other", "result": "SECRET TASK"}, "task_id_mismatch"),
        ):
            jid = f"ga-mm-scrub-{tag}"
            self._write_prepared(jid, conv_id="c-mm", task_id="t-mm")
            runner = mock.Mock(return_value=reply)
            fin = mcp._execute_gemini_app_job(self.b_root, jid, {"prompt": "x", "conv_id": "c-mm", "task_id": "t-mm"}, runner=runner)
            self.assertEqual(fin["state"], "FAILED")
            self.assertEqual(fin["code"], exp_code)
            self.assertNotIn("result", fin)
            disk = json.loads(mcp._gemini_app_job_path(self.b_root, jid).read_text(encoding="utf-8"))
            self.assertNotIn("result", disk)

    def test_non_dict_guard_config_fails_closed(self) -> None:
        for bad in ([], "bad", 42):
            with self.subTest(bad=bad):
                m_bad = mcp._merge_gemini_app_guard_cfg(bad, autopilot)
                self.assertTrue(m_bad["airgap"])
                self.assertTrue(m_bad["policy_unreadable"])
                self.assertEqual(m_bad["gemini_app"], {"enabled": False})

        for raw_text in ("[]", '"bad"'):
            self.guard_path.write_text(raw_text, encoding="utf-8")
            merged_disk = mcp._merge_gemini_app_guard_cfg({"gemini_app": {"enabled": True}}, autopilot)
            self.assertTrue(merged_disk["airgap"])
            self.assertTrue(merged_disk["policy_unreadable"])
            self.assertFalse(merged_disk["gemini_app"]["enabled"])
        self.guard_path.unlink(missing_ok=True)

        with mock.patch("_bridge_util.load_guard_config_file", return_value=[]):
            merged_lgcf = mcp._merge_gemini_app_guard_cfg({"gemini_app": {"enabled": True}}, autopilot)
            self.assertTrue(merged_lgcf["airgap"])
            self.assertTrue(merged_lgcf["policy_unreadable"])
            self.assertFalse(merged_lgcf["gemini_app"]["enabled"])

        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-x"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        self.guard_path.write_text("[]", encoding="utf-8")
        out_disk, err_disk = self._run({"prompt": "x", "mode": "gemini-app"}, ctx=ctx, platform_name="darwin")
        self.assertTrue(err_disk, out_disk)
        self.assertEqual(json.loads(out_disk)["code"], "policy_unreadable")
        self.guard_path.unlink(missing_ok=True)

        with mock.patch.object(autopilot, "load_autopilot_config", side_effect=[{"gemini_app": {"enabled": True}}, []]):
            out_hot, err_hot = self._run({"prompt": "hot", "mode": "gemini-app"}, ctx=ctx, platform_name="darwin")
        self.assertTrue(err_hot, out_hot)
        self.assertEqual(json.loads(out_hot)["code"], "policy_unreadable")
        runner.assert_not_called()

    def test_post_fsync_delay_deadline_aborts_and_missing_bound_id_maybe_sent(self) -> None:
        clock = {"t": 1000.0}
        orig_start = threading.Thread.start

        def _hb_start_then_cross_deadline(t):
            orig_start(t)
            if str(t.name).startswith("hb-"):
                clock["t"] = 1050.0

        self._write_prepared("ga-postfsync-dl")
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-x"})
        with mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch.object(threading.Thread, "start", _hb_start_then_cross_deadline):
            fin = mcp._execute_gemini_app_job(
                self.b_root, "ga-postfsync-dl", {"prompt": "x"},
                runner=runner, pool_busy_fn=lambda: False, sleep_fn=lambda _s: None, deadline=1050.0,
            )
        self.assertEqual(fin["state"], "FAILED")
        self.assertEqual(fin["code"], "pre_submit_deadline_exceeded")
        self.assertEqual(fin["state_history"], ["PREPARED", "SENT", "RUNNING", "FAILED"])
        runner.assert_not_called()

        self._write_prepared("ga-miss-conv", conv_id="c-bound-m", task_id=None)
        r_no_conv = mock.Mock(return_value={"ok": True, "status": "ok", "result": "reply without conv"})
        fin_c = mcp._execute_gemini_app_job(self.b_root, "ga-miss-conv", {"prompt": "x", "conv_id": "c-bound-m"}, runner=r_no_conv)
        self.assertEqual(fin_c["state"], "MAYBE_SENT")
        self.assertEqual(fin_c["code"], "missing_bound_id_in_reply")

        self._write_prepared("ga-miss-task", conv_id="c-bound-t", task_id="t-bound-m")
        r_no_task = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-bound-t", "result": "reply without task"})
        fin_t = mcp._execute_gemini_app_job(
            self.b_root, "ga-miss-task", {"prompt": "x", "conv_id": "c-bound-t", "task_id": "t-bound-m"}, runner=r_no_task
        )
        self.assertEqual(fin_t["state"], "MAYBE_SENT")
        self.assertEqual(fin_t["code"], "missing_bound_id_in_reply")

    def test_oversized_error_metadata_without_result_capped_or_rejected(self) -> None:
        err_p = mcp._gemini_app_job_path(self.b_root, "ga-big-error-only")
        mcp._write_json_0600(err_p, {"job_id": "ga-big-error-only", "state": "FAILED", "error": "é" * (300 * 1024), "message": "m" * (200 * 1024)})
        self.assertLessEqual(err_p.stat().st_size, 256 * 1024)
        loaded = mcp._read_json_file(err_p)
        self.assertIsNotNone(loaded)
        self.assertNotIn("result", loaded)
        self.assertLessEqual(len(loaded["error"]), 4096)
        self.assertLessEqual(len(loaded["message"]), 4096)
        with self.assertRaises(ValueError):
            mcp._write_json_0600(err_p, {"job_id": "ga-big-error-only", "meta": "x" * (300 * 1024)})

    def test_succeeded_then_maybe_sent_then_newer_failed_still_blocks(self) -> None:
        now = time.time()
        self._write_prepared("ga-chain-succ", state="SUCCEEDED", status="done", conv_id="conv-ms-chain", created_ts=now - 200, updated_ts=now - 200)
        self._write_prepared("ga-chain-ms", state="MAYBE_SENT", status="maybe_sent", conv_id="conv-ms-chain", created_ts=now - 100, updated_ts=now - 100)
        self._write_prepared("ga-chain-fail", state="FAILED", status="error", conv_id="conv-ms-chain", created_ts=now - 10, updated_ts=now - 10)
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "conv-ms-chain"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        for extra in ({"job_id": "ga-chain-succ"}, {"conv_id": "conv-ms-chain"}):
            out, is_err = self._run({"prompt": "follow", "mode": "gemini-app", **extra}, ctx=ctx)
            self.assertTrue(is_err, out)
            self.assertIn("followup_", out)
        runner.assert_not_called()

    def test_project_snapshot_strict_match_and_snapshot_persisted(self) -> None:
        proj = self.tmp / "proj-ps"
        proj.mkdir()
        snap_dir = str(self.tmp / "snap-ps")
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "conv-ps", "task_id": "t-ps", "snapshot_dir": snap_dir, "result": "ok"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        out, is_err = self._run({"prompt": "first", "mode": "gemini-app", "project": str(proj)}, ctx=ctx)
        self.assertFalse(is_err, out)
        jid = json.loads(out)["job_id"]
        disk = json.loads(mcp._gemini_app_job_path(self.b_root, jid).read_text(encoding="utf-8"))
        self.assertEqual(disk["snapshot"], snap_dir)
        self.assertEqual(disk["project"], str(proj))
        for extra, field in (
            ({"snapshot": snap_dir}, "project"),
            ({"project": str(self.tmp), "snapshot": snap_dir}, "project"),
            ({"project": str(proj), "snapshot": "other-snap"}, "snapshot"),
        ):
            with self.subTest(field=field, extra=extra):
                out_f, err_f = self._run({"prompt": "f", "mode": "gemini-app", "job_id": jid, **extra}, ctx=ctx)
                self.assertTrue(err_f, out_f)
                self.assertIn(f"followup_binding_mismatch:{field}", out_f)
        self.assertEqual(runner.call_count, 1)
        # Omitted snapshot defaults to the authorized prior job snapshot (PR #98 thread 0002).
        out_default, err_default = self._run({"prompt": "f", "mode": "gemini-app", "job_id": jid, "project": str(proj)}, ctx=ctx)
        self.assertFalse(err_default, out_default)
        self.assertEqual(runner.call_count, 2)
        out_ok, err_ok = self._run({"prompt": "f", "mode": "gemini-app", "job_id": jid, "project": str(proj), "snapshot": snap_dir}, ctx=ctx)
        self.assertFalse(err_ok, out_ok)
        self.assertEqual(runner.call_count, 3)

    def test_none_config_loader_return_fails_closed(self) -> None:
        merged = mcp._merge_gemini_app_guard_cfg(None, autopilot)
        self.assertTrue(merged["airgap"])
        self.assertTrue(merged["policy_unreadable"])
        self.assertEqual(merged["gemini_app"], {"enabled": False})
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-none"})
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        with mock.patch.object(autopilot, "load_autopilot_config", return_value=None):
            out, is_err = self._run({"prompt": "none cfg", "mode": "gemini-app"}, ctx=ctx, platform_name="darwin")
        self.assertTrue(is_err, out)
        self.assertIn(json.loads(out)["code"], ("policy_unreadable", "gemini_app_disabled"))
        with mock.patch.object(autopilot, "load_autopilot_config", side_effect=[{"gemini_app": {"enabled": True}}, None]):
            out_h, err_h = self._run({"prompt": "hot none cfg", "mode": "gemini-app"}, ctx=ctx, platform_name="darwin")
        self.assertTrue(err_h, out_h)
        self.assertIn(json.loads(out_h)["code"], ("policy_unreadable", "gemini_app_disabled"))
        runner.assert_not_called()

    def test_missing_bound_id_in_reply_scrubs_sensitive_result(self) -> None:
        self._write_prepared("ga-miss-scrub", conv_id="c-miss-s", task_id="t-miss-s")
        runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-miss-s", "result": "TOP SECRET MISSING TASK REPLY"})
        fin = mcp._execute_gemini_app_job(self.b_root, "ga-miss-scrub", {"prompt": "x", "conv_id": "c-miss-s", "task_id": "t-miss-s"}, runner=runner)
        self.assertEqual(fin["state"], "MAYBE_SENT")
        self.assertEqual(fin["code"], "missing_bound_id_in_reply")
        self.assertNotIn("result", fin)
        raw_disk = mcp._gemini_app_job_path(self.b_root, "ga-miss-scrub").read_text(encoding="utf-8")
        self.assertNotIn("TOP SECRET MISSING TASK REPLY", raw_disk)
        self.assertNotIn("result", json.loads(raw_disk))

    def test_bound_followup_snapshot_mismatch_scrubs_result_and_keeps_bound_snapshot(self) -> None:
        self._write_prepared("ga-snap-mm", snapshot="snap-A", conv_id="c-snap-mm", task_id="t-snap-mm")
        runner = mock.Mock(return_value={
            "ok": True, "status": "ok", "conv_id": "c-snap-mm", "task_id": "t-snap-mm",
            "snapshot": "snap-B", "result": "TOP SECRET SNAPSHOT B REPLY",
        })
        fin = mcp._execute_gemini_app_job(
            self.b_root, "ga-snap-mm",
            {"prompt": "x", "conv_id": "c-snap-mm", "task_id": "t-snap-mm", "snapshot": "snap-A"},
            runner=runner,
        )
        self.assertEqual(fin["state"], "MAYBE_SENT")
        self.assertEqual(fin["code"], "snapshot_binding_mismatch")
        self.assertNotIn("result", fin)
        self.assertEqual(fin.get("snapshot"), "snap-A")
        disk_path = mcp._gemini_app_job_path(self.b_root, "ga-snap-mm")
        disk = json.loads(disk_path.read_text(encoding="utf-8"))
        self.assertEqual(disk.get("snapshot"), "snap-A")
        self.assertNotIn("result", disk)
        self.assertNotIn("TOP SECRET SNAPSHOT B REPLY", disk_path.read_text(encoding="utf-8"))

    def test_bound_followup_missing_snapshot_reply_scrubs_result_and_initial_no_backfill(self) -> None:
        self._write_prepared("ga-snap-missing", snapshot="snap-A", conv_id="c-snap-miss", task_id="t-snap-miss")
        runner = mock.Mock(return_value={
            "ok": True, "status": "ok", "conv_id": "c-snap-miss", "task_id": "t-snap-miss",
            "result": "TOP SECRET MISSING SNAPSHOT REPLY",
        })
        fin = mcp._execute_gemini_app_job(
            self.b_root, "ga-snap-missing",
            {"prompt": "x", "conv_id": "c-snap-miss", "task_id": "t-snap-miss", "snapshot": "snap-A"},
            runner=runner,
        )
        self.assertEqual(fin["state"], "MAYBE_SENT")
        self.assertEqual(fin["code"], "missing_bound_snapshot_in_reply")
        self.assertNotIn("result", fin)
        self.assertEqual(fin.get("snapshot"), "snap-A")
        disk_path = mcp._gemini_app_job_path(self.b_root, "ga-snap-missing")
        disk = json.loads(disk_path.read_text(encoding="utf-8"))
        self.assertEqual(disk.get("snapshot"), "snap-A")
        self.assertNotIn("result", disk)
        self.assertNotIn("TOP SECRET MISSING SNAPSHOT REPLY", disk_path.read_text(encoding="utf-8"))

        self._write_prepared("ga-init-no-snap")
        init_runner = mock.Mock(return_value={"ok": True, "status": "ok", "conv_id": "c-init-ns", "result": "ok"})
        fin_init = mcp._execute_gemini_app_job(
            self.b_root, "ga-init-no-snap",
            {"prompt": "x", "snapshot": "caller-supplied-snap"},
            runner=init_runner,
        )
        self.assertEqual(fin_init["state"], "SUCCEEDED")
        self.assertIsNone(fin_init.get("snapshot"))
        self.assertNotIn("snapshot", fin_init)
        init_disk = json.loads(mcp._gemini_app_job_path(self.b_root, "ga-init-no-snap").read_text(encoding="utf-8"))
        self.assertIsNone(init_disk.get("snapshot"))
        self.assertNotIn("snapshot", init_disk)

    def test_initial_prepared_snapshot_ignores_caller_claimed_snapshot(self) -> None:
        release = threading.Event()
        entered = threading.Event()

        def _runner(req):
            entered.set()
            release.wait(timeout=5.0)
            return {"ok": True, "status": "ok", "conv_id": "conv-init-neg", "task_id": "t-init-neg", "result": "ok"}

        runner = mock.Mock(side_effect=_runner)
        ctx = {"gemini_app_dispatcher": runner, **self.ctx_a}
        try:
            out, is_err = self._run(
                {"prompt": "initial", "mode": "gemini-app", "snapshot": "/tmp/caller-claimed"},
                ctx=ctx,
            )
            self.assertFalse(is_err, out)
            jid = json.loads(out)["job_id"]
            jpath = mcp._gemini_app_job_path(self.b_root, jid)
            prep = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertIsNone(prep.get("snapshot"))
            self.assertTrue(entered.wait(timeout=5.0))
            inflight = json.loads(jpath.read_text(encoding="utf-8"))
            self.assertIsNone(inflight.get("snapshot"))
        finally:
            release.set()
        deadline = time.time() + 5.0
        disk = {}
        while time.time() < deadline:
            disk = json.loads(jpath.read_text(encoding="utf-8"))
            if disk.get("state") in ("SUCCEEDED", "FAILED", "MAYBE_SENT"):
                break
            time.sleep(0.05)
        self.assertEqual(disk.get("state"), "SUCCEEDED", disk)
        self.assertIsNone(disk.get("snapshot"))


class TestPR98Round2ReviewFixes(PR3BaseTest):
    def test_overlapping_upstream_deadlines_refcounted_patch_and_restore(self) -> None:
        fake_orig_calls = []

        def _fake_supervised(cmd, *, env, timeout_sec, is_running_fn, poll_sec=1.0):
            fake_orig_calls.append({"cmd": list(cmd), "timeout_sec": timeout_sec, "poll_sec": poll_sec})
            return (0, "ok", "", False)

        orig_supervised = getattr(gab, "_run_supervised_upstream", None)
        a_inside = threading.Event()
        b_inside = threading.Event()
        a_done = threading.Event()
        results = {}

        def _fake_run_task(proj, prompt, **kw):
            tag = kw.get("task_id")
            if tag == "job-A":
                a_inside.set()
                self.assertTrue(b_inside.wait(timeout=5.0))
                results["A"] = gab._run_supervised_upstream(["cmdA"], env={}, timeout_sec=999.0, is_running_fn=lambda: True)
                return {"ok": True, "status": "SUCCEEDED"}
            b_inside.set()
            self.assertTrue(a_done.wait(timeout=5.0))
            results["B"] = gab._run_supervised_upstream(["cmdB"], env={}, timeout_sec=999.0, is_running_fn=lambda: True)
            return {"ok": True, "status": "SUCCEEDED"}

        with mock.patch.object(mcp, "GEMINI_APP_SINGLE_DISPATCH_RUNNER", None), \
                mock.patch.object(gab, "_run_supervised_upstream", _fake_supervised, create=True), \
                mock.patch.object(gab, "run_gemini_app_task", side_effect=_fake_run_task):
            runner, _ = mcp._gemini_app_single_dispatch_runner({}, {})
            errors = []

            def _job_a():
                try:
                    runner({"task_id": "job-A", "prompt": "a", "remaining_timeout_s": 60.0})
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    a_done.set()

            def _job_b():
                try:
                    self.assertTrue(a_inside.wait(timeout=5.0))
                    runner({"task_id": "job-B", "prompt": "b", "remaining_timeout_s": 30.0})
                except BaseException as exc:
                    errors.append(exc)

            ta = threading.Thread(target=_job_a)
            tb = threading.Thread(target=_job_b)
            ta.start()
            tb.start()
            ta.join(timeout=10.0)
            tb.join(timeout=10.0)
            self.assertFalse(errors, errors)
            self.assertFalse(ta.is_alive() or tb.is_alive())
            self.assertIs(getattr(gab, "_run_supervised_upstream", None), _fake_supervised)
            self.assertEqual(mcp._GA_SUPERVISED_STATE["active"], 0)
            self.assertIsNone(mcp._GA_SUPERVISED_STATE["orig"])
            self.assertEqual(len(fake_orig_calls), 2)
            self.assertEqual(fake_orig_calls[0]["cmd"], ["cmdA"])
            self.assertEqual(fake_orig_calls[1]["cmd"], ["cmdB"])
            self.assertLessEqual(fake_orig_calls[0]["timeout_sec"], 60.0)
            self.assertGreater(fake_orig_calls[0]["timeout_sec"], 50.0)
            self.assertLessEqual(results["B"][0], 0)
            self.assertLessEqual(fake_orig_calls[1]["timeout_sec"], 30.0)
            self.assertGreater(fake_orig_calls[1]["timeout_sec"], 20.0)

    def test_mixed_batch_applies_bridge_wait_cap_with_pending_legacy(self) -> None:
        self._write_prepared("ga-mix-cap", state="SUCCEEDED")
        with mock.patch.object(autopilot, "get_job", return_value={"job_id": "legacy-pend", "status": "running"}), \
                mock.patch.dict(os.environ, {"AGY_BRIDGE_MAX_WAIT_S": "0.4"}, clear=False):
            os.environ.pop("AGY_BRIDGE_ALLOW_LONG_SYNC", None)
            t0 = time.monotonic()
            out, is_err = self._jobs({"action": "wait", "job_ids": ["ga-mix-cap", "legacy-pend"], "wait_mode": "all"})
            elapsed = time.monotonic() - t0
        self.assertFalse(is_err, out)
        res = json.loads(out)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("timed_out"), res)
        self.assertIn("ga-mix-cap", res.get("completed_ids") or [])
        self.assertIn("legacy-pend", res.get("pending_ids") or [])
        self.assertLess(elapsed, 5.0)
        self.assertGreaterEqual(elapsed, 0.3)

    def test_legacy_batch_poll_sleeps_outside_scoped_env_lock(self) -> None:
        custom_jobs = self.tmp / "caller_jobs"
        custom_jobs.mkdir(parents=True, exist_ok=True)
        ctx = {"owner": "owner-A", "session_id": "sess-A", "env": {"AGY_BRIDGE_JOBS_DIR": str(custom_jobs), "PR3_TEST_ENV_OVERRIDE": "yes"}}
        orig_env_val = os.environ.get("PR3_TEST_ENV_OVERRIDE")
        self.assertNotEqual(orig_env_val, "yes")
        lock_free_during_poll = threading.Event()
        stop_probe = threading.Event()

        def _probe_lock():
            time.sleep(0.08)
            acquired = mcp._ENV_MUTATE_LOCK.acquire(timeout=0.2)
            if acquired:
                lock_free_during_poll.set()
                mcp._ENV_MUTATE_LOCK.release()
            stop_probe.set()

        def _fake_get_job(jid, include_result=True):
            self.assertEqual(os.environ.get("PR3_TEST_ENV_OVERRIDE"), "yes")
            self.assertEqual(os.environ.get("AGY_BRIDGE_JOBS_DIR"), str(custom_jobs))
            return {"job_id": jid, "status": "running"}

        with mock.patch.object(autopilot, "get_job", side_effect=_fake_get_job):
            pt = threading.Thread(target=_probe_lock)
            pt.start()
            out, is_err = self._jobs({"action": "wait", "job_ids": ["leg-1", "leg-2"], "timeout_seconds": 0.6}, ctx=ctx)
            pt.join(timeout=3.0)
        self.assertFalse(is_err, out)
        self.assertTrue(lock_free_during_poll.is_set(), "batch poll slept while holding _ENV_MUTATE_LOCK")
        self.assertEqual(os.environ.get("PR3_TEST_ENV_OVERRIDE"), orig_env_val)

    def test_toml_fallback_datetime_space_and_nested_aot_parity(self) -> None:
        import tomllib
        good_cases = [
            'airgap = false\nlast_updated = 2026-12-31 12:00:00Z\n',
            'airgap = false\nlast_updated = 2026-12-31T12:00:00+00:00\n',
            'airgap = false\nlocal_dt = 2026-12-31 12:00:00.123\nlocal_d = 2026-12-31\nlocal_t = 12:00:00\n',
            (
                'airgap = false\n[[servers]]\nname = "one"\n[servers.tls]\nenabled = true\n[servers.tls.deep]\nport = 443\n'
                '[[servers]]\nname = "two"\n[servers.tls]\nenabled = false\n[[servers.endpoints]]\nurl = "https://example.test"\n'
            ),
        ]
        def _shape(v):
            if isinstance(v, dict):
                return {k: _shape(x) for k, x in v.items()}
            if isinstance(v, list):
                return [_shape(x) for x in v]
            return "scalar"

        for text in good_cases:
            with self.subTest(text=text):
                std = tomllib.loads(text)
                fb = mcp._PolicyTomlParser(text).parse()
                self.assertEqual(_shape(fb), _shape(std))
                self.assertEqual(fb.get("airgap"), std.get("airgap"))
        nested = mcp._PolicyTomlParser(good_cases[-1]).parse()
        self.assertIs(nested["servers"][0]["tls"]["enabled"], True)
        self.assertEqual(int(nested["servers"][0]["tls"]["deep"]["port"]), 443)
        self.assertIs(nested["servers"][1]["tls"]["enabled"], False)
        self.assertEqual(nested["servers"][1]["endpoints"][0]["url"], "https://example.test")

        pol_dir = self.tmp / "proj_toml"
        pol_dir.mkdir(parents=True, exist_ok=True)
        pol_file = pol_dir / ".agy-bridge-policy.toml"
        pol_file.write_text(good_cases[3], encoding="utf-8")
        std_pol = mcp._read_ga_project_policy(pol_dir)
        with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
            fb_pol = mcp._read_ga_project_policy(pol_dir)
        self.assertEqual(fb_pol, std_pol)
        self.assertFalse(fb_pol["policy_unreadable"])
        self.assertFalse(fb_pol["airgap"])

        for bad in (
            'airgap = false\nlast_updated = 2026-12-31 12:00:00Z trailing\n',
            'airgap = false\nlast_updated = 2026-12-31  12:00:00Z\n',
            'airgap = false\n[[servers]]\n[servers.missing_list]\nx = 1\n[broken\n',
        ):
            with self.subTest(bad=bad):
                pol_file.write_text(bad, encoding="utf-8")
                with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
                    bad_pol = mcp._read_ga_project_policy(pol_dir)
                self.assertTrue(bad_pol["policy_unreadable"])
                self.assertTrue(bad_pol["airgap"])

    def test_drain_lease_uses_only_explicit_or_registered_controller(self) -> None:
        class DrainController:
            def __init__(self):
                self.is_draining = False
                self.entered = 0

            def try_enter(self):
                if self.is_draining:
                    return False
                self.entered += 1
                return True

            def leave(self):
                self.entered -= 1

        stray = DrainController()
        self.assertIsNotNone(stray)
        lease, busy = mcp._acquire_ga_drain_lease({})
        self.assertIsNone(lease)
        self.assertFalse(busy)

        try:
            mcp.register_ga_drain_controller(stray)
            lease2, busy2 = mcp._acquire_ga_drain_lease({})
            self.assertIs(lease2, stray)
            self.assertFalse(busy2)
            stray.is_draining = True
            lease3, busy3 = mcp._acquire_ga_drain_lease({})
            self.assertIsNone(lease3)
            self.assertTrue(busy3)
        finally:
            mcp.register_ga_drain_controller(None)


class TestPR98Round3ReviewFixes(PR3BaseTest):
    def test_batch_wait_filters_blank_ids_with_env_overrides(self) -> None:
        seen_ids = []

        def _fake_get_job(jid, include_result=True):
            seen_ids.append(jid)
            return {"job_id": jid, "status": "done" if jid == "real-done" else "running"}

        ctx = {"owner": "owner-A", "session_id": "sess-A", "env": {"PR3_BLANK_TEST_ENV": "1"}}
        with mock.patch.object(autopilot, "get_job", side_effect=_fake_get_job):
            out, is_err = self._jobs(
                {"action": "wait", "job_ids": ["  ", "", " real-done ", "real-done", None, 7],
                 "wait_mode": "all", "timeout_seconds": 0.5},
                ctx=ctx,
            )
            self.assertFalse(is_err, out)
            res = json.loads(out)
            self.assertTrue(res.get("ok"), res)
            self.assertFalse(res.get("timed_out"), res)
            self.assertEqual(res.get("completed_ids"), ["real-done"])
            self.assertEqual(res.get("pending_ids"), [])
            self.assertEqual(list(res.get("jobs") or {}), ["real-done"])
            self.assertTrue(seen_ids)
            self.assertEqual(set(seen_ids), {"real-done"})

            seen_ids.clear()
            out2, is_err2 = self._jobs(
                {"action": "wait", "job_ids": ["", "  ", "real-running"],
                 "wait_mode": "any", "timeout_seconds": 0.3},
                ctx=ctx,
            )
            self.assertFalse(is_err2, out2)
            res2 = json.loads(out2)
            self.assertTrue(res2.get("timed_out"), res2)
            self.assertEqual(res2.get("completed_ids"), [])
            self.assertEqual(res2.get("pending_ids"), ["real-running"])
            self.assertEqual(set(seen_ids), {"real-running"})

        out3, is_err3 = self._jobs({"action": "wait", "job_ids": ["", "   "]}, ctx=ctx)
        self.assertTrue(is_err3, out3)
        self.assertEqual(json.loads(out3).get("code"), "invalid_job_ids")

    def test_toml_fallback_rejects_static_array_as_table_parent(self) -> None:
        import tomllib

        bad_texts = [
            'servers = [{name = "one"}]\n[servers.tls]\nenabled = true\n',
            'servers = [{name = "one"}]\n[servers.tls.deep]\nenabled = true\n',
            'arr = []\n[arr.sub]\nx = 1\n',
            'servers = [{name = "one"}]\n[[servers]]\nname = "two"\n',
        ]
        pol_dir = self.tmp / "proj_static_aot"
        pol_dir.mkdir(parents=True, exist_ok=True)
        pol_file = pol_dir / ".agy-bridge-policy.toml"
        for text in bad_texts:
            with self.subTest(text=text):
                with self.assertRaises(tomllib.TOMLDecodeError):
                    tomllib.loads(text)
                with self.assertRaises(ValueError):
                    mcp._PolicyTomlParser(text).parse()
                pol_file.write_text(text, encoding="utf-8")
                std_pol = mcp._read_ga_project_policy(pol_dir)
                with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
                    fb_pol = mcp._read_ga_project_policy(pol_dir)
                self.assertEqual(fb_pol, std_pol)
                self.assertTrue(fb_pol["policy_unreadable"])
                self.assertTrue(fb_pol["airgap"])

    def test_toml_fallback_validates_and_types_timestamps(self) -> None:
        import datetime
        import tomllib

        good = (
            "airgap = false\n"
            "last_updated = 2026-12-31 12:00:00Z\n"
            "local_dt = 2026-12-31 12:00:00.123\n"
            "offset_dt = 2026-12-31 12:00:00+05:30\n"
            "local_d = 2026-12-31\n"
            "local_t = 12:00:00\n"
        )
        fb = mcp._PolicyTomlParser(good).parse()
        std = tomllib.loads(good)
        self.assertIsInstance(fb["last_updated"], datetime.datetime)
        self.assertIsInstance(fb["local_dt"], datetime.datetime)
        self.assertIsInstance(fb["offset_dt"], datetime.datetime)
        self.assertIs(type(fb["local_d"]), datetime.date)
        self.assertIsInstance(fb["local_t"], datetime.time)
        self.assertEqual(fb["last_updated"], std["last_updated"])
        self.assertEqual(fb["local_dt"], std["local_dt"])
        self.assertEqual(fb["offset_dt"], std["offset_dt"])
        self.assertEqual(fb["local_d"], std["local_d"])
        self.assertEqual(fb["local_t"], std["local_t"])

        bad_values = [
            "2026-12-31 25:00:00Z",
            "2026-12-31 12:60:00Z",
            "2026-02-30 12:00:00Z",
            "2026-12-31T12:00:00+24:00",
            "2026-12-31 12:00:00+00:60",
            "25:00:00",
            "12:60:00",
            "2026-13-01",
            "2026-02-29",
        ]
        pol_dir = self.tmp / "proj_ts"
        pol_dir.mkdir(parents=True, exist_ok=True)
        pol_file = pol_dir / ".agy-bridge-policy.toml"
        for val in bad_values:
            text = f"airgap = false\nstamp = {val}\n"
            with self.subTest(val=val):
                with self.assertRaises(tomllib.TOMLDecodeError):
                    tomllib.loads(text)
                with self.assertRaises(ValueError):
                    mcp._PolicyTomlParser(text).parse()
                pol_file.write_text(text, encoding="utf-8")
                with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
                    fb_pol = mcp._read_ga_project_policy(pol_dir)
                self.assertTrue(fb_pol["policy_unreadable"])
                self.assertTrue(fb_pol["airgap"])

        for tier_val in ("2026-12-31 12:00:00Z", "2026-12-31T12:00:00Z"):
            text = f"tier = {tier_val}\n"
            with self.subTest(tier=tier_val):
                tomllib.loads(text)  # valid TOML, but not a string tier
                pol_file.write_text(text, encoding="utf-8")
                std_pol = mcp._read_ga_project_policy(pol_dir)
                with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
                    fb_pol = mcp._read_ga_project_policy(pol_dir)
                self.assertEqual(fb_pol, std_pol)
                self.assertTrue(fb_pol["policy_unreadable"])


class TestPR98Round4ReviewFixes(PR3BaseTest):
    def test_toml_fallback_local_times_with_fractional_seconds_not_dates(self) -> None:
        import datetime
        import tomllib

        text = (
            "airgap = false\n"
            "t_ten_chars = 12:00:00.1\n"
            "t_short_frac = 07:08:09.25\n"
            "local_d = 2026-12-31\n"
        )
        fb = mcp._PolicyTomlParser(text).parse()
        std = tomllib.loads(text)
        self.assertEqual(fb, std)
        self.assertIs(type(fb["t_ten_chars"]), datetime.time)
        self.assertEqual(fb["t_ten_chars"], datetime.time(12, 0, 0, 100000))
        self.assertEqual(fb["t_short_frac"], datetime.time(7, 8, 9, 250000))
        self.assertIs(type(fb["local_d"]), datetime.date)

        pol_dir = self.tmp / "proj_local_time"
        pol_dir.mkdir(parents=True, exist_ok=True)
        (pol_dir / ".agy-bridge-policy.toml").write_text(text, encoding="utf-8")
        with mock.patch.dict(sys.modules, {"tomllib": None, "tomli": None}):
            pol = mcp._read_ga_project_policy(pol_dir)
        self.assertEqual(pol, {"airgap": False, "policy_unreadable": False, "present": True})

    def test_toml_fallback_normalizes_fractional_seconds_to_six_digits(self) -> None:
        import datetime

        text = (
            "airgap = false\n"
            "dt_z = 2026-12-31T12:00:00.1234Z\n"
            "dt_off = 2026-12-31T12:00:00.1234+05:30\n"
            "dt_trunc = 2026-12-31T12:00:00.1234569Z\n"
            "t_frac = 12:00:00.1234\n"
            "t_trunc = 12:00:00.9999999\n"
        )
        real_dt_fromiso = datetime.datetime.fromisoformat
        real_t_fromiso = datetime.time.fromisoformat

        def strict_dt_fromiso(value: str) -> datetime.datetime:
            frac = value.split(".", 1)[1] if "." in value else ""
            frac_digits = frac.split("+", 1)[0].split("-", 1)[0]
            if frac and len(frac_digits) not in (3, 6):
                raise ValueError(f"Python 3.10 incompatible fraction: {value}")
            return real_dt_fromiso(value)

        def strict_t_fromiso(value: str) -> datetime.time:
            frac = value.split(".", 1)[1] if "." in value else ""
            if frac and len(frac) not in (3, 6):
                raise ValueError(f"Python 3.10 incompatible fraction: {value}")
            return real_t_fromiso(value)

        dt_shim = type("DtShim", (), {"fromisoformat": staticmethod(strict_dt_fromiso)})
        t_shim = type("TimeShim", (), {"fromisoformat": staticmethod(strict_t_fromiso)})
        dt_mod_shim = type("DatetimeModShim", (), {
            "date": datetime.date, "time": t_shim, "datetime": dt_shim, "timezone": datetime.timezone,
        })()
        with mock.patch.object(mcp, "datetime", dt_mod_shim):
            fb = mcp._PolicyTomlParser(text).parse()

        self.assertEqual(fb["dt_z"], datetime.datetime(2026, 12, 31, 12, 0, 0, 123400, tzinfo=datetime.timezone.utc))
        self.assertEqual(fb["dt_z"].microsecond, 123400)
        self.assertEqual(fb["dt_off"].microsecond, 123400)
        self.assertEqual(fb["dt_off"].utcoffset(), datetime.timedelta(hours=5, minutes=30))
        self.assertEqual(fb["dt_trunc"].microsecond, 123456)
        self.assertEqual(fb["t_frac"], datetime.time(12, 0, 0, 123400))
        self.assertEqual(fb["t_trunc"].microsecond, 999999)


if __name__ == "__main__":
    unittest.main()
