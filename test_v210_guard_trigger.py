#!/usr/bin/env python3
"""Regression tests for agy_guard v2.10.0 smart trigger engine, hybrid mode, and zombie state fixes."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import agy_guard  # noqa: E402


def _choose_non_tmp_parent() -> Path:
    for cand in (Path("/dev/shm"), Path("/var/tmp"), REPO_ROOT):
        if cand.is_dir() and os.access(cand, os.W_OK):
            return cand
    return Path(tempfile.gettempdir())


def _write_lines_file(path: Path, lines: int, prefix: str = "line") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f"{prefix}_{i} = {i}" for i in range(lines)) + "\n"
    path.write_text(body, encoding="utf-8")
    return path


class GuardV210BaseTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_env = os.environ.copy()
        self.tmp_root = tempfile.TemporaryDirectory(
            prefix="agy_v210_test_",
            dir=str(_choose_non_tmp_parent()),
        )
        base = Path(self.tmp_root.name)
        self.home_dir = base / "home"
        self.cache_dir = base / "cache" / "agy-guard"
        self.bridge_root = base / "bridge_work"
        self.telem_dir = base / "telemetry"
        self.work_dir = base / "workspace"
        for d in (self.home_dir, self.cache_dir, self.bridge_root, self.telem_dir, self.work_dir):
            d.mkdir(parents=True, exist_ok=True)
        os.environ["HOME"] = str(self.home_dir)
        os.environ["AGY_GUARD_CACHE_DIR"] = str(self.cache_dir)
        os.environ["AGY_GEMINI_BRIDGE_ROOT"] = str(self.bridge_root)
        os.environ["AGY_BRIDGE_ROOT"] = str(self.bridge_root)
        os.environ["AGY_BRIDGE_TELEMETRY_DIR"] = str(self.telem_dir)
        for k in (
            "AGY_BRIDGE_GUARD_MODE",
            "AGY_BRIDGE_BROWSER_POLICY",
            "AGY_BRIDGE_TRIGGER_SENSITIVITY",
            "AGY_BRIDGE_EXISTING_ATTACHED_BG_DISPATCH",
            "AGY_BRIDGE_FORCE_BG_DISPATCH",
            "AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT",
            "AGY_DISABLE_BRIDGE_GUARD_HOOK",
            "AGY_BRIDGE_INTERNAL_CALL",
            "AGY_CICD_WATCHDOG_ACTIVE",
            "ANTIGRAVITY_SOURCE_METADATA",
            "ANTIGRAVITY_CONVERSATION_ID",
        ):
            os.environ.pop(k, None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        self.tmp_root.cleanup()

    def _funnel_events(self) -> List[Dict[str, Any]]:
        path = self.telem_dir / "guard_funnel.jsonl"
        if not path.is_file():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _load_state(self, platform: str, conv_id: str) -> Dict[str, Any]:
        payload = {"conversationId": conv_id, "cwd": str(self.work_dir)}
        state_path = self.cache_dir / "sessions" / agy_guard._session_key_filename(platform, payload)
        return json.loads(state_path.read_text(encoding="utf-8"))


class TestV210ZombieLockAndTelemetry(GuardV210BaseTestCase):
    def test_versions_and_constants(self) -> None:
        self.assertEqual(agy_guard.GUARD_VERSION, "3.2.0")
        self.assertEqual(agy_guard.POLICY_VERSION, "3.2.0-autopilot")
        self.assertEqual(agy_guard.BRIDGE_IN_PROGRESS_TTL_SECONDS, 900)
        self.assertIn("background_in_flight", agy_guard.VALID_STOP_AUDIT_RESULTS)
        self.assertIn("hybrid", agy_guard.VALID_MODES)

    def test_post_tool_succeeded_allows_error_in_markdown_body(self) -> None:
        # Normal Bridge markdown report mentioning "Error:" in body must succeed
        self.assertTrue(
            agy_guard._post_tool_succeeded(
                {
                    "tool_response": {
                        "text": "# Result: Analysis\n\nError: none found in module A.\n",
                    }
                },
                via_mcp=True,
            )
        )
        self.assertTrue(
            agy_guard._post_tool_succeeded(
                {
                    "tool_response": {
                        "text": "[agy-bridge autopilot job=j1]\nError: discussed in report body",
                    }
                },
                via_mcp=True,
            )
        )
        self.assertTrue(
            agy_guard._post_tool_succeeded(
                {
                    "tool_response": {
                        "text": "Summary of findings:\nError: transient warning handled\n",
                    }
                },
                via_mcp=False,
            )
        )
        # Real line-0 failures and MCP JSON failures must fail
        for bad_txt in (
            "Error: rclone failed",
            "BridgeError: auth expired",
            "BridgeTimeoutError: timed out after 120s",
            "Traceback (most recent call last):\n  File \"x.py\", line 1",
        ):
            self.assertFalse(
                agy_guard._post_tool_succeeded({"tool_response": {"text": bad_txt}}, via_mcp=True),
                bad_txt,
            )
        self.assertFalse(
            agy_guard._post_tool_succeeded(
                {"tool_response": {"text": '{"ok": false, "error": "boom"}'}},
                via_mcp=True,
            )
        )
        self.assertFalse(
            agy_guard._post_tool_succeeded(
                {"tool_response": {"text": '{"ok": true, "timed_out": true, "status": "running"}'}},
                via_mcp=True,
            )
        )

    def test_collection_paths_jobs_wait_status_outbox_and_cli(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        conv = {"conversationId": "conv-collect-paths", "cwd": str(self.work_dir)}

        # 1) bridge_jobs(action="collect"/"result"/"get") and bridge_jobs(action="status", done) collect
        for idx, act in enumerate(("wait", "collect", "result", "get")):
            agy_guard.evaluate_hook(
                "agy",
                "PostToolUse",
                {
                    **conv,
                    "toolCall": {
                        "id": f"bg-{idx}",
                        "name": "mcp_agy-gemini-bridge_bridge_run",
                        "args": {"prompt": "test", "background": True},
                    },
                },
            )
            self.assertEqual(self._load_state("agy", "conv-collect-paths")["bridge_status"], "in_progress")
            agy_guard.evaluate_hook(
                "agy",
                "PostToolUse",
                {
                    **conv,
                    "toolCall": {
                        "id": f"col-{idx}",
                        "name": "mcp_agy-gemini-bridge_bridge_jobs",
                        "args": {"action": act, "job_id": f"j-{idx}"},
                    },
                    "tool_response": {"text": "# Result: done\nError: discussed safely"},
                },
            )
            st = self._load_state("agy", "conv-collect-paths")
            self.assertEqual(st["bridge_status"], "idle")
            self.assertIsNone(st["bridge_started_at"])
            self.assertFalse(st["bridge_in_flight_bg"])

        # 2) bridge_jobs(action="status") with running does NOT collect; with done DOES collect
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {
                    "id": "bg-st",
                    "name": "mcp_agy-gemini-bridge_bridge_run",
                    "args": {"prompt": "test", "background": True},
                },
            },
        )
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {
                    "id": "st-run",
                    "name": "mcp_agy-gemini-bridge_bridge_jobs",
                    "args": {"action": "status", "job_id": "j-st"},
                },
                "tool_response": {"text": '{"status": "running", "job_id": "j-st"}'},
            },
        )
        self.assertEqual(self._load_state("agy", "conv-collect-paths")["bridge_status"], "in_progress")

        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {
                    "id": "st-done",
                    "name": "mcp_agy-gemini-bridge_bridge_jobs",
                    "args": {"action": "status", "job_id": "j-st"},
                },
                "tool_response": {"text": '{"status": "completed", "job_id": "j-st"}'},
            },
        )
        self.assertEqual(self._load_state("agy", "conv-collect-paths")["bridge_status"], "idle")

        # 3) CLI agy-bridge jobs wait / collect and 02_OUTBOX/*.result.md
        self.assertEqual(agy_guard._classify_bridge_command("agy-bridge jobs wait j1"), "collect")
        self.assertEqual(agy_guard._classify_bridge_command("python3 bridge.py jobs collect j1"), "collect")
        self.assertTrue(agy_guard._is_archive_result_path("/tmp/bridge_work/02_OUTBOX/task1.result.md"))
        self.assertTrue(agy_guard._is_archive_result_path("/tmp/bridge_work/03_ARCHIVE/task1/task1.result.md"))

    def test_stop_background_in_flight_vs_ttl_expiry_and_zombie_clear(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "enforce"
        conv_bg = {"conversationId": "conv-bg-stop", "cwd": str(self.work_dir)}
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv_bg,
                "toolCall": {
                    "id": "bg-1",
                    "name": "mcp_agy-gemini-bridge_bridge_run",
                    "args": {"prompt": "test", "background": True},
                },
            },
        )
        st = self._load_state("agy", "conv-bg-stop")
        self.assertTrue(st["bridge_in_flight_bg"])
        self.assertIsNotNone(st["bridge_started_at"])

        # Stop while valid bg job is in flight -> background_in_flight (not uncollected failure)
        agy_guard.evaluate_hook("agy", "Stop", conv_bg)
        audits = [e for e in self._funnel_events() if e.get("event") == "stop_audit"]
        self.assertEqual(audits[-1]["result"], "background_in_flight")
        # State stays in_progress while within TTL
        self.assertEqual(self._load_state("agy", "conv-bg-stop")["bridge_status"], "in_progress")

        # Non-bg pack followed by Stop -> pack_or_relay_uncollected ONCE, then zombie cleared
        conv_sync = {"conversationId": "conv-sync-stop", "cwd": str(self.work_dir)}
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv_sync,
                "toolCall": {"id": "pk-1", "name": "run_command", "args": {"CommandLine": "agy-bridge pack --task x"}},
            },
        )
        agy_guard.evaluate_hook("agy", "Stop", conv_sync)
        agy_guard.evaluate_hook("agy", "Stop", conv_sync)
        sync_audits = [e for e in self._funnel_events() if e.get("event") == "stop_audit"][-2:]
        self.assertEqual([a["result"] for a in sync_audits], ["pack_or_relay_uncollected", "not_applicable"])
        self.assertEqual(self._load_state("agy", "conv-sync-stop")["bridge_status"], "idle")

        # PreToolUse auto-expires zombie in_progress when TTL > 900s
        conv_ttl = {"conversationId": "conv-ttl", "cwd": str(self.work_dir)}
        f1 = _write_lines_file(self.work_dir / "ttl_1.py", 330)
        f2 = _write_lines_file(self.work_dir / "ttl_2.py", 330)
        f3 = _write_lines_file(self.work_dir / "ttl_3.py", 330)
        for idx, fp in enumerate((f1, f2)):
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv_ttl, "toolCall": {"id": f"r-{idx}", "name": "read_file", "args": {"Path": str(fp)}}},
            )
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv_ttl, "toolCall": {"id": "pk-ttl", "name": "run_command", "args": {"CommandLine": "agy-bridge pack --task t"}}},
        )
        state_path = self.cache_dir / "sessions" / agy_guard._session_key_filename("agy", conv_ttl)
        raw_st = json.loads(state_path.read_text(encoding="utf-8"))
        raw_st["bridge_started_at"] = time.time() - (agy_guard.BRIDGE_IN_PROGRESS_TTL_SECONDS + 30)
        state_path.write_text(json.dumps(raw_st), encoding="utf-8")

        res_after_ttl = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv_ttl, "toolCall": {"id": "r-3", "name": "read_file", "args": {"Path": str(f3)}}},
        )
        self.assertEqual(res_after_ttl.get("decision"), "allow")
        self.assertIn("quick_outline", json.dumps(res_after_ttl))
        self.assertEqual(self._load_state("agy", "conv-ttl")["bridge_status"], "idle")

    def test_preinvocation_non_nudged_dedup_and_worker_exempt(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "advisory"
        conv = {"conversationId": "conv-dedup-non-nudge", "cwd": str(self.work_dir)}
        for _ in range(3):
            agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "看下日志"})

        below_events = [
            e
            for e in self._funnel_events()
            if e.get("event") == "guard_decision" and e.get("reason") == "below_threshold"
        ]
        self.assertEqual(len(below_events), 1)

        # Carryover is still delivered even if non-nudged prompt was already seen
        state_path = self.cache_dir / "sessions" / agy_guard._session_key_filename("agy", conv)
        raw_st = json.loads(state_path.read_text(encoding="utf-8"))
        raw_st["carryover_nudge_msg"] = "[agy-guard] carryover reminder"
        state_path.write_text(json.dumps(raw_st), encoding="utf-8")
        res_carry = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "看下日志"})
        self.assertIn("injectSteps", res_carry)

        # Expanded WORKER_BRIEF_RE headers exempted, while normal Swarm question is NOT
        for wb in (
            "## Subagent Task\nAnalyze foo.py and bar.py architecture",
            "### Worker 2\nAudit codebase",
            "# Swarm Coordinator\nPlan rollout",
            "【子任务】分析当前架构",
            "请作为子智能体执行回归测试",
            "<subagent_task>Inspect docs</subagent_task>",
            "<worker_instructions>Review files</worker_instructions>",
        ):
            res_wb = agy_guard.classify_prompt_intent(wb)
            self.assertTrue(res_wb["worker_exempt"], wb)
            self.assertFalse(res_wb["would_nudge"], wb)

        res_swarm_q = agy_guard.classify_prompt_intent("如何优化 Swarm 调度器的架构设计？")
        self.assertFalse(res_swarm_q["worker_exempt"])
        self.assertTrue(res_swarm_q["would_nudge"])


class TestV210SmartTriggerEngineAndHybrid(GuardV210BaseTestCase):
    def test_24_prompt_benchmark_exact_recall_and_zero_false_positives(self) -> None:
        pressured_ctx = {
            "cum_read_lines": 700,
            "cum_read_bytes": 40000,
            "large_files_count": 1,
            "repo_planning_active": False,
        }
        stacktrace_prompt = (
            "帮我看一下这个报错怎么解决：\n"
            "Traceback (most recent call last):\n"
            '  File "web_relay.py", line 142, in run_relay\n'
            "    resp = await page.evaluate(js)\n"
            "RuntimeError: Execution context was destroyed, most likely because of a navigation."
        )
        cases = [
            ("everyday_clean_compare", "everyday", False, "对比 Redis 和 DuckDB 做本地遥测缓存的优缺点"),
            ("everyday_clean_explain", "everyday", False, "解释一下 Vulkan descriptor set 池化的底层原理"),
            ("everyday_action_object", "everyday_or_heavy", False, "分析当前渲染管线的架构设计"),
            ("everyday_consult_tradeoff", "everyday_or_heavy", False, "评估这个模块的重构方案和取舍"),
            ("everyday_pressured_compare", "everyday", True, "对比一下这几种调度策略的优缺点"),
            ("everyday_pressured_explain", "everyday", True, "讲讲原理，为什么会出现死锁"),
            ("everyday_pr_diff", "everyday_or_heavy", False, "review 一下当前分支的 git diff 有没有内存泄漏或边界 bug"),
            ("everyday_write_tests", "everyday_or_heavy", False, "给 MeshDecimator.cpp 生成一套完整的边界单元测试"),
            ("everyday_stacktrace", "everyday_or_heavy", False, stacktrace_prompt),
            ("everyday_deep_followup_pressured", "everyday_or_heavy", True, "这个模块的底层并发机制怎么优化？"),
            ("heavy_action_pressured_followup", "heavy", True, "梳理一下这个仓库的模块依赖和核心架构"),
            ("heavy_repo_audit", "heavy", False, "帮我全面审查一下这个项目的代码和架构设计"),
            ("heavy_repo_planning", "heavy", False, "阅读最新的roadmap以及排期矩阵文档，给出本对话接下去的执行规划"),
            ("heavy_multi_doc", "heavy", False, "对比 agy_guard.py 和 guard_ops.py 并更新 roadmap 与排期矩阵文档，给出执行规划"),
            ("heavy_fanout_compare", "heavy", False, "并行对比三套调度重构方案的架构优缺点"),
            ("silent_greeting", "none", False, "好的，继续吧"),
            ("silent_git_status", "none", False, "git status"),
            ("silent_weak_check_log", "none", False, "看下日志"),
            ("silent_weak_check_code", "none", False, "检查一下代码"),
            ("silent_weak_update_doc", "none", False, "更新一下文档"),
            ("silent_single_file_edit", "none", True, "把 foo.ts 里的类型导出"),
            ("silent_line_anchor_fix", "none", True, "把 agy_guard.py 第 120 行改一下拼写"),
            ("silent_override", "none", False, "全面审查整个仓库架构，不用 bridge"),
            ("silent_worker_brief", "none", False, "## Subagent Task\nAnalyze foo.py and bar.py architecture"),
        ]

        exact = 0
        false_pos = 0
        siphoned = 0
        for name, expect, pressured, prompt in cases:
            r = agy_guard.classify_prompt_intent(
                prompt,
                session_ctx=(pressured_ctx if pressured else None),
            )
            tier = r["tier"]
            if expect == "none":
                self.assertFalse(r["would_nudge"], f"False positive on {name}: {r}")
                self.assertEqual(tier, "none", name)
                if r["would_nudge"]:
                    false_pos += 1
            elif expect == "everyday":
                if tier == "heavy":
                    siphoned += 1
                self.assertEqual(tier, "everyday", f"Expected everyday for {name}, got {r}")
                self.assertEqual(r["recommended_model"], "4 Neon", name)
                self.assertEqual(r["recommended_thinking"], "XHigh", name)
                exact += 1
            elif expect == "heavy":
                self.assertEqual(tier, "heavy", f"Expected heavy for {name}, got {r}")
                exact += 1
            else:
                self.assertIn(tier, ("everyday", "heavy"), f"Expected everyday_or_heavy for {name}, got {r}")
                exact += 1

        self.assertEqual(exact, 15)
        self.assertEqual(false_pos, 0)
        self.assertEqual(siphoned, 0)

    def test_single_file_no_local_multi_doc_and_short_verb_guard(self) -> None:
        r_single = agy_guard.classify_prompt_intent("把 MeshDecimator.cpp 的法线修一下")
        self.assertNotIn("local_multi_doc", r_single["signals"])
        self.assertFalse(r_single["would_nudge"])

        for short_v in ("总结", "总结一下", "对比一下", "评估", "解释", "调研"):
            r_sv = agy_guard.classify_prompt_intent(short_v)
            self.assertFalse(r_sv["would_nudge"], f"Short verb false positive: {short_v!r}")

        # Widened error span (>28 chars before error word)
        r_wide_err = agy_guard.classify_prompt_intent(
            "为什么在多进程共享工作树并发合入并且开启缓存预热之后总是突然报错"
        )
        self.assertTrue(r_wide_err["would_nudge"])
        self.assertEqual(r_wide_err["tier"], "everyday")

    def test_dual_bonus_followup_and_stacktrace_variants(self) -> None:
        pressured_ctx = {
            "cum_read_lines": 700,
            "cum_read_bytes": 40000,
            "large_files_count": 1,
            "repo_planning_active": False,
        }
        r_act = agy_guard.classify_prompt_intent(
            "分析一下目前这一块里面的并发锁到底是怎么实现的？",
            session_ctx=pressured_ctx,
        )
        self.assertTrue(r_act["would_nudge"])
        self.assertEqual(r_act["tier"], "heavy")
        self.assertIn("action", r_act["signals"])
        self.assertIn("structural_bonus", r_act["signals"])
        self.assertIn("session_read_pressure", r_act["signals"])

        r_scope = agy_guard.classify_prompt_intent(
            "详细说说目前这一块里面的并发锁到底是怎么实现的？",
            session_ctx=pressured_ctx,
        )
        self.assertTrue(r_scope["would_nudge"])
        self.assertEqual(r_scope["tier"], "everyday")
        self.assertIn("scope_depth", r_scope["signals"])
        self.assertIn("structural_bonus", r_scope["signals"])
        self.assertIn("session_read_pressure", r_scope["signals"])

        # C++ compiler error & TS stacktrace trigger; 1-line error does NOT
        cpp_err = (
            "Help debug this build failure:\n"
            "src/renderer.cpp:142:15: error: no member named 'foo' in 'Bar'\n"
            "src/renderer.cpp:188:3: note: candidate function not viable\n"
            "Undefined symbols for architecture x86_64:"
        )
        r_cpp = agy_guard.classify_prompt_intent(cpp_err)
        self.assertTrue(r_cpp["would_nudge"])
        self.assertIn("pasted_log_stack", r_cpp["signals"])
        self.assertIn("FIRST before answering locally", r_cpp["rendered_nudge"])

        ts_err = (
            "Why does this crash at startup?\n"
            "TypeError: Cannot read properties of undefined (reading 'mesh')\n"
            "    at updateScene (src/scene.ts:42:15)\n"
            "    at renderFrame (src/loop.ts:108:9)"
        )
        r_ts = agy_guard.classify_prompt_intent(ts_err)
        self.assertTrue(r_ts["would_nudge"])
        self.assertIn("pasted_log_stack", r_ts["signals"])

        r_short_err = agy_guard.classify_prompt_intent("排查一下 agy_guard.py 第 50 行报错")
        self.assertFalse(r_short_err["would_nudge"])

    def test_hybrid_mode_and_nudge_sop_wording(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "hybrid"
        conv = {"conversationId": "conv-hybrid", "cwd": str(self.work_dir)}

        # SessionStart + PreInvocation behave like advisory (non-blocking nudges)
        ss = agy_guard.evaluate_hook("agy", "SessionStart", conv)
        self.assertIn("mode=hybrid", ss["injectSteps"][0]["systemMessage"]["systemMessage"])

        pre = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {**conv, "lastUserInput": "帮我全面审查一下这个项目的代码和架构设计"},
        )
        msg = pre["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("Step 1:", msg)
        self.assertIn("Step 2:", msg)
        self.assertNotIn("or probe with quick_outline + <=150-line slices", msg)
        self.assertNotIn("Probe structure first with quick_outline", msg)

        # File 1 allow + soft nudge, File 2 routing hint
        f1 = _write_lines_file(self.work_dir / "hy1.py", 330)
        f2 = _write_lines_file(self.work_dir / "hy2.py", 330)
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"id": "h1", "name": "read_file", "args": {"Path": str(f1)}}},
            ),
            {"decision": "allow"},
        )
        post1 = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "h1", "name": "read_file", "args": {"Path": str(f1)}}},
        )
        self.assertEqual(post1, {})
        self.assertTrue(self._load_state("agy", "conv-hybrid").get("carryover_nudge_msg"))
        pre2 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv, "toolCall": {"id": "h2", "name": "read_file", "args": {"Path": str(f2)}}},
        )
        self.assertEqual(pre2.get("decision"), "allow")
        self.assertIn("quick_outline", json.dumps(pre2))

    def test_search_and_bash_large_output_soft_budget(self) -> None:
        os.environ["AGY_BRIDGE_GUARD_MODE"] = "hybrid"
        conv = {"conversationId": "conv-search-budget", "cwd": str(self.work_dir)}

        # PreToolUse NEVER denies CMD_TOOLS or SEARCH_TOOLS
        self.assertEqual(
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"id": "s0", "name": "mcp_agy-fast_fast_batch_search", "args": {"queries": ["foo"]}}},
            ),
            {"decision": "allow"},
        )
        b_pre = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {**conv, "toolCall": {"id": "b0", "name": "run_command", "args": {"CommandLine": "git diff main"}}},
        )
        self.assertEqual(b_pre.get("decision"), "allow")
        self.assertIn("--b64-cmd", b_pre.get("overwrite", {}).get("CommandLine", ""))

        # 40 KiB search output -> 1.0x (>8 KiB SEARCH_TOOLS) crosses 30 KiB soft limit immediately -> overwriteResult
        big_out = "x" * (40 * 1024)
        res1 = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "s1", "name": "Grep", "args": {"pattern": "foo"}},
                "tool_response": {"output": big_out},
            },
        )
        self.assertIn("overwriteResult", res1)
        # Duplicate tool_id must not double-count
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "s1", "name": "Grep", "args": {"pattern": "foo"}},
                "tool_response": {"output": big_out},
            },
        )
        self.assertEqual(self._load_state("agy", "conv-search-budget")["cum_read_bytes"], 40 * 1024)

        res2 = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "b1", "name": "run_command", "args": {"CommandLine": "git diff HEAD~1"}},
                "tool_response": {"output": big_out},
            },
        )
        self.assertIn("overwriteResult", res2)
        self.assertEqual(self._load_state("agy", "conv-search-budget")["cum_read_bytes"], 80 * 1024)

    def test_existing_attached_bg_dispatch_and_engineering_model_config(self) -> None:
        cfg_dir = self.home_dir / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "guard.json"

        # Engineering model override + fallback
        cfg_path.write_text(
            json.dumps({
                "mode": "hybrid",
                "browser_policy": "existing-only",
                "default_engineering_model": "4 Neon",
                "default_engineering_thinking": "High",
            }),
            encoding="utf-8",
        )
        r_eng = agy_guard.classify_prompt_intent("给 MeshDecimator.cpp 生成一套完整的边界单元测试")
        self.assertTrue(r_eng["execution_writing"])
        self.assertEqual(r_eng["recommended_model"], "4 Neon")
        self.assertEqual(r_eng["recommended_thinking"], "High")

        # Default existing_attached_bg_dispatch=False keeps existing_chrome_policy
        import autopilot

        with mock.patch.object(autopilot, "spawn_background_job") as spy_spawn:
            agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {
                    "conversationId": "ex-off",
                    "cwd": str(self.work_dir),
                    "lastUserInput": "Compare SQLite vs DuckDB for local analytics",
                },
            )
            self.assertEqual(spy_spawn.call_count, 0)

        # Opt-in existing_attached_bg_dispatch=True dispatches when attached Chrome is reachable
        cfg_path.write_text(
            json.dumps({
                "mode": "hybrid",
                "browser_policy": "existing-only",
                "existing_attached_bg_dispatch": True,
            }),
            encoding="utf-8",
        )
        with mock.patch.object(
            agy_guard,
            "_probe_devtools_active_port",
            return_value={"found": True, "reachable": True, "port": 9222, "browser": "chrome"},
        ):
            with mock.patch.object(
                autopilot,
                "probe_existing_chrome_ready",
                return_value=(True, {"ready": True, "port": 9222}),
                create=True,
            ):
                with mock.patch.object(
                    autopilot,
                    "spawn_background_job",
                    return_value={"dispatched": True, "job_id": "job-attached-1"},
                ) as spy_spawn_on:
                    res_bg = agy_guard.evaluate_hook(
                        "agy",
                        "PreInvocation",
                        {
                            "conversationId": "ex-on",
                            "cwd": str(self.work_dir),
                            "lastUserInput": "Compare SQLite vs DuckDB for local analytics",
                        },
                    )
                    self.assertEqual(spy_spawn_on.call_count, 1)
                    self.assertIn("job-attached-1", res_bg["injectSteps"][0]["systemMessage"]["systemMessage"])

        with mock.patch.object(
            agy_guard,
            "_probe_devtools_active_port",
            return_value={"found": False, "reachable": False, "port": None, "browser": None},
        ):
            with mock.patch.object(
                autopilot,
                "probe_existing_chrome_ready",
                return_value=(False, {"ready": False, "reason": "no_cdp_endpoint"}),
                create=True,
            ):
                with mock.patch.object(autopilot, "spawn_background_job") as spy_spawn_not_ready:
                    agy_guard.evaluate_hook(
                        "agy",
                        "PreInvocation",
                        {
                            "conversationId": "ex-not-ready",
                            "cwd": str(self.work_dir),
                            "lastUserInput": "Compare SQLite vs DuckDB for local analytics",
                        },
                    )
                    self.assertEqual(spy_spawn_not_ready.call_count, 0)
                    decisions = [
                        e
                        for e in self._funnel_events()
                        if e.get("event") == "guard_decision" and e.get("bg_skip_reason") == "existing_chrome_not_ready"
                    ]
                    self.assertGreaterEqual(len(decisions), 1)

    def test_benchmark_local_imperative_no_nudge_and_execution_model_no_carbon_resurrection(self) -> None:
        cfg_dir = self.home_dir / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "guard.json"

        for prompt in ("我们自己的benchmark测试呢立即执行", "马上跑一下我们的benchmark测试", "跑一下benchmark"):
            res = agy_guard.classify_prompt_intent(
                prompt,
                session_ctx={"cum_read_lines": 700, "cum_read_bytes": 40000, "large_files_count": 1},
            )
            self.assertFalse(res["would_nudge"], (prompt, res))

        # Legacy default_engineering_model="4 Carbon" must NEVER resurrect 4 Carbon
        cfg_path.write_text(
            json.dumps({
                "mode": "hybrid",
                "default_execution_model": "4 Neon",
                "default_execution_thinking": "XHigh",
                "default_engineering_model": "4 Carbon",
                "default_engineering_thinking": "High",
            }),
            encoding="utf-8",
        )
        r_exec = agy_guard.classify_prompt_intent("给 MeshDecimator.cpp 生成一套完整的边界单元测试")
        self.assertEqual((r_exec["recommended_model"], r_exec["recommended_thinking"]), ("4 Neon", "XHigh"))

        cfg_path.write_text(
            json.dumps({
                "mode": "hybrid",
                "default_engineering_model": "4 Carbon",
                "default_engineering_thinking": "High",
            }),
            encoding="utf-8",
        )
        r_legacy = agy_guard.classify_prompt_intent("给 MeshDecimator.cpp 生成一套完整的边界单元测试")
        self.assertEqual((r_legacy["recommended_model"], r_legacy["recommended_thinking"]), ("4 Neon", "XHigh"))

        # Everyday PreInvocation fast lane uses 4 Hydrogen / High when attached Chrome is ready
        import autopilot

        cfg_path.write_text(
            json.dumps({
                "mode": "hybrid",
                "browser_policy": "existing-only",
                "existing_attached_bg_dispatch": True,
                "local_llm_auto": False,
            }),
            encoding="utf-8",
        )
        with mock.patch.object(autopilot, "probe_existing_chrome_ready", return_value=(True, {"ready": True, "port": 9222}), create=True):
            with mock.patch.object(autopilot, "spawn_background_job", return_value={"dispatched": True, "job_id": "job-fast-h"}, create=True) as spy_fast:
                res_ev = agy_guard.evaluate_hook(
                    "agy",
                    "PreInvocation",
                    {"conversationId": "fast-h-1", "cwd": str(self.work_dir), "lastUserInput": "Compare SQLite vs DuckDB for local analytics"},
                )
                self.assertEqual(spy_fast.call_count, 1)
                self.assertEqual(spy_fast.call_args.kwargs.get("model"), "4 Hydrogen")
                self.assertEqual(spy_fast.call_args.kwargs.get("thinking"), "High")
                self.assertIn("4 Hydrogen / High", res_ev["injectSteps"][0]["systemMessage"]["systemMessage"])


if __name__ == "__main__":
    unittest.main()
