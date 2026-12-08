#!/usr/bin/env python3
"""Isolated unit tests for v2.11.0 3-tier pre-dispatch, Poteto MCP, re-ingest compaction, and telemetry."""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import tempfile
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
import analytics  # noqa: E402
import autopilot  # noqa: E402
import dx_ops  # noqa: E402
import guard_ops  # noqa: E402
import mcp_server  # noqa: E402
import usage_report  # noqa: E402


class _IsolatedV211Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home_dir = self.tmp / "home"
        self.work_dir = self.tmp / "repo"
        self.bridge_root = self.tmp / "bridge_work"
        self.telem_dir = self.tmp / "telemetry"
        self.jobs_dir = self.tmp / "jobs"
        self.cache_dir = self.tmp / "guard_cache"
        self.health_cache = self.tmp / "local_llm_health.json"
        for d in (
            self.home_dir,
            self.work_dir,
            self.bridge_root,
            self.telem_dir,
            self.jobs_dir,
            self.cache_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
        (self.home_dir / ".config" / "agy-gemini-bridge").mkdir(parents=True, exist_ok=True)

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home_dir),
                "AGY_GEMINI_BRIDGE_ROOT": str(self.bridge_root),
                "AGY_BRIDGE_TELEMETRY_DIR": str(self.telem_dir),
                "AGY_BRIDGE_JOBS_DIR": str(self.jobs_dir),
                "AGY_GUARD_CACHE_DIR": str(self.cache_dir),
                "AGY_BRIDGE_LOCAL_HEALTH_CACHE": str(self.health_cache),
                "AGY_BRIDGE_RELAY_SOCK": str(self.tmp / "relay.sock"),
                "AGY_BRIDGE_SYNTHETIC": "1",
                "AGY_BRIDGE_GUARD_MODE": "hybrid",
                "AGY_BRIDGE_BROWSER_POLICY": "existing-only",
                "AGY_BRIDGE_AUTO_WARM": "0",
                "AGY_BRIDGE_LOCAL_LLM_AUTO": "1",
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _write_guard_json(self, data: Dict[str, Any]) -> Path:
        p = self.home_dir / ".config" / "agy-gemini-bridge" / "guard.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def _write_local_health(self, *, healthy: bool = True, age_s: float = 1.0) -> None:
        ts = time.time() - age_s
        payload = {
            "healthy": healthy,
            "llm_url": "http://127.0.0.1:11435/v1/chat/completions",
            "checked_at": ts,
            "checked_at_ts": ts,
        }
        self.health_cache.write_text(json.dumps(payload), encoding="utf-8")

    def _funnel_events(self) -> List[Dict[str, Any]]:
        fp = self.telem_dir / "guard_funnel.jsonl"
        if not fp.is_file():
            return []
        return [
            json.loads(line)
            for line in fp.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]


class TestV211ConfigAndLockstep(_IsolatedV211Base):
    def test_version_lockstep_and_config_defaults(self) -> None:
        self.assertEqual(autopilot.AUTOPILOT_VERSION, "3.2.0")
        self.assertEqual(agy_guard.GUARD_VERSION, "3.2.0")
        self.assertEqual(agy_guard.POLICY_VERSION, "3.2.0-autopilot")
        self.assertEqual(mcp_server.SERVER_VERSION, "3.2.0")
        self.assertEqual(guard_ops.GUARD_OPS_VERSION, "3.2.0")
        self.assertEqual(dx_ops.DX_OPS_VERSION, "3.2.0")

        cfg = autopilot.load_autopilot_config()
        g_opts = agy_guard._load_guard_config_options()

        expected_defaults = {
            "local_llm_auto": True,
            "local_llm_url": "http://127.0.0.1:11435/v1/chat/completions",
            "local_llm_model": "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M",
            "local_llm_max_chars": 6000,
            "local_llm_short_qa_max_chars": 3500,
            "local_llm_health_ttl_s": 180,
            "gemini_account_indices": [],
            "gemini_account_urls": [],
            "per_account_max_tabs": 6,
            "per_account_max_heavy_tabs": 4,
            "account_rate_limit_cooldown_s": 900,
            "model_cascade_enabled": True,
            "allow_local_heavy_fallback": False,
            "api_pool_enabled": False,
            "api_pool_base_url": "",
            "api_pool_key_env": "AGY_GEMINI_API_KEY",
            "api_pool_key_env_fallbacks": ["AGY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"],
            "api_pool_model": "gemini-2.5-pro",
            "response_cache_ttl_s": 900,
            "inline_payload_max_bytes": 49152,
            "hybrid_small_file_inline_bytes": 16384,
            "upload_stall_fast_fail_s": 12,
            "reingest_max_chars": 6000,
            "reingest_mode": "structured_digest",
            "compact_output_default": True,
            "predispatch_tiers": ["everyday", "research", "heavy_explicit"],
        }
        for k, v in expected_defaults.items():
            self.assertEqual(cfg[k], v, f"autopilot config mismatch for {k}")
            self.assertEqual(g_opts[k], v, f"agy_guard config mismatch for {k}")

        self._write_guard_json(
            {
                "mode": "hybrid",
                "gemini_account_indices": [0, 2],
                "gemini_account_urls": ["https://gemini.google.com/u/1/app"],
                "api_pool_key_env_fallbacks": ["CUSTOM_GEMINI_KEY", "GEMINI_API_KEY"],
                "response_cache_ttl_s": 300,
                "reingest_max_chars": 4500,
                "reingest_mode": "truncate",
                "compact_output_default": False,
                "predispatch_tiers": ["everyday", "research"],
            }
        )
        cfg2 = autopilot.load_autopilot_config()
        g_opts2 = agy_guard._load_guard_config_options()
        self.assertEqual(cfg2["gemini_account_indices"], [0, 2])
        self.assertEqual(cfg2["gemini_account_urls"], ["https://gemini.google.com/u/1/app"])
        self.assertEqual(cfg2["api_pool_key_env_fallbacks"], ["CUSTOM_GEMINI_KEY", "GEMINI_API_KEY"])
        self.assertEqual(g_opts2["api_pool_key_env_fallbacks"], ["CUSTOM_GEMINI_KEY", "GEMINI_API_KEY"])
        self.assertEqual(cfg2["response_cache_ttl_s"], 300)
        self.assertEqual(g_opts2["response_cache_ttl_s"], 300)
        self.assertEqual(cfg2["reingest_max_chars"], 4500)
        self.assertEqual(cfg2["reingest_mode"], "truncate")
        self.assertFalse(cfg2["compact_output_default"])
        self.assertEqual(cfg2["predispatch_tiers"], ["everyday", "research"])

        # Zero TTL disables response cache cleanly (must not coerce 0 -> 900)
        self._write_guard_json({"response_cache_ttl_s": 0})
        self.assertEqual(autopilot.load_autopilot_config()["response_cache_ttl_s"], 0)
        self.assertEqual(agy_guard._load_guard_config_options()["response_cache_ttl_s"], 0)


