#!/usr/bin/env python3
"""Deep test suite for everyday/heavy AGY auto-triggers, bridge-usage token accounting, and real UDS WarmPoolDaemon IPC."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_ROOT))

import analytics  # noqa: E402
import bridge  # noqa: E402
import guard_ops  # noqa: E402
import relay_daemon  # noqa: E402
import usage_report  # noqa: E402


def _load_agy_guard():
    script = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "agy_guard.py"
    spec = importlib.util.spec_from_file_location("agy_guard_test_mod", str(script))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


agy_guard = _load_agy_guard()


def _choose_non_tmp_parent() -> Path:
    for cand in (Path("/dev/shm"), Path("/var/tmp"), REPO_ROOT):
        if cand.is_dir() and os.access(cand, os.W_OK):
            return cand
    return Path(tempfile.gettempdir())


def _write_lines(path: Path, count: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(f"line_{i} = {i}" for i in range(count)) + "\n", encoding="utf-8")
    return path


class EverydayAndHeavyAutoTriggerMatrixTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home_dir = self.tmp / "home"
        self.work_dir = Path(tempfile.mkdtemp(prefix="agy_usage_ws_", dir=str(_choose_non_tmp_parent())))
        self.bridge_root = self.tmp / "bridge_work"
        self.telem_dir = self.tmp / "telemetry"
        for d in (self.home_dir, self.work_dir, self.bridge_root, self.telem_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "AGY_GEMINI_BRIDGE_ROOT": str(self.bridge_root),
                "AGY_BRIDGE_TELEMETRY_DIR": str(self.telem_dir),
                "AGY_BRIDGE_GUARD_MODE": "advisory",
                "AGY_BRIDGE_EVERYDAY_AUTO": "1",
                "AGY_BRIDGE_SYNTHETIC": "0",
                "AGY_BRIDGE_AUTO_WARM": "0",
                "AGY_BRIDGE_BROWSER_POLICY": "existing-only",
                "AGY_BRIDGE_RELAY_SOCK": str(self.tmp / "relay.sock"),
                "AGY_BRIDGE_JOBS_DIR": str(self.tmp / "jobs"),
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        import shutil
        shutil.rmtree(self.work_dir, ignore_errors=True)
        self._tmp.cleanup()

    def test_everyday_and_heavy_trigger_recall_100pct_and_zero_false_positives(self) -> None:
        everyday_prompts = [
            "帮我对比一下 Redis 和 Memcached 的优缺点",
            "技术选型：Go 和 Rust 写轻量代理怎么选？",
            "讲讲原理：HTTP/3 QUIC 为什么比 TCP 快？",
            "评估一下这个缓存方案可行吗？",
            "帮我调研一下目前主流的开源向量数据库",
            "帮我总结一下分布式事务的两阶段提交和 Saga 模式",
            "头脑风暴一下 AI Agent 变现的 5 个方向",
            "帮我起草一封给客户的项目延期说明邮件",
            "写一份本周研发周报大纲",
            "帮我润色一下这段产品发布文案",
            "把这段产品介绍翻译成自然地道的英文",
            "帮我看看这个架构方案有没有单点瓶颈",
            "Compare SQLite vs DuckDB for local analytics workloads",
            "What is the difference between OAuth Apps and GitHub Apps?",
            "Explain how browser MutationObserver works internally",
            "Brainstorm 5 growth loops for a developer CLI product",
            "Draft a concise email summarizing our Q4 migration milestones",
            "Evaluate whether moving to event-driven queues is worth the trade-off",
        ]
        negative_controls = [
            "你好",
            "继续",
            "ok",
            "谢谢！",
            "好的，没问题",
            "git status",
            "提交并 push 代码",
            "跑一下 pytest",
            "把 config.py 第 12 行的超时改成 30",
            "Fix the typo on line 42 of src/cli.mjs",
            "rename this variable foo to bar",
            "帮我对比一下 Redis 和 Memcached，但是不用 bridge",
            "不要帮我起草周报，直接改这一个函数就行",
            "排查一下 agy_guard.py 第 50 行报错",
        ]

        triggered_everyday = 0
        for idx, text in enumerate(everyday_prompts):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": f"ev-{idx}", "cwd": str(self.work_dir), "lastUserInput": text},
            )
            self.assertTrue(res.get("injectSteps"), f"Missed everyday prompt: {text}")
            triggered_everyday += 1

        fp_count = 0
        for idx, text in enumerate(negative_controls):
            res = agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": f"neg-{idx}", "cwd": str(self.work_dir), "lastUserInput": text},
            )
            if res:
                fp_count += 1
            self.assertEqual(res, {}, f"False positive on control prompt: {text}")

        self.assertEqual(triggered_everyday, len(everyday_prompts))
        self.assertEqual(fp_count, 0)

        # Verify usage_report reflects exact trigger count + override count in guard_funnel.jsonl
        rep = usage_report.build_usage_report(self.bridge_root, days=7, include_synthetic=False)
        trig = rep["auto_triggers"]
        self.assertEqual(trig["total_triggers"], len(everyday_prompts))
        self.assertGreaterEqual(trig["everyday_triggers"], 14)
        self.assertEqual(trig["override_local_only_count"], 1)

        # Disabling everyday_auto suppresses everyday-only prompts while keeping heavy prompts active
        with mock.patch.dict(os.environ, {"AGY_BRIDGE_EVERYDAY_AUTO": "0"}):
            c_ev = agy_guard.classify_prompt_intent("帮我润色一下这段产品发布文案")
            self.assertFalse(c_ev["would_nudge"])
            c_heavy = agy_guard.classify_prompt_intent("帮我做一次全库梳理和深度调研")
            self.assertTrue(c_heavy["would_nudge"])
            self.assertEqual(c_heavy["tier"], "heavy")

    def test_v270_repo_planning_role_routing_and_existing_only_copy(self) -> None:
        planning_prompts = [
            "> 批准合并，然后请你阅读最新的roadmap以及排期矩阵文档，给出本对话接下去的执行规划",
            "Read the latest roadmap and schedule matrix docs and provide an execution plan",
        ]
        for idx, p in enumerate(planning_prompts):
            c = agy_guard.classify_prompt_intent(p)
            self.assertTrue(c["would_nudge"], p)
            self.assertEqual(c["tier"], "heavy", p)
            self.assertTrue(c["repo_planning"], p)
            self.assertEqual(c["recommended_model"], "4 Neon", p)
            self.assertEqual(c["recommended_thinking"], "XHigh", p)
            res = agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": f"rp-270-{idx}", "cwd": str(self.work_dir), "lastUserInput": p},
            )
            msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn('bridge_run(project=".", files=[...], model="4 Neon", thinking="XHigh", background=True)', msg)
            self.assertIn("reuses attached Chrome when invoked; no warm pool", msg)
            self.assertNotIn("fast warm pool", msg)

        c_write = agy_guard.classify_prompt_intent("Draft a concise email summarizing our Q4 migration milestones")
        self.assertTrue(c_write["would_nudge"])
        self.assertTrue(c_write["execution_writing"])
        self.assertEqual(c_write["recommended_model"], "4 Neon")
        self.assertEqual(c_write["recommended_thinking"], "XHigh")

        c_qa = agy_guard.classify_prompt_intent("Compare SQLite vs DuckDB for local analytics workloads")
        self.assertTrue(c_qa["would_nudge"])
        self.assertFalse(c_qa["execution_writing"])
        self.assertEqual(c_qa["recommended_model"], "4 Neon")
        self.assertEqual(c_qa["recommended_thinking"], "XHigh")
        self.assertIn("4 Neon", c_qa["rendered_nudge"])
        self.assertIn("XHigh", c_qa["rendered_nudge"])

        # Trigger Engine 2.0 everyday expansions (decision sanity, ideation, gap/next steps, fault diagnostics, open consult)
        v2_everyday_prompts = [
            "我是不是选错了这套存储方案？",
            "换用 SQLite 合适吗？",
            "有没有更多优化空间？",
            "还有什么遗漏没做？",
            "推进到哪一步了？",
            "接下来我该怎么推进？",
            "为什么这个构建任务一直报错？",
            "Did I pick the wrong queue backend?",
            "Any other suggestions for caching?",
            "What is missing before launch?",
            "这套触发器策略在精度和召回率上应该怎么取舍比较好？",
        ]
        for ep in v2_everyday_prompts:
            c_ev2 = agy_guard.classify_prompt_intent(ep)
            self.assertTrue(c_ev2["would_nudge"], f"Missed v2 everyday prompt: {ep!r}")
            self.assertEqual(c_ev2["tier"], "everyday", ep)
            self.assertEqual(c_ev2["recommended_model"], "4 Neon", ep)
            self.assertEqual(c_ev2["recommended_thinking"], "XHigh", ep)

        for ctrl in ("检查一下接口", "看一下进度", "直接合并进入main分支", "lgtm", "ls -la", "agy_guard.py:120-135"):
            c_ctrl = agy_guard.classify_prompt_intent(ctrl)
            self.assertFalse(c_ctrl["would_nudge"], f"False positive on control: {ctrl!r}")

        funnel_path = self.telem_dir / "guard_funnel.jsonl"
        events = [json.loads(line) for line in funnel_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        decs = [e for e in events if e.get("event") == "guard_decision"]
        self.assertEqual(len(decs), len(planning_prompts))
        for dec in decs:
            self.assertEqual(dec["recommended_model"], "4 Neon")
            self.assertEqual(dec["recommended_thinking"], "XHigh")
            self.assertEqual(dec["trigger_sensitivity"], "balanced")
            self.assertEqual(dec["browser_policy"], "existing-only")
            self.assertEqual(dec["bg_skip_reason"], "existing_chrome_policy")


class AgyAutoTriggerToOffloadLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home_dir = self.tmp / "home"
        self.work_dir = Path(tempfile.mkdtemp(prefix="agy_lifecycle_ws_", dir=str(_choose_non_tmp_parent())))
        self.bridge_root = self.tmp / "bridge_work"
        self.telem_dir = self.tmp / "telemetry"
        for d in (self.home_dir, self.work_dir, self.bridge_root, self.telem_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "AGY_GEMINI_BRIDGE_ROOT": str(self.bridge_root),
                "AGY_BRIDGE_TELEMETRY_DIR": str(self.telem_dir),
                "AGY_BRIDGE_GUARD_MODE": "advisory",
                "AGY_BRIDGE_EVERYDAY_AUTO": "1",
                "AGY_BRIDGE_SYNTHETIC": "0",
                "AGY_BRIDGE_AUTO_WARM": "0",
                "AGY_BRIDGE_BROWSER_POLICY": "existing-only",
                "AGY_BRIDGE_RELAY_SOCK": str(self.tmp / "relay.sock"),
                "AGY_BRIDGE_JOBS_DIR": str(self.tmp / "jobs"),
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        import shutil
        shutil.rmtree(self.work_dir, ignore_errors=True)
        self._tmp.cleanup()

    def test_command_classifier_and_end_to_end_auto_trigger_conversion(self) -> None:
        # 1) Command classification covers legacy pack/relay/collect AND fast-path run/ask/fanout/handoff
        self.assertEqual(agy_guard._classify_bridge_command("agy-bridge run --title T --instructions X"), "run_collect")
        self.assertEqual(agy_guard._classify_bridge_command("agy-bridge --no-sync ask --title T --instructions X"), "run_collect")
        self.assertEqual(agy_guard._classify_bridge_command("python3 /path/bridge.py --no-sync fanout --specs s.json"), "run_collect")
        self.assertEqual(agy_guard._classify_bridge_command("agy-bridge pack --type research --title T --instructions X"), "start")
        self.assertEqual(agy_guard._classify_bridge_command("agy-bridge handoff --from-brain latest"), "start")
        self.assertEqual(agy_guard._classify_bridge_command("agy-bridge collect --task-id t1"), "collect")
        self.assertEqual(agy_guard._classify_bridge_command("agy-bridge pull-doc --task-id t1 --latest --collect"), "collect")
        self.assertEqual(agy_guard._classify_bridge_command("pytest -q"), "")

        # 2) Episode 1: everyday prompt triggers nudge -> AGY obeys via `agy-bridge run` -> counts as followed & collected
        conv1 = {"conversationId": "sess-auto-1", "cwd": str(self.work_dir)}
        p1 = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {**conv1, "lastUserInput": "帮我对比一下 DuckDB 和 ClickHouse 的优缺点"},
        )
        self.assertIn("agy-bridge run", json.dumps(p1))
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv1,
                "toolCall": {
                    "id": "cmd-run-1",
                    "name": "run_command",
                    "args": {"CommandLine": "agy-bridge --no-sync run --type research --title Compare --instructions Go"},
                },
            },
        )

        # 3) Episode 2 (same conversation, counter reset cleanly!): 3 large reads trigger read-budget -> AGY obeys via pack+collect
        big_files = [_write_lines(self.work_dir / f"big_{i}.py", 340) for i in range(3)]
        for i, fp in enumerate(big_files):
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv1, "toolCall": {"id": f"r{i}", "name": "read_file", "args": {"Path": str(fp)}}},
            )
            agy_guard.evaluate_hook(
                "agy",
                "PostToolUse",
                {**conv1, "toolCall": {"id": f"r{i}", "name": "read_file", "args": {"Path": str(fp)}}},
            )
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv1, "toolCall": {"id": "cmd-pack-2", "name": "run_command", "args": {"CommandLine": "agy-bridge pack --type blind-audit --title A --instructions B"}}},
        )
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv1, "toolCall": {"id": "cmd-col-2", "name": "run_command", "args": {"CommandLine": "agy-bridge collect --task-id t2"}}},
        )

        # 4) Episode 3 (new conversation): heavy prompt triggers nudge, AGY ignores (no bridge cmd) -> 2/3 conversion = 66.7%
        conv2 = {"conversationId": "sess-auto-2", "cwd": str(self.work_dir)}
        agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {**conv2, "lastUserInput": "Run a repo-wide blind audit and deep research on this stack"},
        )

        rep = usage_report.build_usage_report(self.bridge_root, days=7, include_synthetic=False)
        trig = rep["auto_triggers"]
        self.assertEqual(trig["everyday_triggers"], 1)
        self.assertEqual(trig["heavy_triggers"], 1)
        self.assertGreaterEqual(trig["read_budget_triggers"], 1)
        self.assertEqual(trig["episodes_started"], 2)
        self.assertEqual(trig["episodes_collected"], 2)
        self.assertEqual(trig["triggers_followed"], 2)
        self.assertEqual(trig["distinct_triggered_episodes"], 3)
        self.assertAlmostEqual(trig["conversion_rate_pct"], 66.7, places=1)


class BridgeUsageTokenAccountingAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home_dir = self.tmp / "home"
        self.bridge_root = self.tmp / "bridge_work"
        self.telem_dir = self.tmp / "telemetry"
        for d in (self.home_dir, self.bridge_root, self.telem_dir):
            d.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "AGY_GEMINI_BRIDGE_ROOT": str(self.bridge_root),
                "AGY_BRIDGE_TELEMETRY_DIR": str(self.telem_dir),
                "AGY_BRIDGE_SYNTHETIC": "0",
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_dedup_token_accounting_filters_and_bridge_usage_bin(self) -> None:
        # Task A: multi-stage pack -> relay -> collect (must NOT triple count tokens!)
        analytics.record_event(
            self.bridge_root,
            event_type="pack",
            task_id="arch_001",
            task_type="architecture",
            channel="pack",
            web_model="4 Neon",
            thinking_level="High",
            raw_input_bytes=40000,
            raw_input_tokens_est=10000,
            condensed_result_bytes=0,
            condensed_result_tokens_est=0,
            latency_s=0.0,
        )
        analytics.record_event(
            self.bridge_root,
            event_type="relay",
            task_id="arch_001",
            task_type="architecture",
            channel="ego-browser",
            web_model="4 Neon",
            thinking_level="High",
            raw_input_bytes=40000,
            raw_input_tokens_est=10000,
            condensed_result_bytes=4000,
            condensed_result_tokens_est=1000,
            latency_s=18.5,
        )
        analytics.record_event(
            self.bridge_root,
            event_type="collect",
            task_id="arch_001",
            task_type="architecture",
            channel="ego-browser",
            web_model="4 Neon",
            thinking_level="High",
            raw_input_bytes=40000,
            raw_input_tokens_est=10000,
            condensed_result_bytes=4000,
            condensed_result_tokens_est=1000,
            latency_s=18.5,
        )

        # Task B: single-command fast warm-pool run
        analytics.record_event(
            self.bridge_root,
            event_type="collect",
            task_id="res_002",
            task_type="research",
            channel="ego-browser",
            web_model="4 Carbon",
            thinking_level="Low",
            raw_input_bytes=12000,
            raw_input_tokens_est=3000,
            condensed_result_bytes=1200,
            condensed_result_tokens_est=300,
            latency_s=4.2,
            note="fast_run transport=inline warm=True",
        )

        # Task C: local-llm (0 cloud tokens!)
        analytics.record_event(
            self.bridge_root,
            event_type="collect",
            task_id="res_003",
            task_type="research",
            channel="local-llm",
            web_model="Qwen3.5-4B",
            raw_input_bytes=8000,
            raw_input_tokens_est=2000,
            condensed_result_bytes=800,
            condensed_result_tokens_est=200,
            latency_s=1.1,
        )

        # Event D: standalone handoff (counted in handoff_count, NOT in completed_tasks)
        analytics.record_event(
            self.bridge_root,
            event_type="handoff",
            task_id="handoff_abc",
            task_type="handoff",
            channel="brain-handoff",
            raw_input_bytes=4000,
            raw_input_tokens_est=1000,
            condensed_result_bytes=4000,
            condensed_result_tokens_est=1000,
        )

        # Event E: pending uncollected pack
        analytics.record_event(
            self.bridge_root,
            event_type="pack",
            task_id="pending_004",
            task_type="research",
            channel="pack",
            web_model="4 Neon",
            raw_input_tokens_est=5000,
        )

        # Event F: synthetic smoke (excluded by default)
        analytics.record_event(
            self.bridge_root,
            event_type="collect",
            task_id="syn_005",
            task_type="research",
            channel="ego-browser",
            web_model="4 Hydrogen",
            raw_input_tokens_est=9999,
            condensed_result_tokens_est=100,
            latency_s=6.0,
            synthetic=True,
        )

        # Verify default (real only) report math
        rep = usage_report.build_usage_report(self.bridge_root, days=14, include_synthetic=False)
        self.assertEqual(rep["invocations"]["completed_tasks"], 3)
        self.assertEqual(rep["invocations"]["pending_pack_only"], 1)
        self.assertEqual(rep["invocations"]["handoff_count"], 1)
        self.assertEqual(rep["invocations"]["fast_run_count"], 1)
        self.assertEqual(rep["invocations"]["warm_pool_hits"], 1)
        self.assertEqual(rep["window"]["synthetic_events_excluded"], 1)

        # Bridge consumed tokens: Task A (10000+1000) + Task B (3000+300) + Task C (2000+200) = 15000 in + 1500 out = 16500
        self.assertEqual(rep["bridge_tokens"]["input_tokens_est"], 15000)
        self.assertEqual(rep["bridge_tokens"]["output_tokens_est"], 1500)
        self.assertEqual(rep["bridge_tokens"]["total_tokens_est"], 16500)
        self.assertEqual(rep["bridge_tokens"]["web_gemini_tokens_est"], 14300)
        self.assertEqual(rep["bridge_tokens"]["local_llm_tokens_est"], 2200)
        # AGY net saved 1x: (10000-1000) + (3000-300) + (2000-200) = 13500
        self.assertEqual(rep["agy_savings"]["direct_tokens_saved_est"], 13500)
        self.assertNotIn("compounded_tokens_saved_est", rep["agy_savings"])
        # Task A (4 Neon): 10000*3/1e6 + 1000*15/1e6 = 0.045
        # Task B (4 Carbon): 3000*2/1e6 + 300*10/1e6 = 0.009
        # Task C (local-llm): 0.0 => total 0.054
        self.assertAlmostEqual(rep["agy_savings"]["api_equiv_cost_usd"], 0.054, places=4)
        self.assertAlmostEqual(rep["agy_savings"]["direct_saved_1x_usd"]["hydrogen"], 0.0203, places=4)
        self.assertAlmostEqual(rep["agy_savings"]["direct_saved_1x_usd"]["carbon"], 0.027, places=4)
        self.assertAlmostEqual(rep["agy_savings"]["direct_saved_1x_usd"]["neon"], 0.0405, places=4)
        self.assertAlmostEqual(rep["agy_savings"]["direct_saved_1x_usd"]["opus_5_5"], 0.054, places=4)
        self.assertAlmostEqual(rep["agy_savings"]["avg_compression_ratio"], 10.0, places=2)
        self.assertEqual(rep["by_channel"]["local-llm"]["api_equiv_cost_usd"], 0.0)
        self.assertEqual(rep["by_channel"]["local-llm"]["direct_tokens_saved_est"], 1800)
        self.assertEqual(rep["by_channel"]["local-llm"]["avg_input_per_task"], 2000.0)
        self.assertEqual(rep["by_channel"]["local-llm"]["compression_ratio"], 10.0)
        self.assertNotIn("agy_saved_4x_est", rep["by_channel"]["local-llm"])

        # Include synthetic adds Task F
        rep_syn = usage_report.build_usage_report(self.bridge_root, days=14, include_synthetic=True)
        self.assertEqual(rep_syn["invocations"]["completed_tasks"], 4)
        self.assertEqual(rep_syn["bridge_tokens"]["input_tokens_est"], 24999)

        # Model & channel filters
        rep_neon = usage_report.build_usage_report(self.bridge_root, days=14, model_filter="Neon")
        self.assertEqual(rep_neon["invocations"]["completed_tasks"], 1)
        self.assertEqual(rep_neon["bridge_tokens"]["total_tokens_est"], 11000)

        rep_local = usage_report.build_usage_report(self.bridge_root, days=14, channel_filter="local-llm")
        self.assertEqual(rep_local["invocations"]["completed_tasks"], 1)
        self.assertEqual(rep_local["bridge_tokens"]["local_llm_tokens_est"], 2200)

        # Standalone bin/bridge-usage executable (both terminal table and --json)
        bin_script = REPO_ROOT / "bin" / "bridge-usage"
        self.assertTrue(bin_script.is_file())
        if not os.access(bin_script, os.X_OK):
            try:
                bin_script.chmod(bin_script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            except OSError:
                pass
        cmd_prefix = [str(bin_script)] if os.access(bin_script, os.X_OK) else [sys.executable, "-B", str(bin_script)]

        proc_txt = subprocess.run(
            [*cmd_prefix, "--today"],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            check=False,
        )
        self.assertEqual(proc_txt.returncode, 0, proc_txt.stderr)
        self.assertIn("AGY <-> Gemini Bridge Usage", proc_txt.stdout)
        self.assertIn("Bridge Consumed : 16.5K (16,500)", proc_txt.stdout)
        self.assertIn("AGY Auto-Trigger Funnel", proc_txt.stdout)
        self.assertIn("4 Neon", proc_txt.stdout)
        self.assertIn("local-llm", proc_txt.stdout)

        proc_json = subprocess.run(
            [*cmd_prefix, "--days", "14", "--json"],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            check=False,
        )
        self.assertEqual(proc_json.returncode, 0, proc_json.stderr)
        parsed = json.loads(proc_json.stdout)
        self.assertEqual(parsed["command"], "usage")
        self.assertEqual(parsed["bridge_tokens"]["total_tokens_est"], 16500)
        self.assertNotIn("compounded_tokens_saved_est", proc_json.stdout)
        self.assertNotIn("4x", proc_json.stdout.lower())
        self.assertNotIn("4x", proc_txt.stdout.lower())
        self.assertNotIn("AGYSaved4x", proc_txt.stdout)
        self.assertIn("Direct1x", proc_txt.stdout)


class WarmPoolDaemonRealUdsIpcTests(unittest.TestCase):
    def test_real_uds_daemon_ping_status_parallel_relay_auth_fail_closed_and_idle_ttl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "relay.sock"

            class FakeWorker:
                def __init__(self) -> None:
                    self._alive = False
                    self.worker_pid = 424242
                    self.active_tabs: set[str] = set()
                    self.max_concurrent = 0
                    self.lock = threading.Lock()

                def is_alive(self) -> bool:
                    return self._alive

                def start(self, startup_timeout: float = 60.0) -> dict:
                    self._alive = True
                    return {
                        "event": "ready",
                        "worker_pid": self.worker_pid,
                        "tabs": {
                            "p1": {"warm": True, "healthy": True, "active_model": "4 Carbon", "active_thinking": "Low"},
                            "p2": {"warm": True, "healthy": True, "active_model": "4 Carbon", "active_thinking": "Low"},
                        },
                    }

                def rpc(self, op: str, params: dict | None = None, timeout: float = 30.0) -> dict:
                    params = params or {}
                    if op == "status":
                        return {"ok": True, "tabs": {}}
                    if op == "reset":
                        return {"ok": True, "tabs": {"p1": {"warm": True, "healthy": True}}}
                    if op == "relay":
                        tid = str(params.get("task_id") or "")
                        tab_id = str(params.get("tab_id") or "p1")
                        if tid == "fail_auth":
                            return {
                                "ok": False,
                                "error_code": "AUTH_ERROR",
                                "auth_error": True,
                                "upload_error": False,
                                "tab_id": tab_id,
                                "error": "signin_required",
                            }
                        if tid == "fail_upload":
                            return {
                                "ok": False,
                                "error_code": "UPLOAD_ERROR",
                                "auth_error": False,
                                "upload_error": True,
                                "tab_id": tab_id,
                                "error": "chip_timeout",
                            }
                        with self.lock:
                            self.active_tabs.add(tab_id)
                            self.max_concurrent = max(self.max_concurrent, len(self.active_tabs))
                        time.sleep(0.15)
                        with self.lock:
                            self.active_tabs.discard(tab_id)
                        return {
                            "ok": True,
                            "tab_id": tab_id,
                            "spa_reset_used": True,
                            "reset_strategy": "spa_new_chat",
                            "result_md": f"# Result: {tid}\n\nServed on {tab_id}.",
                            "selected_model": "4 Carbon",
                            "fallback_used": False,
                            "model_skipped": True,
                            "latency_s": 0.16,
                            "timing_ms": {"new_chat_ms": 15, "model_ms": 1, "llm_and_wait_ms": 140},
                            "saved_assets": [],
                            "chat_url": "https://gemini.google.com/app/test",
                        }
                    return {"ok": True}

                def stop(self, *, keep_tabs: bool = False, timeout: float = 8.0) -> dict:
                    self._alive = False
                    return {"stopped": True, "kept_tabs": []}

            daemon = relay_daemon.WarmPoolDaemon(
                sock_path=sock_path,
                pool_size=2,
                idle_ttl_s=60.0,
                prewarm_on_start=False,
            )
            fake_worker = FakeWorker()
            daemon._worker = fake_worker  # type: ignore[assignment]

            srv_thread = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_thread.start()
            try:
                # Wait for socket to bind and accept connections
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    if sock_path.exists() and relay_daemon.daemon_status(sock_path).get("ok"):
                        break
                    time.sleep(0.02)
                self.assertTrue(sock_path.exists())

                # 1) ping & status over real AF_UNIX IPC
                st = relay_daemon.daemon_status(sock_path)
                self.assertTrue(st["ok"])
                self.assertTrue(st["running"])
                self.assertEqual(st["pool_size"], 2)

                # 2) Two concurrent relays acquire p1 & p2 simultaneously
                out_list: list[dict] = []
                errs: list[Exception] = []

                def _worker_call(tid: str) -> None:
                    try:
                        out_list.append(
                            relay_daemon.relay_via_warm_pool(
                                tid,
                                "hello",
                                model="4 Carbon",
                                thinking="Low",
                                sock_path=sock_path,
                                auto_start=False,
                            )
                        )
                    except Exception as exc:
                        errs.append(exc)

                t1 = threading.Thread(target=_worker_call, args=("par_1",))
                t2 = threading.Thread(target=_worker_call, args=("par_2",))
                t1.start()
                t2.start()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)
                self.assertEqual(errs, [])
                self.assertEqual(len(out_list), 2)
                self.assertEqual({r["tab_id"] for r in out_list}, {"p1", "p2"})
                self.assertEqual(fake_worker.max_concurrent, 2)
                self.assertTrue(all(r["spa_reset_used"] and r["model_skipped"] for r in out_list))

                # 3) AUTH_ERROR and UPLOAD_ERROR fail closed over real UDS IPC
                with self.assertRaises(relay_daemon.RelayDaemonAuthError):
                    relay_daemon.relay_via_warm_pool(
                        "fail_auth", "hello", sock_path=sock_path, auto_start=False
                    )
                with self.assertRaises(relay_daemon.RelayDaemonUploadError):
                    relay_daemon.relay_via_warm_pool(
                        "fail_upload", "hello", sock_path=sock_path, auto_start=False
                    )

                # 4) reset & clean shutdown remove relay.sock
                reset_res = relay_daemon.daemon_reset(sock_path=sock_path)
                self.assertTrue(reset_res.get("ok"))
                stop_res = relay_daemon.daemon_stop(sock_path=sock_path)
                self.assertTrue(stop_res.get("stopped"))
            finally:
                daemon.stop()
                srv_thread.join(timeout=5.0)
            self.assertFalse(sock_path.exists())


class GuardOpsEverydayToggleCliTests(unittest.TestCase):
    def test_guard_everyday_toggle_persists_and_affects_test_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home_dir = Path(tmp) / "home"
            home_dir.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"HOME": str(home_dir)}, clear=False):
                os.environ.pop("AGY_BRIDGE_EVERYDAY_AUTO", None)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    rc = bridge.main(["--no-sync", "guard", "everyday", "off"])
                self.assertEqual(rc, 0)
                res_off = json.loads(out.getvalue())
                self.assertFalse(res_off["everyday_auto"])

                st_off = guard_ops.guard_status()
                self.assertFalse(st_off["everyday_auto"])
                tp_off = guard_ops.guard_test_prompt("帮我润色一下这段产品发布文案")
                self.assertFalse(tp_off["would_nudge"])

                out2 = io.StringIO()
                with contextlib.redirect_stdout(out2):
                    rc2 = bridge.main(["--no-sync", "guard", "everyday", "on"])
                self.assertEqual(rc2, 0)
                res_on = json.loads(out2.getvalue())
                self.assertTrue(res_on["everyday_auto"])

                st_on = guard_ops.guard_status()
                self.assertTrue(st_on["everyday_auto"])
                tp_on = guard_ops.guard_test_prompt("帮我润色一下这段产品发布文案")
                self.assertTrue(tp_on["would_nudge"])
                self.assertEqual(tp_on["tier"], "everyday")
                self.assertEqual(tp_on["reason"], "everyday_intent_prompt")


class UsageReportPureTokensAndWindowTests(unittest.TestCase):
    def test_since_until_scenario_split_and_pure_tokens_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "bridge"
            t_dir = root / "00_STATE" / "telemetry"
            t_dir.mkdir(parents=True, exist_ok=True)
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(t_dir)}, clear=False):
                e1 = analytics.record_event(
                    root,
                    event_type="collect",
                    task_id="win_old",
                    task_type="research",
                    channel="ego-browser",
                    web_model="4 Hydrogen",
                    raw_input_bytes=400,
                    raw_input_tokens_est=120,
                    condensed_result_bytes=1600,
                    condensed_result_tokens_est=450,
                    latency_s=3.0,
                )
                e2 = analytics.record_event(
                    root,
                    event_type="collect",
                    task_id="win_large",
                    task_type="blind-audit",
                    channel="ego-browser",
                    web_model="4 Neon",
                    raw_input_bytes=60000,
                    raw_input_tokens_est=15000,
                    condensed_result_bytes=2000,
                    condensed_result_tokens_est=500,
                    latency_s=8.0,
                    input_scope="bundle",
                    bundle_tokens_est=14500,
                )
                e3 = analytics.record_event(
                    root,
                    event_type="pack",
                    task_id="win_unclosed",
                    task_type="research",
                    channel="pack",
                    raw_input_bytes=2000,
                    raw_input_tokens_est=600,
                )
            # Rewrite timestamps cleanly for [since, until) filtering test
            events_path = t_dir / "offload_events.jsonl"
            e1["ts_utc"] = "2026-12-03T04:00:00Z"
            e2["ts_utc"] = "2026-12-03T10:00:00Z"
            e3["ts_utc"] = "2026-12-03T11:00:00Z"
            events_path.write_text(
                "\n".join(json.dumps(x) for x in (e1, e2, e3)) + "\n",
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(t_dir)}, clear=False):
                rep = usage_report.build_usage_report(
                    root,
                    since_iso="2026-12-03T08:00:00Z",
                    until_iso="2026-12-04T00:00:00Z",
                )
            self.assertEqual(rep["invocations"]["completed_tasks"], 1)
            self.assertEqual(rep["bridge_tokens"]["input_tokens_est"], 15000)
            self.assertEqual(rep["bridge_tokens"]["invalid_or_unclosed_tasks"], 1)
            self.assertEqual(rep["bridge_tokens"]["invalid_or_unclosed_input_est"], 600)
            self.assertEqual(rep["agy_savings"]["large_file_direct_saved_est"], 14500)
            self.assertIn("large_file_or_diff", rep["by_scenario"])

            term_pure = usage_report.render_usage_terminal(rep)
            self.assertNotIn("$", term_pure)
            self.assertIn("By Scenario", term_pure)
            self.assertIn("Direct1x", term_pure)
            self.assertNotIn("4x", term_pure.lower())
            term_cost = usage_report.render_usage_terminal(rep, show_cost=True)
            self.assertIn("$", term_cost)
            self.assertIn("ApiEquiv$", term_cost)
            self.assertIn("reference weight only", term_cost)

    def test_official_agy_snapshot_and_legacy_jsonl_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "bridge_work"
            t_dir = base / "telemetry"
            t_dir.mkdir(parents=True, exist_ok=True)
            today_str = analytics._local_today_str()

            legacy_row = {
                "schema_version": "1.0.0",
                "ts_utc": f"{today_str}T10:00:00Z",
                "date_local": today_str,
                "event_type": "collect",
                "task_id": "legacy_u_1",
                "task_type": "research",
                "channel": "browser-harness",
                "web_model": "4 Hydrogen",
                "raw_input_bytes": 24000,
                "raw_input_tokens_est": 6000,
                "condensed_result_bytes": 2400,
                "condensed_result_tokens_est": 600,
                "compounded_tokens_saved_est": 21600,
                "reuse_multiplier": 4.0,
                "hydrogen_equiv_usd_4x": 99.0,
                "latency_s": 3.5,
                "status": "ok",
                "synthetic": False,
            }
            (t_dir / "offload_events.jsonl").write_text(
                json.dumps(legacy_row) + "\n",
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(t_dir)}, clear=False):
                rep_absent = usage_report.build_usage_report(
                    root,
                    days=14,
                    usage_json_path=base / "missing_usage_stats_latest.json",
                )
            self.assertIsNone(rep_absent["official_agy_snapshot"])
            self.assertEqual(rep_absent["agy_savings"]["direct_tokens_saved_est"], 5400)
            # 4 Hydrogen: 6000*1.5/1e6 + 600*7.5/1e6 = 0.009 + 0.0045 = 0.0135
            self.assertAlmostEqual(rep_absent["agy_savings"]["api_equiv_cost_usd"], 0.0135, places=4)

            snap_file = base / "usage_stats_latest.json"
            snap_file.write_text(
                json.dumps({
                    "generated_at": f"{today_str}T10:00:00+08:00",
                    "summary": {
                        "steps": 1200,
                        "avg_input_per_step": 180000,
                        "total_input_tokens": 216000000,
                        "uncached_input_tokens": 16000000,
                        "cache_read_tokens": 200000000,
                        "output_tokens": 1200000,
                        "cache_hit_rate_pct": 92.59,
                        "mid_zero_steps": 30,
                        "mid_zero_rate_pct": 2.5,
                        "est_cost_usd": 42.5,
                    },
                }),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(t_dir)}, clear=False):
                rep_present = usage_report.build_usage_report(
                    root,
                    days=14,
                    usage_json_path=snap_file,
                )
            snap = rep_present["official_agy_snapshot"]
            self.assertIsNotNone(snap)
            self.assertEqual(snap["steps"], 1200)
            self.assertEqual(snap["avg_input_per_step"], 180000)
            self.assertEqual(snap["total_input_tokens"], 216000000)
            self.assertEqual(snap["uncached_input_tokens"], 16000000)
            self.assertEqual(snap["cache_read_tokens"], 200000000)
            self.assertEqual(snap["output_tokens"], 1200000)
            self.assertAlmostEqual(snap["cache_hit_rate_pct"], 92.59, places=2)
            self.assertEqual(snap["mid_zero_steps"], 30)
            self.assertAlmostEqual(snap["mid_zero_rate_pct"], 2.5, places=2)
            self.assertAlmostEqual(snap["est_cost_usd"], 42.5, places=4)

            term_snap_pure = usage_report.render_usage_terminal(rep_present, show_cost=False)
            self.assertIn("AGY Official", term_snap_pure)
            self.assertNotIn("$", term_snap_pure)
            term_snap_cost = usage_report.render_usage_terminal(rep_present, show_cost=True)
            self.assertIn("$42.50", term_snap_cost)

    def test_funnel_partial_tail_and_rotated_inode_draining(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "bridge_work"
            t_dir = base / "telemetry"
            t_dir.mkdir(parents=True, exist_ok=True)
            today_str = analytics._local_today_str()
            funnel = t_dir / "guard_funnel.jsonl"
            stale_rows = t_dir / ".guard_funnel_cache.v1.rows.json"
            stale_rows.write_text("[]", encoding="utf-8")

            ev1 = {
                "schema_version": 2, "event_id": "e1", "ts": f"{today_str}T09:00:00Z", "ts_utc": f"{today_str}T09:00:00Z",
                "date_local": today_str, "event": "guard_decision", "event_type": "guard_decision",
                "decision_id": "d1", "episode_id": 1, "workspace_hash": "ws_a", "mode": "shadow",
                "policy_version": "v2", "candidate": True, "eligible": True, "action": "nudge",
                "reason": "everyday_intent_prompt", "synthetic": False,
            }
            ev2 = {
                "schema_version": 2, "event_id": "e2", "ts": f"{today_str}T09:01:00Z", "ts_utc": f"{today_str}T09:01:00Z",
                "date_local": today_str, "event": "guard_decision", "event_type": "guard_decision",
                "decision_id": "d2", "episode_id": 1, "workspace_hash": "ws_a", "mode": "shadow",
                "policy_version": "v2", "candidate": True, "eligible": True, "action": "none",
                "reason": "below_threshold", "synthetic": False,
            }
            ev3 = {
                "schema_version": 2, "event_id": "e3", "ts": f"{today_str}T09:02:00Z", "ts_utc": f"{today_str}T09:02:00Z",
                "date_local": today_str, "event": "guard_decision", "event_type": "guard_decision",
                "decision_id": "d3", "episode_id": 1, "workspace_hash": "ws_a", "mode": "shadow",
                "policy_version": "v2", "candidate": True, "eligible": True, "action": "would_deny",
                "reason": "heavy_intent_prompt", "synthetic": False,
            }
            ev3_full = json.dumps(ev3)
            partial_prefix = ev3_full[: len(ev3_full) // 2]
            funnel.write_text(json.dumps(ev1) + "\n" + json.dumps(ev2) + "\n" + partial_prefix, encoding="utf-8")

            with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(t_dir)}, clear=False):
                rep1 = usage_report.build_usage_report(root, days=14)
                gf1 = analytics.summarize_guard_funnel(t_dir, days=14)
            self.assertEqual(rep1["auto_triggers"]["total_guard_checks"], 2)
            self.assertEqual(rep1["auto_triggers"]["total_triggers"], 1)
            self.assertTrue(gf1["ingestion"]["partial_tail"])
            self.assertEqual(gf1["decisions"]["total_guard_decisions"], 2)
            self.assertFalse(stale_rows.exists())
            self.assertTrue((t_dir / ".guard_funnel_cache.v1.json").is_file())

            # Complete the partial line, append a follow-up on the old inode, rotate to .1, and start a fresh inode.
            ev_started = {
                "schema_version": 2, "event_id": "e3s", "ts": f"{today_str}T09:02:30Z", "ts_utc": f"{today_str}T09:02:30Z",
                "date_local": today_str, "event": "bridge_started", "event_type": "bridge_started",
                "last_decision_id": "d3", "episode_id": 1, "workspace_hash": "ws_a", "mode": "shadow",
                "policy_version": "v2", "synthetic": False,
            }
            with open(funnel, "a", encoding="utf-8") as fh:
                fh.write(ev3_full[len(ev3_full) // 2 :] + "\n" + json.dumps(ev_started) + "\n")
            rot1 = t_dir / "guard_funnel.jsonl.1"
            funnel.rename(rot1)

            ev4 = {
                "schema_version": 2, "event_id": "e4", "ts": f"{today_str}T09:03:00Z", "ts_utc": f"{today_str}T09:03:00Z",
                "date_local": today_str, "event": "guard_decision", "event_type": "guard_decision",
                "decision_id": "d4", "episode_id": 2, "workspace_hash": "ws_a", "mode": "shadow",
                "policy_version": "v2", "candidate": True, "eligible": True, "action": "deny",
                "reason": "large_file_budget_reached", "synthetic": False,
            }
            funnel.write_text(json.dumps(ev4) + "\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(t_dir)}, clear=False):
                rep2 = usage_report.build_usage_report(root, days=14)
                gf2 = analytics.summarize_guard_funnel(t_dir, days=14)
            self.assertEqual(rep2["auto_triggers"]["total_guard_checks"], 4)
            self.assertEqual(rep2["auto_triggers"]["total_triggers"], 3)
            self.assertEqual(rep2["auto_triggers"]["triggers_followed"], 1)
            self.assertFalse(gf2["ingestion"]["partial_tail"])
            self.assertEqual(gf2["decisions"]["total_guard_decisions"], 4)
            self.assertEqual(gf2["decisions"]["deny"], 1)

    def test_usage_report_warm_cache_hit_speed_and_raw_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "bridge_work"
            t_dir = base / "telemetry"
            t_dir.mkdir(parents=True, exist_ok=True)
            today_str = analytics._local_today_str()
            lines_arch = []
            lines_act = []
            for idx in range(1200):
                is_trig = idx % 10 == 0
                ev = {
                    "schema_version": 2, "event_id": f"ev_{idx}", "ts": f"{today_str}T10:{(idx // 60) % 60:02d}:{idx % 60:02d}Z",
                    "ts_utc": f"{today_str}T10:{(idx // 60) % 60:02d}:{idx % 60:02d}Z", "date_local": today_str,
                    "event": "guard_decision", "event_type": "guard_decision", "decision_id": f"dec_{idx}",
                    "episode_id": (idx // 20) + 1, "workspace_hash": "ws_perf", "mode": "shadow", "policy_version": "v2",
                    "candidate": True, "eligible": True, "action": "nudge" if is_trig else "none",
                    "reason": "everyday_intent_prompt" if is_trig else "below_threshold",
                    "synthetic": (idx % 37 == 0),
                }
                (lines_arch if idx < 700 else lines_act).append(json.dumps(ev))
            (t_dir / "guard_funnel.jsonl.1").write_text("\n".join(lines_arch) + "\n", encoding="utf-8")
            (t_dir / "guard_funnel.jsonl").write_text("\n".join(lines_act) + "\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(t_dir)}, clear=False):
                t0 = time.perf_counter()
                cold = usage_report.build_usage_report(root, days=14)
                cold_ms = (time.perf_counter() - t0) * 1000.0
                warm_times = []
                warm = None
                for _ in range(5):
                    t1 = time.perf_counter()
                    warm = usage_report.build_usage_report(root, days=14)
                    warm_times.append((time.perf_counter() - t1) * 1000.0)
                raw_fallback = usage_report.build_usage_report(
                    root,
                    since_iso="2000-01-01T00:00:00Z",
                    until_iso="2099-01-01T00:00:00Z",
                )
            assert warm is not None
            self.assertEqual(warm["auto_triggers"], cold["auto_triggers"])
            self.assertEqual(warm["auto_triggers"], raw_fallback["auto_triggers"])
            self.assertFalse((t_dir / ".guard_funnel_cache.v1.rows.json").exists())
            cache_meta = t_dir / ".guard_funnel_cache.v1.json"
            self.assertTrue(cache_meta.is_file())
            self.assertLess(cache_meta.stat().st_size, 100_000)
            self.assertGreater(cold_ms / max(0.01, min(warm_times)), 10.0)


if __name__ == "__main__":
    unittest.main()
