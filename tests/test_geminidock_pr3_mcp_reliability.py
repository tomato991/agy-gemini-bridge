#!/usr/bin/env python3
"""PR-3 router & MCP reliability tests for opt-in gemini-app channel and durable lifecycle."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()