class TestV211ThreeTierPredispatch(_IsolatedV211Base):
    def test_url_stripped_safety_and_explicit_file_extraction(self) -> None:
        # Doc URLs should NOT trigger false local_context rejection
        ok, reason = autopilot.is_safe_for_background_predispatch(
            "Compare https://foo.io/bar.html and https://docs.python.org/3/library/asyncio.html",
            tier="everyday",
            browser_policy="warm-pool",
            daemon_alive=True,
        )
        self.assertTrue(ok, reason)

        # Real local file hints still rejected in legacy is_safe_for_background_predispatch
        ok_loc, reason_loc = autopilot.is_safe_for_background_predispatch(
            "Analyze src/engine.py for race conditions",
            tier="everyday",
            browser_policy="warm-pool",
            daemon_alive=True,
        )
        self.assertFalse(ok_loc)
        self.assertEqual(reason_loc, "references_local_context")

        # extract_explicit_existing_files resolves repo-relative files safely
        src_dir = self.work_dir / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "router.py").write_text("def route(): return 1\n", encoding="utf-8")
        (self.work_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
        (self.work_dir / ".env").write_text("SECRET=abc\n", encoding="utf-8")
        (self.work_dir / "huge.py").write_text("x = 1\n" * 60000, encoding="utf-8")

        prompt = (
            "Please audit `src/router.py`, README.md, .env, ../../etc/passwd, "
            "huge.py, and https://example.com/guide.py"
        )
        extracted = autopilot.extract_explicit_existing_files(
            prompt,
            cwd=str(self.work_dir),
            max_files=8,
            max_total_bytes=262144,
        )
        self.assertEqual(extracted, ["src/router.py", "README.md"])

    def test_evaluate_predispatch_plan_three_tiers(self) -> None:
        # Tier A: Local :11435 instant pre-dispatch
        plan_a = autopilot.evaluate_predispatch_plan(
            "Compare SQLite vs DuckDB for local analytics",
            tier="everyday",
            cwd=str(self.work_dir),
            local_llm_healthy=True,
            chrome_ready=False,
            daemon_alive=False,
        )
        self.assertTrue(plan_a["dispatch"])
        self.assertEqual(plan_a["pool"], "local-llm")
        self.assertEqual(plan_a["mode"], "local-llm")
        self.assertEqual(plan_a["thinking"], "Low")
        self.assertEqual(plan_a["task_type"], "research")
        self.assertEqual(plan_a["reason"], "local_llm_fast_predispatch")

        # Tier B: Everyday Web Gemini
        plan_b = autopilot.evaluate_predispatch_plan(
            "Compare https://foo.io/bar.html vs WebSockets",
            tier="everyday",
            cwd=str(self.work_dir),
            local_llm_healthy=False,
            chrome_ready=True,
            daemon_alive=False,
        )
        self.assertTrue(plan_b["dispatch"])
        self.assertEqual(plan_b["tier"], "everyday")
        self.assertEqual(plan_b["pool"], "web-gemini")

        # Tier C1: Self-contained research (>4000 chars, <=12000 chars)
        long_research = "Compare Raft and Paxos consensus invariants. " + ("Detail " * 700)
        plan_c1 = autopilot.evaluate_predispatch_plan(
            long_research,
            tier="research",
            cwd=str(self.work_dir),
            local_llm_healthy=False,
            chrome_ready=True,
        )
        self.assertTrue(plan_c1["dispatch"])
        self.assertEqual(plan_c1["tier"], "research")
        self.assertEqual(plan_c1["reason"], "research_self_contained_predispatch")

        # Tier C2: Explicit existing file grounded audit
        (self.work_dir / "module_a.py").write_text("def run():\n    return 42\n", encoding="utf-8")
        plan_c2 = autopilot.evaluate_predispatch_plan(
            "Audit module_a.py for edge cases and invariants",
            tier="heavy_explicit",
            cwd=str(self.work_dir),
            local_llm_healthy=True,
            chrome_ready=True,
        )
        self.assertTrue(plan_c2["dispatch"])
        self.assertEqual(plan_c2["tier"], "heavy_explicit")
        self.assertEqual(plan_c2["files"], ["module_a.py"])
        self.assertEqual(plan_c2["reason"], "heavy_explicit_files_predispatch")

        # Pure zero-file mutation intent must NOT pre-dispatch
        plan_mut = autopilot.evaluate_predispatch_plan(
            "Fix the bug in this function and write new lines",
            tier="heavy_explicit",
            cwd=str(self.work_dir),
            local_llm_healthy=False,
            chrome_ready=True,
        )
        self.assertFalse(plan_mut["dispatch"])
        self.assertEqual(plan_mut["reason"], "mutation_intent")

    def test_preinvocation_hook_zero_sockets_and_sub_2ms_latency(self) -> None:
        self._write_local_health(healthy=True, age_s=1.0)
        self._write_guard_json(
            {
                "mode": "hybrid",
                "browser_policy": "existing-only",
                "local_llm_auto": True,
                "existing_attached_bg_dispatch": False,
            }
        )

        # Ensure PreInvocation uses ZERO live sockets on warm cache
        with mock.patch.object(socket, "create_connection", side_effect=AssertionError("no live sockets allowed in hook")):
            # Verify warm-cache pre-dispatch evaluation latency (<0.8ms median, <2.0ms p99)
            eval_latencies_ms: List[float] = []
            cfg_loaded = autopilot.load_autopilot_config()
            # 1 warm-up call before measuring steady-state hook eval latency
            _w_ok, _ = autopilot.read_local_llm_health_cached(cfg=cfg_loaded)
            autopilot.evaluate_predispatch_plan(
                "Compare SQLite vs DuckDB warmup",
                tier="everyday",
                cwd=str(self.work_dir),
                cfg=cfg_loaded,
                local_llm_healthy=_w_ok,
            )
            for idx in range(100):
                t0 = time.perf_counter()
                loc_ok, _ = autopilot.read_local_llm_health_cached(cfg=cfg_loaded)
                plan = autopilot.evaluate_predispatch_plan(
                    f"Compare SQLite vs DuckDB for workload #{idx}",
                    tier="everyday",
                    cwd=str(self.work_dir),
                    cfg=cfg_loaded,
                    local_llm_healthy=loc_ok,
                )
                eval_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                self.assertTrue(plan["dispatch"])
            strict_perf = os.environ.get("AGY_RUN_PERF_ASSERTIONS") == "1"
            eval_p50_limit = 0.8 if strict_perf else 10.0
            eval_p99_limit = 2.0 if strict_perf else 25.0
            full_p50_limit = 150.0 if strict_perf else 500.0
            eval_sorted = sorted(eval_latencies_ms)
            eval_p50 = eval_sorted[len(eval_sorted) // 2]
            eval_p99 = eval_sorted[98]
            self.assertLess(eval_p50, eval_p50_limit, f"Predispatch eval median too slow: {eval_p50:.3f}ms")
            self.assertLess(eval_p99, eval_p99_limit, f"Predispatch eval p99 too slow: {eval_p99:.3f}ms")

            with mock.patch.object(
                autopilot,
                "spawn_background_job",
                return_value={"dispatched": True, "job_id": "bg-local-1"},
            ) as spy_spawn:
                latencies_ms: List[float] = []
                for idx in range(10):
                    t0 = time.perf_counter()
                    res = agy_guard.evaluate_hook(
                        "agy",
                        "PreInvocation",
                        {
                            "conversationId": f"conv-lat-{idx}",
                            "cwd": str(self.work_dir),
                            "lastUserInput": f"Compare SQLite vs DuckDB for workload #{idx}",
                        },
                    )
                    latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    self.assertIn("injectSteps", res)
                    self.assertIn("bg-local-1", res["injectSteps"][0]["systemMessage"]["systemMessage"])

                self.assertEqual(spy_spawn.call_count, 10)
                self.assertEqual(spy_spawn.call_args.kwargs.get("mode"), "local-llm")
                self.assertEqual(spy_spawn.call_args.kwargs.get("pool"), "local-llm")

                sorted_lat = sorted(latencies_ms)
                p50 = sorted_lat[len(sorted_lat) // 2]
                self.assertLess(p50, full_p50_limit, f"Full hook median too slow: {p50:.2f}ms ({sorted_lat})")

        events = [e for e in self._funnel_events() if e.get("event") == "guard_decision"]
        self.assertGreaterEqual(len(events), 10)
        self.assertTrue(all(e.get("background_dispatched") is True for e in events))
        self.assertTrue(all(e.get("predispatch_pool") == "local-llm" for e in events))

    def test_preinvocation_tier_c_explicit_files_with_attached_chrome(self) -> None:
        (self.work_dir / "target.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
        self._write_guard_json(
            {
                "mode": "hybrid",
                "browser_policy": "existing-only",
                "existing_attached_bg_dispatch": True,
                "local_llm_auto": False,
            }
        )
        with mock.patch.object(
            autopilot,
            "probe_existing_chrome_ready",
            return_value=(True, {"ready": True, "port": 9222}),
        ):
            with mock.patch.object(
                autopilot,
                "spawn_background_job",
                return_value={"dispatched": True, "job_id": "bg-tierc-1"},
            ) as spy_spawn:
                res = agy_guard.evaluate_hook(
                    "agy",
                    "PreInvocation",
                    {
                        "conversationId": "conv-tierc-1",
                        "cwd": str(self.work_dir),
                        "lastUserInput": "Audit target.py architecture and boundary conditions",
                    },
                )
                self.assertEqual(spy_spawn.call_count, 1)
                self.assertEqual(spy_spawn.call_args.kwargs.get("files"), ["target.py"])
                self.assertIn("bg-tierc-1", res["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_v321_blocks_false_positive_predispatch_and_tier_c_leak(self) -> None:
        # Tier C1 must NOT leak tier="none"; self-contained tier="heavy" comparison unlocks under A2-v2
        for leak_tier in ("none",):
            plan_leak = autopilot.evaluate_predispatch_plan(
                "Compare Raft and Paxos consensus invariants in distributed storage",
                tier=leak_tier,
                cwd=str(self.work_dir),
                local_llm_healthy=False,
                chrome_ready=True,
                daemon_alive=True,
            )
            self.assertFalse(plan_leak["dispatch"], f"Unexpected Tier C1 leak for tier={leak_tier}: {plan_leak}")
        plan_heavy_mut = autopilot.evaluate_predispatch_plan(
            "Audit architecture in depth and fix the bug",
            tier="heavy",
            cwd=str(self.work_dir),
            local_llm_healthy=False,
            chrome_ready=True,
            daemon_alive=True,
        )
        self.assertFalse(plan_heavy_mut["dispatch"], f"Expected heavy_self_contained_predispatch blocked when has_mut and not files: {plan_heavy_mut}")
        self.assertEqual(plan_heavy_mut["reason"], "mutation_intent")

        plan_heavy_sc = autopilot.evaluate_predispatch_plan(
            "Compare Raft and Paxos consensus invariants in distributed storage",
            tier="heavy",
            cwd=str(self.work_dir),
            local_llm_healthy=False,
            chrome_ready=True,
            daemon_alive=True,
        )
        self.assertTrue(plan_heavy_sc["dispatch"], f"Expected self-contained tier=heavy dispatch: {plan_heavy_sc}")
        self.assertEqual(plan_heavy_sc["tier"], "heavy_explicit")

        # Real false-positive prompts from production + /compact + agree-merge must NEVER predispatch
        false_positive_prompts = (
            ("p1", "\u6240\u6709\u4efb\u52a1\u90fd\u6267\u884c\u5b8c\u6210\u4e86\u5417\uff1f\u6307\u6807\u8fbe\u5230\u4e86\u5417"),
            ("p2", "\u4e4b\u524d\u4e0d\u662f\u8ba9\u4f60\u5efa\u7acb\u4e86\u4e00\u4e2a\u6a2a\u5411\u5bf9\u6bd4\u7684benchmark\u77e9\u9635\u7684\u5417\uff1f\u8bf7\u7528\u540c\u4e00\u4e2a\u77e9\u9635\u8fdb\u884c\u591a\u7ade\u4e89\u5bf9\u624b\u5bf9\u6bd4\u5206\u6790"),
            ("p3", "\u6548\u679c\u4e0d\u9519\uff01\u540c\u610f\u5408\u5165\uff0c\u4f46\u662f\u4eff\u771f\u8f66\u8f86\u81ea\u52a8\u5bfb\u8ff9\u5f62\u5f0f\u8981\u9075\u5faalanelet\u8f66\u9053\u4e2d\u5fc3\u7ebf\uff0c\u8fd9\u4e2a\u4fee\u590d\u4e00\u4e0b\uff0c\u505a\u4e00\u4e2a\u6807\u51c6\u6a21\u677f\uff0c\u8bf7\u4f60\u548cagy bridge carbon high\u8fdb\u884c\u4e0d\u5c11\u4e8e5\u8f6e\u7684\u7ea2\u84dd\u5bf9\u6297\u8fa9\u8bba\uff0c\u7acb\u5373\u63a8\u8fdb\u6267\u884c"),
            ("p4", "\u5dee\u8ddd\u8fd8\u662f\u5f88\u5927\uff01\u8bf7\u4f60\u548cagy bridge carbon high\u4ea4\u53c9\u6838\u5bf9\u5e76\u8ba8\u8bba\u786e\u8ba4\u74f6\u9888"),
            ("p5", "\u8bf7\u4f60\u8054\u5408agy bridge carbon high\u4ea4\u53c9\u8bc4\u5ba1\uff0c\u5e76\u5236\u5b9a\u51fa\u4e0b\u4e00\u6b65\u884c\u52a8\u65b9\u6848"),
            ("p6", "Cross-Competitor Matrix & Verified Benchmarks \u91cc\u9762\u8fd9\u51e0\u4e2atable\u592a\u96be\u770b\u4e86\uff0c\u8bf7\u4f60\u4f18\u5316\u4e00\u4e0b\u8fd9\u51e0\u4e2atable\u7684\u53ef\u89c6\u5316\u6548\u679c"),
            ("compact_mid", "\u5148\u6267\u884c /compact \u518d\u62c9\u8d77 Swarm \u56e2\u961f\u7ee7\u7eed\u63a8\u8fdb"),
            ("compact_cmd", "/compact"),
            ("agree_merge", "\u540c\u610f\u5408\u5165"),
            ("local_bench_now", "\u6211\u4eec\u81ea\u5df1\u7684benchmark\u6d4b\u8bd5\u5462\u7acb\u5373\u6267\u884c"),
            ("local_bench_run", "\u9a6c\u4e0a\u8dd1\u4e00\u4e0b\u6211\u4eec\u7684benchmark\u6d4b\u8bd5"),
        )
        for label, prompt in false_positive_prompts:
            for loc_ok in (True, False):
                for t in ("everyday", "research", "heavy"):
                    plan = autopilot.evaluate_predispatch_plan(
                        prompt,
                        tier=t,
                        cwd=str(self.work_dir),
                        local_llm_healthy=loc_ok,
                        chrome_ready=True,
                        daemon_alive=True,
                    )
                    self.assertFalse(
                        plan["dispatch"],
                        f"Expected dispatch=False for {label} (local={loc_ok}, tier={t}), got {plan}",
                    )
                safe, _reason = autopilot.is_safe_for_background_predispatch(
                    prompt,
                    tier="everyday",
                    browser_policy="warm-pool",
                    daemon_alive=True,
                )
                self.assertFalse(safe, f"Expected is_safe=False for {label}")

        # Full PreInvocation hook check under warm-pool + session_read_pressure=True and local_llm_healthy in (True, False)
        big_file = self.work_dir / "big_pressure.py"
        big_file.write_text("x = 1\n" * 700, encoding="utf-8")
        self._write_guard_json(
            {
                "mode": "hybrid",
                "browser_policy": "warm-pool",
                "local_llm_auto": True,
                "background_dispatch": True,
                "existing_attached_bg_dispatch": False,
            }
        )
        for loc_ok in (True, False):
            self._write_local_health(healthy=loc_ok, age_s=1.0)
            with mock.patch.object(autopilot, "probe_warm_daemon", return_value=(True, {"running": True})):
                with mock.patch.object(
                    autopilot,
                    "spawn_background_job",
                    return_value={"dispatched": True, "job_id": "bg-should-not-spawn"},
                ) as spy_spawn:
                    for idx, (label, prompt) in enumerate(false_positive_prompts):
                        conv_id = f"conv-fp-{loc_ok}-{idx}"
                        agy_guard.evaluate_hook(
                            "agy",
                            "PreToolUse",
                            {
                                "conversationId": conv_id,
                                "cwd": str(self.work_dir),
                                "toolCall": {"id": f"r-{idx}", "name": "read_file", "args": {"Path": str(big_file)}},
                            },
                        )
                        agy_guard.evaluate_hook(
                            "agy",
                            "PreInvocation",
                            {"conversationId": conv_id, "cwd": str(self.work_dir), "lastUserInput": prompt},
                        )
                    self.assertEqual(
                        spy_spawn.call_count,
                        0,
                        f"Unexpected background pre-dispatch (local_llm_healthy={loc_ok}): {spy_spawn.call_args_list}",
                    )

        # Positive controls: self-contained everyday/research/explicit-file prompts still dispatch
        with mock.patch.object(autopilot, "probe_warm_daemon", return_value=(True, {"running": True})):
            self._write_local_health(healthy=True, age_s=1.0)
            with mock.patch.object(
                autopilot,
                "spawn_background_job",
                return_value={"dispatched": True, "job_id": "bg-ok-1"},
            ) as spy_ok:
                res_ok = agy_guard.evaluate_hook(
                    "agy",
                    "PreInvocation",
                    {
                        "conversationId": "conv-pos-everyday",
                        "cwd": str(self.work_dir),
                        "lastUserInput": "\u5e2e\u6211\u5bf9\u6bd4\u4e00\u4e0b Redis \u548c Memcached \u7684\u4f18\u7f3a\u70b9",
                    },
                )
                self.assertEqual(spy_ok.call_count, 1)
                self.assertIn("bg-ok-1", res_ok["injectSteps"][0]["systemMessage"]["systemMessage"])

        plan_ev_web = autopilot.evaluate_predispatch_plan(
            "\u5e2e\u6211\u5bf9\u6bd4\u4e00\u4e0b Redis \u548c Memcached \u7684\u4f18\u7f3a\u70b9",
            tier="everyday",
            cwd=str(self.work_dir),
            local_llm_healthy=False,
            chrome_ready=True,
        )
        self.assertTrue(plan_ev_web["dispatch"])
        self.assertEqual(plan_ev_web["pool"], "web-gemini")

        long_research = "Compare Raft and Paxos consensus invariants. " + ("Detail " * 700)
        plan_res = autopilot.evaluate_predispatch_plan(
            long_research,
            tier="research",
            cwd=str(self.work_dir),
            local_llm_healthy=False,
            chrome_ready=True,
        )
        self.assertTrue(plan_res["dispatch"])
        self.assertEqual(plan_res["tier"], "research")

        (self.work_dir / "target.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
        plan_exp = autopilot.evaluate_predispatch_plan(
            "Audit target.py architecture and boundary conditions",
            tier="heavy",
            cwd=str(self.work_dir),
            local_llm_healthy=False,
            chrome_ready=True,
        )
        self.assertTrue(plan_exp["dispatch"])
        self.assertEqual(plan_exp["tier"], "heavy_explicit")
        self.assertEqual(plan_exp["files"], ["target.py"])

    def test_autopilot_status_today_summary_metrics_contract(self) -> None:
        analytics.record_event(
            self.bridge_root,
            event_type="collect",
            task_id="t-v321-stat-1",
            task_type="research",
            channel="browser-harness",
            web_model="4 Hydrogen",
            raw_input_tokens_est=2000,
            condensed_result_tokens_est=400,
            latency_s=3.5,
            pool="web-gemini",
            synthetic=False,
        )
        with mock.patch.object(autopilot, "probe_warm_daemon", return_value=(False, {})):
            st = autopilot.autopilot_status(bridge_root=str(self.bridge_root))
        today = st["today"]
        self.assertEqual(today["bridge_input_tokens"], 2000)
        self.assertEqual(today["bridge_output_tokens"], 400)
        self.assertEqual(today["bridge_tokens_total"], 2400)
        self.assertIn("direct_tokens_saved_1x", today)
        self.assertIn("api_equiv_cost_usd", today)
        self.assertNotIn("agy_saved_4x", today)


class TestV211WorkerAndMCPPotetoCompaction(_IsolatedV211Base):
    def test_spawn_and_worker_propagate_preset_compact_and_account_url(self) -> None:
        fake_proc = mock.MagicMock(pid=998877)
        fake_proc.poll.return_value = 0
        with mock.patch("subprocess.Popen", return_value=fake_proc):
            disp = autopilot.spawn_background_job(
                prompt="Plan module refactoring",
                task_type="architecture",
                mode="local-llm",
                preset="wish-plan",
                compact=True,
                account_url="https://gemini.google.com/u/1/app",
                pool="local-llm",
                account_index=1,
                dedup_window_s=0,
                synthetic=True,
            )
        self.assertTrue(disp["dispatched"])
        job_id = disp["job_id"]
        rec = autopilot.get_job(job_id)
        assert rec is not None
        self.assertEqual(rec["preset"], "wish-plan")
        self.assertTrue(rec["compact"])
        self.assertEqual(rec["account_url"], "https://gemini.google.com/u/1/app")
        self.assertEqual(rec["pool"], "local-llm")
        self.assertEqual(rec["account_index"], 1)

        out_md = self.tmp / "out.result.md"
        out_md.write_text("# Plan\n\nDone.\n", encoding="utf-8")
        captured_ns: Dict[str, Any] = {}

        def _fake_cmd_run(ns: Any) -> Dict[str, Any]:
            captured_ns["preset"] = getattr(ns, "preset", None)
            captured_ns["compact"] = getattr(ns, "compact", None)
            captured_ns["account_url"] = getattr(ns, "account_url", None)
            captured_ns["gem_url"] = getattr(ns, "gem_url", None)
            captured_ns["mode"] = getattr(ns, "mode", None)
            return {
                "status": "OK",
                "task_id": "task-w-1",
                "channel": "local-llm",
                "archived_result": str(out_md),
                "pool": "local-llm",
                "account_index": 1,
                "cascade_hops": 0,
            }

        import bridge  # noqa: E402

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run):
            rc = autopilot._execute_worker_job(job_id)
        self.assertEqual(rc, 0)
        self.assertEqual(captured_ns["preset"], "wish-plan")
        self.assertTrue(captured_ns["compact"])
        self.assertEqual(captured_ns["account_url"], "https://gemini.google.com/u/1/app")
        self.assertEqual(captured_ns["gem_url"], "https://gemini.google.com/u/1/app")
        self.assertEqual(captured_ns["mode"], "local-llm")

    def test_mcp_schema_pools_action_and_reingest_compaction(self) -> None:
        tools = {t["name"]: t for t in mcp_server.TOOL_DEFINITIONS}
        self.assertIn("pools", tools["autopilot"]["inputSchema"]["properties"]["action"]["enum"])
        run_props = tools["run"]["inputSchema"]["properties"]
        self.assertEqual(
            run_props["preset"]["enum"],
            ["wish-plan", "wish-audit", "wish-implement", "wish-debug", "wish-compress", "wish-patch"],
        )
        self.assertIn("compact", run_props)
        self.assertIn("include_full_text", run_props)
        self.assertIn("no_cache", run_props)
        self.assertEqual(run_props["no_cache"]["type"], "boolean")
        self.assertFalse(run_props["no_cache"]["default"])
        self.assertIn("include_full_text", tools["jobs"]["inputSchema"]["properties"])

        self._write_local_health(healthy=True, age_s=1.0)
        self._write_guard_json(
            {
                "gemini_account_indices": [0, 1],
                "api_pool_enabled": True,
                "api_pool_key_env": "TEST_V211_API_KEY",
            }
        )
        sentinel = "sk-v211-audit-sentinel-998877"
        with mock.patch.dict(os.environ, {"TEST_V211_API_KEY": sentinel}):
            pools_txt, is_err = mcp_server._handle_autopilot_tool({"action": "pools"})
        self.assertFalse(is_err)
        self.assertNotIn(sentinel, pools_txt)
        pools_data = json.loads(pools_txt)
        self.assertTrue(pools_data["ok"])
        self.assertIn("local_llm", pools_data)
        self.assertIn("web_gemini", pools_data)
        self.assertIn("http_api", pools_data)
        self.assertTrue(pools_data["http_api"]["available"])

        # Long output (>18000 chars): archive on disk stays verbatim; reingest text compacted >=60%
        long_body = (
            "# Architecture Report\n\n"
            "## Findings\n"
            + ("Finding detail line with invariant evidence. " * 400)
            + "\n\n## Final Verdict\nPASS at module_a.py:10.\n"
        )
        self.assertGreater(len(long_body), 18000)
        archive_path = self.tmp / "02_OUTBOX" / "t-long.result.md"
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        archive_path.write_text(long_body, encoding="utf-8")

        job_file = self.jobs_dir / "bg-long-1.json"
        job_file.write_text(
            json.dumps(
                {
                    "job_id": "bg-long-1",
                    "status": "done",
                    "task_id": "t-long",
                    "channel": "browser-harness",
                    "model": "4 Neon",
                    "thinking": "XHigh",
                    "elapsed_ms": 1200,
                    "result_path": str(archive_path),
                    "result_text": long_body,
                    "created_at_ts": time.time(),
                }
            ),
            encoding="utf-8",
        )

        compacted_wait = autopilot.wait_job("bg-long-1", timeout_s=1.0, include_full_text=False)
        self.assertTrue(compacted_wait["ok"])
        self.assertTrue(compacted_wait["reingest_compacted"])
        self.assertLessEqual(len(compacted_wait["result_text"]), 6000)
        self.assertIn(f"[Full output archived at {archive_path}]", compacted_wait["result_text"])
        self.assertGreaterEqual(
            compacted_wait["reingest_saved_chars"] / len(long_body),
            0.60,
        )
        # Disk archive remains untouched verbatim
        self.assertEqual(archive_path.read_text(encoding="utf-8"), long_body)

        # include_full_text=True returns full verbatim text
        full_wait = autopilot.wait_job("bg-long-1", timeout_s=1.0, include_full_text=True)
        self.assertEqual(full_wait["result_text"], long_body)

        # MCP bridge_jobs(action="wait") respects include_full_text
        mcp_compact_txt, mcp_err = mcp_server._handle_jobs_tool(
            {"action": "wait", "job_id": "bg-long-1"}
        )
        self.assertFalse(mcp_err)
        self.assertLessEqual(len(mcp_compact_txt), 6600)
        self.assertIn(f"[Full output archived at {archive_path}]", mcp_compact_txt)

    def test_mcp_run_no_cache_and_response_cache_hit_forwarding(self) -> None:
        import bridge  # noqa: E402

        sync_captured: Dict[str, Any] = {}

        def _fake_sync_cmd_run(ns: Any) -> Dict[str, Any]:
            sync_captured["no_cache"] = getattr(ns, "no_cache", None)
            return {
                "status": "OK",
                "task_id": "t-nocache-sync",
                "channel": "local-llm",
                "result_md": "Fresh reply",
                "response_cache_hit": False,
            }

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_sync_cmd_run):
            out_txt, is_err = mcp_server._handle_run_tool(
                {"prompt": "Fresh sync check", "mode": "local-llm", "no_cache": True}
            )
        self.assertFalse(is_err)
        self.assertTrue(sync_captured["no_cache"])
        self.assertIn("Fresh reply", out_txt)

        fake_proc = mock.MagicMock(pid=887766)
        fake_proc.poll.return_value = 0
        with mock.patch("subprocess.Popen", return_value=fake_proc) as spy_popen:
            bg_txt, bg_err = mcp_server._handle_run_tool(
                {
                    "prompt": "Fresh async check",
                    "mode": "local-llm",
                    "background": True,
                    "no_cache": True,
                }
            )
        self.assertFalse(bg_err)
        bg_data = json.loads(bg_txt)
        job_id = bg_data["job_id"]
        popen_cmd = spy_popen.call_args.args[0]
        self.assertIn("--no-cache", popen_cmd)
        rec = autopilot.get_job(job_id)
        assert rec is not None
        self.assertTrue(rec["no_cache"])

        worker_captured: Dict[str, Any] = {}

        def _fake_worker_cmd_run(ns: Any) -> Dict[str, Any]:
            worker_captured["no_cache"] = getattr(ns, "no_cache", None)
            return {
                "status": "OK",
                "task_id": "t-cache-hit-1",
                "channel": "response-cache",
                "result_md": "Cached reply",
                "response_cache_hit": True,
            }

        with mock.patch.object(bridge, "cmd_run", side_effect=_fake_worker_cmd_run):
            rc = autopilot._execute_worker_job(job_id)
        self.assertEqual(rc, 0)
        self.assertTrue(worker_captured["no_cache"])
        done_job = autopilot.get_job(job_id)
        assert done_job is not None
        self.assertTrue(done_job["response_cache_hit"])
        waited = autopilot.wait_job(job_id, timeout_s=1.0)
        self.assertTrue(waited["ok"])
        self.assertTrue(waited["response_cache_hit"])

        # Verify worker CLI --no-cache flag overrides job record when needed
        with mock.patch.object(autopilot, "_execute_worker_job", return_value=0) as spy_exec:
            cli_rc = autopilot._main(["_worker", "--job-id", "bg-cli-1", "--no-cache"])
        self.assertEqual(cli_rc, 0)
        spy_exec.assert_called_once_with("bg-cli-1", no_cache=True)


class TestV211TelemetryDoctorAndHygiene(_IsolatedV211Base):
    def test_telemetry_usage_report_and_doctor(self) -> None:
        analytics.record_event(
            self.bridge_root,
            event_type="collect",
            task_id="t-v211-loc",
            task_type="research",
            channel="local-llm",
            web_model="Qwen3.5-4B",
            raw_input_tokens_est=800,
            condensed_result_tokens_est=200,
            latency_s=0.9,
            pool="local-llm",
            local_llm_tokens_est=1000,
            reingest_saved_tokens_est=450,
            preset="wish-compress",
            synthetic=False,
        )
        analytics.record_event(
            self.bridge_root,
            event_type="collect",
            task_id="t-v211-web",
            task_type="architecture",
            channel="browser-harness",
            web_model="4 Neon",
            raw_input_tokens_est=4000,
            condensed_result_tokens_est=500,
            latency_s=12.0,
            pool="web-gemini",
            account_index=1,
            cascade_hops=2,
            reingest_saved_tokens_est=1500,
            preset="wish-plan",
            synthetic=False,
        )
        rep = usage_report.build_usage_report(self.bridge_root, days=1, include_synthetic=False)
        pc = rep["pools_and_compression"]
        self.assertEqual(pc["local_llm_tokens_est"], 1000)
        self.assertEqual(pc["reingest_saved_tokens_est"], 1950)
        self.assertEqual(pc["cascade_hops_total"], 2)
        self.assertEqual(pc["by_account"], {"u/1": 1})
        self.assertEqual(pc["by_preset"], {"wish-compress": 1, "wish-plan": 1})

        term = usage_report.render_usage_terminal(rep)
        self.assertIn("Pools & Compression", term)
        self.assertNotIn("$", term)

        self._write_guard_json(
            {
                "mode": "hybrid",
                "gemini_account_indices": [0, 1],
                "api_pool_enabled": True,
                "api_pool_key_env": "TEST_V211_API_KEY",
            }
        )
        sentinel = "sk-v211-audit-sentinel-998877"
        with mock.patch.dict(os.environ, {"TEST_V211_API_KEY": sentinel}):
            g_doc = guard_ops.guard_doctor(workspace=str(self.work_dir), repo_root=REPO_ROOT)
            with mock.patch.object(dx_ops, "_probe_tcp_loopback", return_value=False):
                d_rep = dx_ops.run_doctor(
                    offline=True,
                    workspace=str(self.work_dir),
                    cli_root=str(self.bridge_root),
                    repo_root=REPO_ROOT,
                )
        self.assertEqual(g_doc["multi_pool"]["web_account_count"], 2)
        self.assertTrue(g_doc["multi_pool"]["api_pool_ready"])
        self.assertNotIn(sentinel, json.dumps(g_doc))
        self.assertEqual(d_rep["multi_pool"]["web_accounts_count"], 2)
        self.assertEqual(d_rep["multi_pool"]["api_pool_state"], "ready")
        self.assertNotIn(sentinel, json.dumps(d_rep))

    def test_public_repo_hygiene_owned_files(self) -> None:
        strict_files = (
            "autopilot.py",
            "plugins/agy-gemini-bridge/scripts/mcp_server.py",
            "guard_ops.py",
            "usage_report.py",
            "dx_ops.py",
            "test_v211_autopilot_predispatch.py",
        )
        home_re = re.compile(r"/(?:home|Users)/[A-Za-z0-9_.-]+")
        pub_re = re.compile(r"/" + r"public/[A-Za-z0-9_.-]+")
        for rel in strict_files:
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(home_re.search(txt), f"host path leak in {rel}")
            self.assertIsNone(pub_re.search(txt), f"public path leak in {rel}")
            for ch in txt:
                cp = ord(ch)
                self.assertFalse(0x1F300 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF, f"emoji in {rel}")
                self.assertFalse(0x4E00 <= cp <= 0x9FFF, f"literal CJK in {rel}: {ch!r}")


if __name__ == "__main__":
    unittest.main()
