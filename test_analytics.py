#!/usr/bin/env python3
"""Offline unit tests for analytics.py and systemd unit templates."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import analytics  # noqa: E402


_EMOJI_CHECK_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\U0000FE0F"
    "]",
    flags=re.UNICODE,
)
_EMAIL_CHECK_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_HOST_PATH_CHECK_RE = re.compile(r"(?:/home/|/public/|/tmp/)")


def _sample_usage_json(generated_at: str = "2026-12-02T10:16:22+08:00") -> dict:
    return {
        "generated_at": generated_at,
        "timezone": "UTC+08:00",
        "scanned_files": 120,
        "active_sessions": 95,
        "days_filter": 14,
        "detected_accounts": [
            "fixture-user-one@example.invalid",
            "fixture-user-two@example.invalid",
        ],
        "accounts_summary": [
            {
                "account": "fixture-user-one@example.invalid",
                "steps": 1000,
                "est_cost_usd": 123.45,
            }
        ],
        "summary": {
            "steps": 1000,
            "cold_zero_steps": 40,
            "mid_zero_steps": 25,
            "mid_zero_rate_pct": 2.5,
            "cache_read_tokens": 180000000,
            "uncached_input_tokens": 20000000,
            "total_input_tokens": 200000000,
            "avg_input_per_step": 200000,
            "output_tokens": 1500000,
            "cache_hit_rate_pct": 90.0,
            "est_cost_usd": 54.75,
            "cache_drop_waste_usd": 9.12,
        },
        "rows": [
            {
                "account": "all",
                "day": "all",
                "model": "gemini-4-hydrogen-high",
                "steps": 1000,
                "avg_input_per_step": 200000,
                "total_input_tokens": 200000000,
                "cache_hit_rate_pct": 90.0,
                "est_cost_usd": 54.75,
                "cache_drop_waste_usd": 9.12,
            }
        ],
    }


def _sample_by_day_md(rows: list) -> str:
    header = (
        "## AGY Stats By Day\n\n"
        "| 日期 | 模型 | 步数 | 中途掉缓存 (冷启) | 均输入/步 | 命中缓存 Tokens | 未命中输入 | 输出 Tokens | 缓存命中率 | API 等效花销 |\n"
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |\n"
    )
    body_lines = []
    for d, steps, mid_z, mid_pct, cold_z, avg_k, cache_r, uncached, out_tok, hit_pct, cost in rows:
        body_lines.append(
            f"| {d} | gemini-4-hydrogen-high | {steps:,} | {mid_z} ({mid_pct:.1f}%) / 冷{cold_z} | {avg_k:.1f}K | {cache_r:,} | {uncached:,} | {out_tok:,} | **{hit_pct:.2f}%** | ${cost:.2f} |"
        )
        body_lines.append(
            f"| **{d}** | **当日小计** | **{steps:,}** | **{mid_z} ({mid_pct:.1f}%) / 冷{cold_z}** | **{avg_k:.1f}K** | **{cache_r:,}** | **{uncached:,}** | **{out_tok:,}** | **{hit_pct:.2f}%** | **${cost:.2f}** |"
        )
    return header + "\n".join(body_lines) + "\n"


class TestTokenEstimationAndPaths(unittest.TestCase):
    def test_estimate_tokens_empty_and_min(self) -> None:
        self.assertEqual(analytics.estimate_tokens(""), 0)
        self.assertEqual(analytics.estimate_tokens("x"), 1)

    def test_estimate_tokens_ascii_cjk_mixed(self) -> None:
        ascii_text = "a" * 360
        self.assertEqual(analytics.estimate_tokens(ascii_text), 100)

        cjk_text = "测试" * 50  # 100 CJK chars -> ~150 tokens
        self.assertEqual(analytics.estimate_tokens(cjk_text), 150)

        mixed = "def foo(): pass " + "中文注释" * 10  # 16 non-CJK (~4.44) + 40 CJK (60) -> ~64
        est = analytics.estimate_tokens(mixed)
        self.assertGreaterEqual(est, 60)
        self.assertLessEqual(est, 70)

    def test_resolve_telemetry_dir_default_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "bridge_work"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
                resolved = analytics.resolve_telemetry_dir(root)
                self.assertEqual(resolved, Path(td).resolve() / "telemetry")

            override = Path(td) / "custom_tele"
            with mock.patch.dict(os.environ, {"AGY_BRIDGE_TELEMETRY_DIR": str(override)}):
                self.assertEqual(analytics.resolve_telemetry_dir(root), override.resolve())

    def test_sanitize_repo_name_and_host_path_redaction_no_username_leak(self) -> None:
        self.assertEqual(analytics.sanitize_repo_name(""), "")
        self.assertEqual(analytics.sanitize_repo_name("/home/alice"), "unknown")
        self.assertEqual(analytics.sanitize_repo_name("/home/alice/"), "unknown")
        self.assertEqual(analytics.sanitize_repo_name("/Users/bob"), "unknown")
        self.assertEqual(analytics.sanitize_repo_name("/Users/bob/proj"), "proj")
        self.assertEqual(analytics.sanitize_repo_name("/home/alice/projects/my-secret-repo"), "my-secret-repo")
        self.assertEqual(analytics.sanitize_repo_name("~/my-repo"), "my-repo")
        self.assertEqual(analytics.sanitize_repo_name("~/"), "unknown")
        self.assertEqual(analytics.sanitize_repo_name("/root"), "unknown")
        self.assertEqual(analytics.sanitize_repo_name("/run/user/1000"), "unknown")

        for leaked in (
            "/home/alice",
            "/Users/bob/proj",
            "/root/.ssh/id_rsa",
            "/var/log/app.log",
            "/opt/tools/bin",
            "/mnt/data/secret",
            "/run/user/1000/sock",
            "~/private/notes.md",
        ):
            scrubbed = analytics.sanitize_telemetry_text(f"see {leaked} here")
            self.assertIn("[REDACTED_PATH]", scrubbed, f"Failed to redact {leaked}: {scrubbed}")
            self.assertNotIn("alice", scrubbed)
            self.assertNotIn("bob", scrubbed)
            self.assertNotIn("/Users/", scrubbed)
            self.assertNotIn("~/", scrubbed)


class TestRecordEventAndRedaction(unittest.TestCase):
    def test_record_event_math_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge_root = Path(td) / "bridge_work"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
                ev = analytics.record_event(
                    bridge_root,
                    event_type="relay",
                    task_id="task_001",
                    task_type="blind-audit",
                    repo_name="/home/alice/projects/my-secret-repo",
                    channel="cdp",
                    web_model="4 Neon",
                    thinking_level="High",
                    raw_input_bytes=400000,
                    raw_input_tokens_est=102000,
                    condensed_result_bytes=8000,
                    condensed_result_tokens_est=2000,
                    latency_s=12.3456,
                    status="ok",
                    synthetic=False,
                    note="Contact owner@example.invalid at /public/work/repo or /tmp/debug.log",
                )

            self.assertEqual(ev["repo_name"], "my-secret-repo")
            self.assertNotIn("owner@example.invalid", ev["note"])
            self.assertNotIn("/home/", ev["note"])
            self.assertNotIn("/public/", ev["note"])
            self.assertNotIn("/tmp/", ev["note"])
            self.assertEqual(ev["compression_ratio"], 51.0)
            self.assertEqual(ev["direct_tokens_saved_est"], 100000)
            self.assertNotIn("compounded_tokens_saved_est", ev)
            self.assertNotIn("reuse_multiplier", ev)
            self.assertNotIn("hydrogen_equiv_usd_4x", ev)
            self.assertNotIn("neon_equiv_usd_4x", ev)
            # 100k direct saved = 0.1M: hydrogen=0.15, carbon=0.20, neon=0.30, opus=0.40
            # matched 4 Neon api_equiv_cost = 102000*3/1e6 + 2000*15/1e6 = 0.306 + 0.03 = 0.336
            self.assertAlmostEqual(ev["api_equiv_cost_usd"], 0.336, places=6)
            self.assertAlmostEqual(ev["hydrogen_equiv_usd_1x"], 0.15, places=6)
            self.assertAlmostEqual(ev["carbon_equiv_usd_1x"], 0.20, places=6)
            self.assertAlmostEqual(ev["neon_equiv_usd_1x"], 0.30, places=6)
            self.assertAlmostEqual(ev["opus_equiv_usd_1x"], 0.40, places=6)

            events_file = Path(td) / "telemetry" / "offload_events.jsonl"
            self.assertTrue(events_file.is_file())
            raw_text = events_file.read_text(encoding="utf-8")
            self.assertIsNone(_EMAIL_CHECK_RE.search(raw_text))
            self.assertIsNone(_HOST_PATH_CHECK_RE.search(raw_text))

    def test_concurrent_record_event_atomic_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bridge_root = Path(td) / "bridge_work"
            errors = []

            def worker(idx: int) -> None:
                try:
                    for j in range(10):
                        analytics.record_event(
                            bridge_root,
                            event_type="relay",
                            task_id=f"t_{idx}_{j}",
                            channel="local-llm",
                            raw_input_tokens_est=2000,
                            condensed_result_tokens_est=400,
                        )
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
                threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

            self.assertEqual(errors, [])
            lines = (Path(td) / "telemetry" / "offload_events.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 40)
            for line in lines:
                parsed = json.loads(line)
                self.assertEqual(parsed["direct_tokens_saved_est"], 1600)


class TestBaselineAndReport(unittest.TestCase):
    def _write_fixtures(self, base: Path, day_rows: list, generated_at: str = "2026-12-02T10:16:22+08:00") -> tuple:
        u_json = base / "usage_stats_latest.json"
        u_md = base / "usage_stats_by_day_latest.md"
        u_json.write_text(json.dumps(_sample_usage_json(generated_at)), encoding="utf-8")
        u_md.write_text(_sample_by_day_md(day_rows), encoding="utf-8")
        return u_json, u_md

    def test_freeze_baseline_strips_emails_and_respects_force(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            t_dir = base / "telemetry"
            u_json, u_md = self._write_fixtures(
                base,
                [
                    ("2026-12-01", 500, 15, 3.0, 20, 210.0, 95000000, 10000000, 800000, 90.48, 28.50),
                    ("2026-12-02", 500, 10, 2.0, 20, 190.0, 85000000, 10000000, 700000, 89.47, 26.25),
                ],
            )
            frozen = analytics.freeze_baseline(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md)
            self.assertEqual(frozen["baseline_date"], "2026-12-02")
            self.assertEqual(frozen["daily_count"], 2)
            self.assertEqual(frozen["summary"]["steps"], 1000)

            b_path = t_dir / "baseline_before_bridge.json"
            raw = b_path.read_text(encoding="utf-8")
            self.assertIsNone(_EMAIL_CHECK_RE.search(raw))
            self.assertIsNone(_HOST_PATH_CHECK_RE.search(raw))

            # Modify source and verify force=False preserves existing frozen file
            u_json.write_text(json.dumps(_sample_usage_json("2026-12-09T12:00:00+08:00")), encoding="utf-8")
            frozen2 = analytics.freeze_baseline(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md, force=False)
            self.assertEqual(frozen2["baseline_date"], "2026-12-02")

            # force=True updates
            frozen3 = analytics.freeze_baseline(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md, force=True)
            self.assertEqual(frozen3["baseline_date"], "2026-12-09")

    def test_synthetic_exclusion_and_lifecycle_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bridge_root = base / "bridge_work"
            t_dir = base / "telemetry"
            u_json, u_md = self._write_fixtures(
                base,
                [("2026-12-02", 1000, 20, 2.0, 10, 200.0, 180000000, 20000000, 1500000, 90.0, 54.75)],
            )

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
                # Synthetic event MUST be excluded by default
                analytics.record_event(
                    bridge_root,
                    event_type="collect",
                    task_id="smoke_test_1",
                    channel="local-llm",
                    raw_input_tokens_est=999999,
                    condensed_result_tokens_est=100,
                    synthetic=True,
                )
                # Real multi-stage lifecycle for one task_id: pack -> relay -> collect
                analytics.record_event(
                    bridge_root,
                    event_type="pack",
                    task_id="real_task_1",
                    task_type="blind-audit",
                    repo_name="/home/user/repo-alpha",
                    raw_input_tokens_est=52000,
                    condensed_result_tokens_est=0,
                    synthetic=False,
                )
                analytics.record_event(
                    bridge_root,
                    event_type="relay",
                    task_id="real_task_1",
                    task_type="blind-audit",
                    channel="cdp",
                    web_model="4 Neon",
                    raw_input_tokens_est=52000,
                    condensed_result_tokens_est=2000,
                    latency_s=14.2,
                    synthetic=False,
                )
                analytics.record_event(
                    bridge_root,
                    event_type="collect",
                    task_id="real_task_1",
                    task_type="blind-audit",
                    channel="cdp",
                    web_model="4 Neon",
                    raw_input_tokens_est=52000,
                    condensed_result_tokens_est=2000,
                    synthetic=False,
                )

            report = analytics.build_analytics_report(
                t_dir,
                days=14,
                include_synthetic=False,
                usage_json_path=u_json,
                usage_by_day_md_path=u_md,
            )
            off = report["offload_summary"]
            self.assertEqual(off["excluded_synthetic_events"], 1)
            self.assertEqual(off["unique_completed_tasks"], 1)
            self.assertEqual(off["direct_tokens_saved_est"], 50000)
            self.assertEqual(off["total_tokens_est"], 54000)
            self.assertEqual(off["avg_input_per_task"], 52000.0)
            self.assertAlmostEqual(off["api_equiv_cost_usd"], 0.186, places=4)
            self.assertNotIn("compounded_tokens_saved_est", off)
            self.assertEqual(off["by_channel"]["cdp"]["tasks"], 1)

            report_inc = analytics.build_analytics_report(
                t_dir,
                days=14,
                include_synthetic=True,
                usage_json_path=u_json,
                usage_by_day_md_path=u_md,
            )
            self.assertEqual(report_inc["offload_summary"]["unique_completed_tasks"], 2)

    def test_before_after_honesty_and_math(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            t_dir = base / "telemetry"

            # Case 1: 0 post-bridge days -> baseline_only, None deltas
            u_json, u_md = self._write_fixtures(
                base,
                [
                    ("2026-12-01", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                    ("2026-12-02", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                ],
                generated_at="2026-12-02T10:16:22+08:00",
            )
            analytics.freeze_baseline(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md, force=True)
            rep0 = analytics.build_analytics_report(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md)
            self.assertEqual(rep0["comparison_status"], "baseline_only")
            self.assertFalse(rep0["sample_sufficient"])
            self.assertIsNone(rep0["before_after"]["deltas"]["avg_input_per_step_pct_change"])

            # Case 2: 2 post-bridge days (<3) -> early_post_bridge, sample_sufficient=False
            u_md.write_text(
                _sample_by_day_md(
                    [
                        ("2026-12-01", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                        ("2026-12-02", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                        ("2026-12-03", 1000, 10, 1.0, 5, 100.0, 95000000, 5000000, 500000, 95.0, 30.0),
                        ("2026-12-04", 1000, 10, 1.0, 5, 100.0, 95000000, 5000000, 500000, 95.0, 30.0),
                    ]
                ),
                encoding="utf-8",
            )
            rep2 = analytics.build_analytics_report(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md)
            self.assertEqual(rep2["comparison_status"], "early_post_bridge")
            self.assertFalse(rep2["sample_sufficient"])
            self.assertAlmostEqual(rep2["before_after"]["deltas"]["avg_input_per_step_pct_change"], -50.0, places=2)
            self.assertAlmostEqual(rep2["before_after"]["deltas"]["avg_daily_cost_pct_change"], -50.0, places=2)

            # Case 3: 3 post-bridge days -> comparable, sample_sufficient=True
            u_md.write_text(
                _sample_by_day_md(
                    [
                        ("2026-12-01", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                        ("2026-12-02", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                        ("2026-12-03", 1000, 10, 1.0, 5, 100.0, 95000000, 5000000, 500000, 95.0, 30.0),
                        ("2026-12-04", 1000, 10, 1.0, 5, 100.0, 95000000, 5000000, 500000, 95.0, 30.0),
                        ("2026-12-05", 1000, 10, 1.0, 5, 100.0, 95000000, 5000000, 500000, 95.0, 30.0),
                    ]
                ),
                encoding="utf-8",
            )
            rep3 = analytics.build_analytics_report(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md)
            self.assertEqual(rep3["comparison_status"], "comparable")
            self.assertTrue(rep3["sample_sufficient"])

    def test_uncollected_relay_and_submit_excluded_until_collected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bridge_root = base / "bridge_work"
            t_dir = base / "telemetry"
            u_json, u_md = self._write_fixtures(
                base,
                [("2026-12-02", 1000, 20, 2.0, 10, 200.0, 180000000, 20000000, 1500000, 90.0, 54.75)],
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
                analytics.record_event(
                    bridge_root,
                    event_type="pack",
                    task_id="uncollected_relay_task",
                    channel="cdp",
                    raw_input_tokens_est=40000,
                    condensed_result_tokens_est=0,
                )
                analytics.record_event(
                    bridge_root,
                    event_type="relay",
                    task_id="uncollected_relay_task",
                    channel="cdp",
                    raw_input_tokens_est=40000,
                    condensed_result_tokens_est=2000,
                )
                analytics.record_event(
                    bridge_root,
                    event_type="submit",
                    task_id="uncollected_submit_task",
                    channel="clipboard",
                    raw_input_tokens_est=20000,
                    condensed_result_tokens_est=1000,
                )

            rep_before = analytics.build_analytics_report(
                t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md
            )
            self.assertEqual(rep_before["offload_summary"]["unique_completed_tasks"], 0)
            self.assertEqual(rep_before["offload_summary"]["direct_tokens_saved_est"], 0)
            self.assertEqual(rep_before["offload_summary"]["pending_pack_tasks"], 2)

            rep_opt_in = analytics.build_analytics_report(
                t_dir,
                include_uncollected=True,
                usage_json_path=u_json,
                usage_by_day_md_path=u_md,
            )
            self.assertEqual(rep_opt_in["offload_summary"]["unique_completed_tasks"], 2)

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
                analytics.record_event(
                    bridge_root,
                    event_type="collect",
                    task_id="uncollected_relay_task",
                    channel="cdp",
                    raw_input_tokens_est=40000,
                    condensed_result_tokens_est=2000,
                )

            rep_after = analytics.build_analytics_report(
                t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md
            )
            self.assertEqual(rep_after["offload_summary"]["unique_completed_tasks"], 1)
            self.assertEqual(rep_after["offload_summary"]["direct_tokens_saved_est"], 38000)
            self.assertEqual(rep_after["offload_summary"]["pending_pack_tasks"], 1)

    def test_frozen_baseline_preserved_and_days_scopes_before_after(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            t_dir = base / "telemetry"
            u_json, u_md = self._write_fixtures(
                base,
                [
                    ("2026-12-01", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                    ("2026-12-02", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                ],
                generated_at="2026-12-02T10:16:22+08:00",
            )
            analytics.freeze_baseline(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md, force=True)

            # Mutate live usage JSON & by-day markdown including an altered <= baseline_date row
            u_json.write_text(json.dumps(_sample_usage_json("2026-12-05T18:00:00+08:00")), encoding="utf-8")
            u_md.write_text(
                _sample_by_day_md(
                    [
                        ("2026-12-01", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                        ("2026-12-02", 9999, 1, 0.1, 1, 999.0, 1000000, 1000000, 1000, 50.0, 999.0),
                        ("2026-12-03", 1000, 10, 1.0, 5, 100.0, 95000000, 5000000, 500000, 95.0, 30.0),
                        ("2026-12-04", 1000, 10, 1.0, 5, 100.0, 95000000, 5000000, 500000, 95.0, 30.0),
                        ("2026-12-05", 1000, 10, 1.0, 5, 100.0, 95000000, 5000000, 500000, 95.0, 30.0),
                    ]
                ),
                encoding="utf-8",
            )

            rep_full = analytics.build_analytics_report(
                t_dir, days=14, usage_json_path=u_json, usage_by_day_md_path=u_md
            )
            self.assertEqual(rep_full["baseline_date"], "2026-12-02")
            pre_days = rep_full["before_after"]["pre_bridge_days"]
            dec2 = [r for r in pre_days if r["date"] == "2026-12-02"][0]
            self.assertEqual(dec2["steps"], 1000)
            self.assertAlmostEqual(dec2["est_cost_usd"], 60.0, places=2)
            self.assertEqual(len(pre_days), 2)
            self.assertEqual(len(rep_full["before_after"]["post_bridge_days"]), 3)

            # days=4 window (2026-12-02..2026-12-05) excludes 2026-12-01 from before_after
            rep_4d = analytics.build_analytics_report(
                t_dir, days=4, usage_json_path=u_json, usage_by_day_md_path=u_md
            )
            self.assertEqual(len(rep_4d["before_after"]["pre_bridge_days"]), 1)
            self.assertEqual(rep_4d["before_after"]["pre_bridge_summary"]["days_count"], 1)
            self.assertEqual(len(rep_4d["before_after"]["post_bridge_days"]), 3)

            # days=2 window (2026-12-04..2026-12-05) has 0 pre-bridge and 2 post-bridge days
            rep_2d = analytics.build_analytics_report(
                t_dir, days=2, usage_json_path=u_json, usage_by_day_md_path=u_md
            )
            self.assertEqual(rep_2d["before_after"]["pre_bridge_summary"]["days_count"], 0)
            self.assertEqual(rep_2d["before_after"]["post_bridge_summary"]["days_count"], 2)

    def test_parse_real_subtotal_row_format(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            md_path = Path(td) / "usage_stats_by_day_latest.md"
            md_path.write_text(
                "| **2026-11-28** | **当日小计** | **17,240** | **665 (3.9%) / 冷618** | **203.1K** | **3,241,848,137** | **259,764,804** | **25,677,584** | **92.58%** | **$1160.55** |\n"
                "| **2026-12-02** | **当日小计** | **7,437** | **190 (2.6%) / 冷233** | **223.0K** | **1,577,665,875** | **81,040,807** | **8,093,497** | **95.11%** | **$395.33** |\n",
                encoding="utf-8",
            )
            rows = analytics.parse_usage_by_day_markdown(md_path)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["date"], "2026-11-28")
            self.assertEqual(rows[0]["steps"], 17240)
            self.assertEqual(rows[0]["mid_zero_steps"], 665)
            self.assertEqual(rows[0]["cold_zero_steps"], 618)
            self.assertEqual(rows[0]["avg_input_per_step"], 203100)
            self.assertEqual(rows[0]["cache_read_tokens"], 3241848137)
            self.assertEqual(rows[0]["uncached_input_tokens"], 259764804)
            self.assertAlmostEqual(rows[0]["est_cost_usd"], 1160.55, places=2)
            self.assertEqual(rows[1]["date"], "2026-12-02")
            self.assertAlmostEqual(rows[1]["cache_hit_rate_pct"], 95.11, places=2)


class TestExportersAndSystemd(unittest.TestCase):
    def test_refresh_outputs_hygiene_and_zero_cdn_svg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bridge_root = base / "bridge_work"
            t_dir = base / "telemetry"
            u_json = base / "usage_stats_latest.json"
            u_md = base / "usage_stats_by_day_latest.md"
            html_out = base / "delivery_reports" / "agy_bridge_analytics_latest.html"

            u_json.write_text(json.dumps(_sample_usage_json("2026-12-02T10:16:22+08:00")), encoding="utf-8")
            u_md.write_text(
                _sample_by_day_md(
                    [
                        ("2026-12-01", 500, 15, 3.0, 20, 210.0, 95000000, 10000000, 800000, 90.48, 28.50),
                        ("2026-12-02", 500, 10, 2.0, 20, 190.0, 85000000, 10000000, 700000, 89.47, 26.25),
                    ]
                ),
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
                analytics.record_event(
                    bridge_root,
                    event_type="relay",
                    task_id="task_x1",
                    task_type="research",
                    repo_name="/home/dev/workspace/sample-project",
                    channel="local-llm",
                    web_model="Qwen3.5-4B",
                    raw_input_tokens_est=12000,
                    condensed_result_tokens_est=1200,
                    latency_s=1.1,
                    note="owner@example.invalid /tmp/leak",
                )

            res = analytics.refresh_analytics_outputs(
                t_dir,
                days=14,
                html_out_path=html_out,
                usage_json_path=u_json,
                usage_by_day_md_path=u_md,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["comparison_status"], "baseline_only")

            for artifact in (
                t_dir / "latest_report.json",
                t_dir / "latest_report.md",
                t_dir / "x_publish_draft.md",
                html_out,
            ):
                self.assertTrue(artifact.is_file(), f"Missing {artifact}")
                content = artifact.read_text(encoding="utf-8")
                self.assertIsNone(_EMOJI_CHECK_RE.search(content), f"Emoji in {artifact.name}")
                self.assertIsNone(_EMAIL_CHECK_RE.search(content), f"Email in {artifact.name}")
                self.assertIsNone(_HOST_PATH_CHECK_RE.search(content), f"Host path in {artifact.name}")

            x_text = (t_dir / "x_publish_draft.md").read_text(encoding="utf-8")
            self.assertIn("HONEST STATUS BANNER", x_text)
            self.assertIn("中文版 Thread", x_text)
            self.assertIn("English Thread", x_text)

            html_text = html_out.read_text(encoding="utf-8")
            self.assertIn("<svg", html_text)
            self.assertIn("viewBox=", html_text)
            self.assertNotIn("http://", html_text)
            self.assertNotIn("https://", html_text)
            self.assertNotIn("<script", html_text)

    def test_html_dashboard_cache_hit_delta_uses_pp_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            t_dir = base / "telemetry"
            u_json = base / "usage_stats_latest.json"
            u_md = base / "usage_stats_by_day_latest.md"
            u_json.write_text(json.dumps(_sample_usage_json("2026-12-02T10:16:22+08:00")), encoding="utf-8")
            u_md.write_text(
                _sample_by_day_md(
                    [
                        ("2026-12-01", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                        ("2026-12-02", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                    ]
                ),
                encoding="utf-8",
            )
            analytics.freeze_baseline(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md, force=True)
            u_md.write_text(
                _sample_by_day_md(
                    [
                        ("2026-12-01", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                        ("2026-12-02", 1000, 30, 3.0, 10, 200.0, 180000000, 20000000, 1000000, 90.0, 60.0),
                        ("2026-12-03", 1000, 10, 1.0, 5, 100.0, 95000000, 5000000, 500000, 95.0, 30.0),
                    ]
                ),
                encoding="utf-8",
            )
            rep = analytics.build_analytics_report(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md)
            self.assertAlmostEqual(rep["before_after"]["deltas"]["cache_hit_rate_delta_pct_pts"], 5.0, places=2)
            html_out = analytics.render_html_dashboard(rep)
            self.assertIn("+5.00pp", html_out)
            self.assertNotIn(">+5.00%<", html_out)

    def test_systemd_unit_templates_present_and_valid(self) -> None:
        systemd_dir = Path(_THIS_DIR) / "systemd"
        tel_svc = (systemd_dir / "agy-bridge-telemetry.service").read_text(encoding="utf-8")
        tel_tmr = (systemd_dir / "agy-bridge-telemetry.timer").read_text(encoding="utf-8")
        watch_svc = (systemd_dir / "agy-bridge-watch.service").read_text(encoding="utf-8")

        self.assertIn("Type=oneshot", tel_svc)
        self.assertIn("ExecStart=%h/.local/bin/agy-bridge analytics --refresh", tel_svc)
        self.assertIn("OnCalendar=*:0/30", tel_tmr)
        self.assertIn("Persistent=true", tel_tmr)
        self.assertIn("ExecStart=%h/.local/bin/agy-bridge watch --interval 60", watch_svc)
        for content in (tel_svc, tel_tmr, watch_svc):
            self.assertNotIn("/home/", content)


class TestGuardFunnelAndReadiness(unittest.TestCase):
    def test_wave15a_session_alias_precedence(self) -> None:
        row = {"session_hash": "session", "session_key": "key",
               "conversation_hash": "conversation", "root_session_hash": "root"}
        for alias in tuple(row):
            self.assertEqual(analytics._wave15a_ref(row)["session_hash"], row[alias])
            del row[alias]
        self.assertEqual(analytics._wave15a_ref(row)["session_hash"], "")

    @staticmethod
    def _write_jsonl(path: Path, records: list) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        for rec in records:
            if isinstance(rec, str):
                lines.append(rec)
            else:
                lines.append(json.dumps(rec, ensure_ascii=False, separators=(",", ":")))
        path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")

    @staticmethod
    def _v2_decision(
        *,
        event_id: str,
        decision_id: str,
        day: str,
        ts: str = "",
        mode: str = "shadow",
        policy_version: str = "2.3.1-p0",
        workspace_hash: str = "ws_abc123456",
        candidate: bool = True,
        eligible: bool = True,
        unknown_width: bool = False,
        action: str = "none",
        reason: str = "sliced_within_budget",
        synthetic: bool = False,
    ) -> dict:
        ts_val = ts or f"{day}T12:00:00Z"
        return {
            "schema_version": 2,
            "event_id": event_id,
            "ts": ts_val,
            "ts_utc": ts_val,
            "date_local": day,
            "event": "guard_decision",
            "workspace_hash": workspace_hash,
            "episode_id": 1,
            "mode": mode,
            "synthetic": synthetic,
            "guard_version": "2.3.1",
            "policy_version": policy_version,
            "decision_id": decision_id,
            "candidate": candidate,
            "eligible": eligible,
            "unknown_width": unknown_width,
            "action": action,
            "reason": reason,
        }

    @staticmethod
    def _v2_obs(
        *,
        event_id: str,
        event: str,
        day: str,
        ts: str = "",
        decision_id: str = "",
        episode_id: int = None,
        audit_id: str = "",
        result: str = "",
        mode: str = "shadow",
        policy_version: str = "2.3.1-p0",
        workspace_hash: str = "ws_abc123456",
        synthetic: bool = False,
    ) -> dict:
        ts_val = ts or f"{day}T12:00:00Z"
        rec = {
            "schema_version": 2,
            "event_id": event_id,
            "ts": ts_val,
            "ts_utc": ts_val,
            "date_local": day,
            "event": event,
            "workspace_hash": workspace_hash,
            "episode_id": episode_id,
            "mode": mode,
            "synthetic": synthetic,
            "guard_version": "2.3.1",
            "policy_version": policy_version,
        }
        if decision_id:
            rec["decision_id"] = decision_id
        if audit_id:
            rec["audit_id"] = audit_id
        if result:
            rec["result"] = result
            rec["status"] = result
        return rec

    def test_resolve_canonical_bridge_root_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cli_dir = base / "cli_root"
            env_canon = base / "canon_root"
            env_alias = base / "alias_root"

            with mock.patch.dict(
                os.environ,
                {
                    "AGY_GEMINI_BRIDGE_ROOT": str(env_canon),
                    "AGY_BRIDGE_ROOT": str(env_alias),
                },
                clear=False,
            ):
                os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
                self.assertEqual(analytics.resolve_canonical_bridge_root(cli_dir), cli_dir.resolve())
                self.assertEqual(analytics.resolve_canonical_bridge_root(None), env_canon.resolve())
                self.assertEqual(
                    analytics.resolve_telemetry_dir(analytics.resolve_canonical_bridge_root()),
                    env_canon.resolve().parent / "telemetry",
                )

            with mock.patch.dict(os.environ, {"AGY_BRIDGE_ROOT": str(env_alias)}, clear=False):
                os.environ.pop("AGY_GEMINI_BRIDGE_ROOT", None)
                self.assertEqual(analytics.resolve_canonical_bridge_root(), env_alias.resolve())

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_GEMINI_BRIDGE_ROOT", None)
                os.environ.pop("AGY_BRIDGE_ROOT", None)
                self.assertEqual(
                    analytics.resolve_canonical_bridge_root(),
                    analytics.DEFAULT_BRIDGE_ROOT.expanduser().resolve(),
                )

    def test_legacy_events_zero_eligible_and_null_rates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "telemetry"
            legacy_recs = [
                {
                    "schema_version": "1.0.0",
                    "ts_utc": "2026-12-02T10:00:00Z",
                    "date_local": "2026-12-02",
                    "event_type": "pre_tool_use",
                    "mode": "shadow",
                    "decision": "would_deny",
                    "synthetic": False,
                },
                {
                    "schema_version": 2,
                    "ts": "2026-12-02T10:05:00Z",
                    "date_local": "2026-12-02",
                    "event": "guard_decision",
                    # missing event_id and decision_id -> treated as legacy/contract-invalid
                    "eligible": True,
                    "candidate": True,
                },
            ]
            self._write_jsonl(t_dir / "guard_funnel.jsonl", legacy_recs)
            gf = analytics.summarize_guard_funnel(t_dir, days=14)
            self.assertEqual(gf["ingestion"]["legacy_events"], 2)
            self.assertEqual(gf["decisions"]["eligible"], 0)
            self.assertEqual(gf["decisions"]["candidate"], 0)
            self.assertEqual(gf["decisions"]["would_deny"], 0)
            for rate_key in ("would_deny_rate", "deny_rate", "unknown_width_rate", "nudge_rate"):
                self.assertIsNone(gf["conversion"][rate_key])
            self.assertIsNone(gf["bridge"]["collection_rate"])
            self.assertIsNone(gf["stop_audit"]["uncollected_rate"])
            self.assertEqual(gf["readiness"]["status"], "INSUFFICIENT_DATA")
            # JSON serialization must produce null, never 0% or 100%
            dumped = json.dumps(gf)
            self.assertIn('"would_deny_rate": null', dumped)

    def test_decision_id_dedup_and_orphan_observation_no_fabricated_eligible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "telemetry"
            day = "2026-12-02"
            records = [
                self._v2_decision(
                    event_id="e1",
                    decision_id="dec_shared",
                    day=day,
                    candidate=True,
                    eligible=True,
                    action="would_deny",
                    reason="large_file_budget_reached",
                ),
                self._v2_obs(
                    event_id="e2",
                    event="would_deny",
                    day=day,
                    decision_id="dec_shared",
                ),
                self._v2_obs(
                    event_id="e3",
                    event="would_deny",
                    day=day,
                    decision_id="dec_shared",
                ),
                self._v2_decision(
                    event_id="e4",
                    decision_id="dec_ineligible",
                    day=day,
                    candidate=True,
                    eligible=False,
                    action="none",
                    reason="bridge_in_progress",
                ),
            ]
            self._write_jsonl(t_dir / "guard_funnel.jsonl", records)
            gf = analytics.summarize_guard_funnel(t_dir, days=14)
            self.assertEqual(gf["observations"]["would_deny"]["events"], 2)
            self.assertEqual(gf["observations"]["would_deny"]["distinct_decision_id"], 1)
            self.assertEqual(gf["decisions"]["candidate"], 2)
            self.assertEqual(gf["decisions"]["eligible"], 1)
            self.assertEqual(gf["decisions"]["would_deny"], 1)
            self.assertEqual(gf["decisions"]["ineligible_by_reason"]["bridge_in_progress"], 1)
            self.assertAlmostEqual(gf["conversion"]["would_deny_rate"], 1.0, places=6)

            # Separate dir: observation events ONLY (no guard_decision) -> eligible must stay 0!
            t_dir_orphan = Path(td) / "telemetry_orphan"
            self._write_jsonl(
                t_dir_orphan / "guard_funnel.jsonl",
                [self._v2_obs(event_id="eo1", event="would_deny", day=day, decision_id="dec_only_obs")],
            )
            gf_orphan = analytics.summarize_guard_funnel(t_dir_orphan, days=14)
            self.assertEqual(gf_orphan["decisions"]["eligible"], 0)
            self.assertEqual(gf_orphan["decisions"]["would_deny"], 1)
            self.assertIsNone(gf_orphan["conversion"]["would_deny_rate"])

    def test_cross_archive_event_id_dedup_and_rotation_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "telemetry"
            # Populate .5, .4, .3, .2, .1, active within only 6 days (< 14d window), with duplicate event_ids
            dup_ev = self._v2_decision(
                event_id="dup_evt_1",
                decision_id="dec_1",
                day="2026-11-27",
                action="would_deny",
                reason="large_file_budget_reached",
            )
            self._write_jsonl(t_dir / "guard_funnel.jsonl.5", [dup_ev])
            self._write_jsonl(
                t_dir / "guard_funnel.jsonl.4",
                [self._v2_decision(event_id="evt_4a", decision_id="dec_4a", day="2026-11-28")],
            )
            self._write_jsonl(
                t_dir / "guard_funnel.jsonl.3",
                [dup_ev],
            )
            self._write_jsonl(
                t_dir / "guard_funnel.jsonl.2",
                [
                    dup_ev,
                    self._v2_decision(event_id="evt_2", decision_id="dec_2", day="2026-11-29"),
                ],
            )
            self._write_jsonl(
                t_dir / "guard_funnel.jsonl.1",
                [self._v2_decision(event_id="evt_3", decision_id="dec_3", day="2026-11-30")],
            )
            self._write_jsonl(
                t_dir / "guard_funnel.jsonl",
                [
                    dup_ev,
                    self._v2_decision(event_id="evt_4", decision_id="dec_4", day="2026-12-02"),
                ],
            )

            gf = analytics.summarize_guard_funnel(t_dir, days=14)
            ing = gf["ingestion"]
            self.assertEqual(ing["physical_lines"], 8)
            self.assertEqual(ing["parsed_events"], 8)
            self.assertEqual(ing["duplicate_event_ids"], 3)
            self.assertEqual(ing["unique_events"], 5)
            self.assertEqual(gf["decisions"]["eligible"], 5)
            self.assertTrue(ing["window_incomplete_due_to_rotation"])
            self.assertEqual(gf["readiness"]["status"], "INSUFFICIENT_DATA")
            self.assertIn("rotation_window_complete", gf["readiness"]["failed_checks"])

    def test_synthetic_exclusion_inclusion_and_partial_tail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "telemetry"
            real_ev = self._v2_decision(event_id="real_1", decision_id="d_real", day="2026-12-02")
            synth_ev = self._v2_decision(
                event_id="synth_1",
                decision_id="d_synth",
                day="2026-12-02",
                action="would_deny",
                synthetic=True,
            )
            raw_content = (
                json.dumps(real_ev)
                + "\n"
                + json.dumps(synth_ev)
                + "\n"
                + '{"schema_version":2,"event":"guard_'  # partial tail without newline
            )
            t_dir.mkdir(parents=True, exist_ok=True)
            (t_dir / "guard_funnel.jsonl").write_text(raw_content, encoding="utf-8")

            gf_excl = analytics.summarize_guard_funnel(t_dir, days=14, include_synthetic=False)
            self.assertTrue(gf_excl["ingestion"]["partial_tail"])
            self.assertEqual(gf_excl["ingestion"]["malformed_lines"], 0)
            self.assertEqual(gf_excl["ingestion"]["synthetic_excluded"], 1)
            self.assertFalse(gf_excl["ingestion"]["synthetic_included"])
            self.assertEqual(gf_excl["decisions"]["eligible"], 1)
            self.assertEqual(gf_excl["decisions"]["would_deny"], 0)

            gf_incl = analytics.summarize_guard_funnel(t_dir, days=14, include_synthetic=True)
            self.assertTrue(gf_incl["ingestion"]["synthetic_included"])
            self.assertTrue(gf_incl["synthetic_included"])
            self.assertEqual(gf_incl["ingestion"]["synthetic_excluded"], 0)
            self.assertEqual(gf_incl["decisions"]["eligible"], 2)
            self.assertEqual(gf_incl["decisions"]["would_deny"], 1)

    def test_bridge_maturation_and_stop_audit_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "telemetry"
            now = datetime.now(timezone.utc)
            day = now.strftime("%Y-%m-%d")
            recent_ts = (now - timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
            old_ts = (now - timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%SZ")
            records = [
                # Episode 1: started 30s ago, not collected -> NOT matured
                self._v2_obs(event_id="b1", event="bridge_started", day=day, ts=recent_ts, episode_id=1),
                # Episode 2: started 300s ago, collected -> matured & collected
                self._v2_obs(event_id="b2", event="bridge_started", day=day, ts=old_ts, episode_id=2),
                self._v2_obs(event_id="b3", event="bridge_collected", day=day, ts=recent_ts, episode_id=2),
                # Episode 3: started 300s ago, uncollected -> matured & uncollected
                self._v2_obs(event_id="b4", event="bridge_started", day=day, ts=old_ts, episode_id=3),
                # Stop audits: duplicate audit_id + not_applicable ignored
                self._v2_obs(
                    event_id="s1",
                    event="stop_audit",
                    day=day,
                    ts=old_ts,
                    audit_id="aud_1",
                    result="collected",
                ),
                self._v2_obs(
                    event_id="s2",
                    event="stop_audit",
                    day=day,
                    ts=old_ts,
                    audit_id="aud_2",
                    result="pack_or_relay_uncollected",
                ),
                self._v2_obs(
                    event_id="s3",
                    event="stop_audit",
                    day=day,
                    ts=old_ts,
                    audit_id="aud_2",
                    result="pack_or_relay_uncollected",
                ),
                self._v2_obs(
                    event_id="s4",
                    event="stop_audit",
                    day=day,
                    ts=old_ts,
                    audit_id="aud_3",
                    result="not_applicable",
                ),
            ]
            self._write_jsonl(t_dir / "guard_funnel.jsonl", records)
            gf = analytics.summarize_guard_funnel(t_dir, days=14)
            self.assertEqual(gf["bridge"]["started_episodes"], 3)
            self.assertEqual(gf["bridge"]["matured_started_episodes"], 2)
            self.assertEqual(gf["bridge"]["collected_episodes"], 1)
            self.assertAlmostEqual(gf["bridge"]["collection_rate"], 0.5, places=6)

            self.assertEqual(gf["stop_audit"]["applicable_audits"], 2)
            self.assertEqual(gf["stop_audit"]["pack_or_relay_uncollected"], 1)
            self.assertEqual(gf["stop_audit"]["not_applicable_audits"], 1)
            self.assertAlmostEqual(gf["stop_audit"]["uncollected_rate"], 0.5, places=6)

    def test_ready_for_review_thresholds_and_render_xss_escape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            t_dir = base / "telemetry"
            end_d = datetime(2026, 12, 2, tzinfo=timezone.utc).date()
            start_d = end_d - timedelta(days=13)  # 14 inclusive days: Nov 19 .. Dec 2

            records = []
            # 105 eligible decisions across 14-day span (>= 7 active days), 32 would_deny, 1 unknown_width (<=1%)
            for i in range(105):
                day_str = (start_d + timedelta(days=(i % 14))).strftime("%Y-%m-%d")
                is_wd = i < 32
                is_uw = i == 104
                did = f"dec_{i}"
                records.append(
                    self._v2_decision(
                        event_id=f"gd_{i}",
                        decision_id=did,
                        day=day_str,
                        candidate=True,
                        eligible=True,
                        unknown_width=is_uw,
                        action="would_deny" if is_wd else "none",
                        reason="large_file_budget_reached" if is_wd else "sliced_within_budget",
                    )
                )
                if is_wd:
                    records.append(
                        self._v2_obs(
                            event_id=f"wd_{i}",
                            event="would_deny",
                            day=day_str,
                            decision_id=did,
                        )
                    )

            # 30 matured episodes all collected (100% >= 98%)
            for ep in range(30):
                day_str = (start_d + timedelta(days=(ep % 14))).strftime("%Y-%m-%d")
                records.append(
                    self._v2_obs(event_id=f"bs_{ep}", event="bridge_started", day=day_str, episode_id=ep)
                )
                records.append(
                    self._v2_obs(event_id=f"bc_{ep}", event="bridge_collected", day=day_str, episode_id=ep)
                )

            # 30 applicable stop audits, 0 uncollected (0% <= 2%)
            for sa in range(30):
                day_str = (start_d + timedelta(days=(sa % 14))).strftime("%Y-%m-%d")
                records.append(
                    self._v2_obs(
                        event_id=f"sa_{sa}",
                        event="stop_audit",
                        day=day_str,
                        audit_id=f"aud_{sa}",
                        result="collected",
                    )
                )

            self._write_jsonl(t_dir / "guard_funnel.jsonl", records)
            gf = analytics.summarize_guard_funnel(t_dir, days=14)
            rd = gf["readiness"]
            self.assertEqual(rd["status"], "READY_FOR_REVIEW")
            self.assertTrue(rd["human_review_required"])
            self.assertFalse(rd["auto_enforce_allowed"])
            self.assertEqual(rd["failed_checks"], [])
            self.assertEqual(gf["decisions"]["would_deny"], 32)
            self.assertAlmostEqual(gf["conversion"]["unknown_width_rate"], 1 / 105, places=6)

            # Verify build_analytics_report single source of truth + Markdown/HTML rendering
            u_json = base / "usage_stats_latest.json"
            u_md = base / "usage_stats_by_day_latest.md"
            u_json.write_text(json.dumps(_sample_usage_json("2026-12-02T10:16:22+08:00")), encoding="utf-8")
            u_md.write_text(
                _sample_by_day_md(
                    [("2026-12-02", 1000, 20, 2.0, 10, 200.0, 180000000, 20000000, 1500000, 90.0, 54.75)]
                ),
                encoding="utf-8",
            )
            rep = analytics.build_analytics_report(t_dir, days=14, usage_json_path=u_json, usage_by_day_md_path=u_md)
            self.assertEqual(rep["guard_funnel"]["readiness"]["status"], "READY_FOR_REVIEW")
            self.assertEqual(rep["guard_funnel"]["decisions"], gf["decisions"])

            md_text = analytics.render_markdown(rep)
            self.assertIn("Guard Funnel & Readiness", md_text)
            self.assertIn("READY_FOR_REVIEW", md_text)
            self.assertIn("N/A", md_text)  # zero-denom or missing fields rendered safely as N/A

            html_text = analytics.render_html_dashboard(rep)
            self.assertIn("Guard Funnel &amp; Readiness", html_text)
            self.assertIn("READY_FOR_REVIEW", html_text)
            self.assertNotIn("<script", html_text)

            # XSS escaping test in HTML dashboard
            xss_rep = dict(rep)
            xss_gf = json.loads(json.dumps(rep["guard_funnel"]))
            xss_gf["readiness"]["policy_version"] = '<script>alert("xss")</script>'
            xss_gf["decisions"]["by_mode"] = {
                '<img src=x onerror=alert(1)>': {
                    "candidate": 1,
                    "eligible": 1,
                    "unknown_width": 0,
                    "nudge": 0,
                    "would_deny": 0,
                    "deny": 0,
                }
            }
            xss_rep["guard_funnel"] = xss_gf
            xss_html = analytics.render_html_dashboard(xss_rep)
            self.assertNotIn("<script", xss_html)
            self.assertNotIn("<img src=x", xss_html)
            self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", xss_html)
            self.assertIn("&lt;img src=x onerror=alert(1)&gt;", xss_html)

            # Adding a newer policy_version with insufficient data must drop readiness back to INSUFFICIENT_DATA
            records.append(
                self._v2_decision(
                    event_id="gd_new_pv",
                    decision_id="dec_new_pv",
                    day="2026-12-02",
                    policy_version="2.4.0-p0",
                )
            )
            self._write_jsonl(t_dir / "guard_funnel.jsonl", records)
            gf_new_pv = analytics.summarize_guard_funnel(t_dir, days=14)
            self.assertEqual(gf_new_pv["readiness"]["policy_version"], "2.4.0-p0")
            self.assertEqual(gf_new_pv["readiness"]["status"], "INSUFFICIENT_DATA")

    def test_stop_audit_background_in_flight_and_hybrid_mode_funnel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "telemetry"
            now = datetime.now(timezone.utc)
            day = now.strftime("%Y-%m-%d")
            ts = (now - timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1. background_in_flight excluded from applicable_audits & uncollected_rate
            records = [
                self._v2_decision(
                    event_id="hy_1",
                    decision_id="d_hy_1",
                    day=day,
                    ts=ts,
                    mode="hybrid",
                    candidate=True,
                    eligible=True,
                    action="nudge",
                    reason="everyday_intent_prompt",
                ),
                self._v2_decision(
                    event_id="hy_2",
                    decision_id="d_hy_2",
                    day=day,
                    ts=ts,
                    mode="hybrid",
                    candidate=True,
                    eligible=True,
                    action="deny",
                    reason="large_file_budget_reached",
                ),
                self._v2_obs(
                    event_id="sa_c1",
                    event="stop_audit",
                    day=day,
                    ts=ts,
                    mode="hybrid",
                    audit_id="aud_c1",
                    result="collected",
                ),
                self._v2_obs(
                    event_id="sa_bg1",
                    event="stop_audit",
                    day=day,
                    ts=ts,
                    mode="hybrid",
                    audit_id="aud_bg1",
                    result="background_in_flight",
                ),
                self._v2_obs(
                    event_id="sa_bg2",
                    event="stop_audit",
                    day=day,
                    ts=ts,
                    mode="hybrid",
                    audit_id="aud_bg2",
                    result="background_in_flight",
                ),
                self._v2_obs(
                    event_id="sa_na1",
                    event="stop_audit",
                    day=day,
                    ts=ts,
                    mode="hybrid",
                    audit_id="aud_na1",
                    result="not_applicable",
                ),
            ]
            self._write_jsonl(t_dir / "guard_funnel.jsonl", records)
            gf = analytics.summarize_guard_funnel(t_dir, days=14)
            self.assertEqual(gf["stop_audit"]["applicable_audits"], 1)
            self.assertEqual(gf["stop_audit"]["pack_or_relay_uncollected"], 0)
            self.assertEqual(gf["stop_audit"]["background_in_flight_audits"], 2)
            self.assertEqual(gf["stop_audit"]["not_applicable_audits"], 1)
            self.assertAlmostEqual(gf["stop_audit"]["uncollected_rate"], 0.0, places=6)

            hy_mode = gf["decisions"]["by_mode"]["hybrid"]
            self.assertEqual(hy_mode["candidate"], 2)
            self.assertEqual(hy_mode["eligible"], 2)
            self.assertEqual(hy_mode["nudge"], 1)
            self.assertEqual(hy_mode["deny"], 1)
            self.assertEqual(gf["decisions"]["deny"], 1)
            self.assertEqual(gf["decisions"]["nudge"], 1)

            # 2. Only background_in_flight stop audits -> uncollected_rate is None
            t_dir_only = Path(td) / "telemetry_only_bg"
            self._write_jsonl(
                t_dir_only / "guard_funnel.jsonl",
                [
                    self._v2_obs(
                        event_id="sa_only_1",
                        event="stop_audit",
                        day=day,
                        ts=ts,
                        mode="hybrid",
                        audit_id="aud_only_1",
                        result="background_in_flight",
                    ),
                ],
            )
            gf_only = analytics.summarize_guard_funnel(t_dir_only, days=14)
            self.assertEqual(gf_only["stop_audit"]["applicable_audits"], 0)
            self.assertEqual(gf_only["stop_audit"]["pack_or_relay_uncollected"], 0)
            self.assertEqual(gf_only["stop_audit"]["background_in_flight_audits"], 1)
            self.assertIsNone(gf_only["stop_audit"]["uncollected_rate"])

    def test_trigger_reason_role_skip_reasons_and_bridge_run_conversion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "telemetry"
            t_dir.mkdir(parents=True, exist_ok=True)
            records = [
                # 1. Heavy repo-planning nudge (4 Neon), skipped bg due to existing_chrome_policy, converted via bridge_run
                {
                    "schema_version": 2,
                    "event_id": "gd_heavy_1",
                    "decision_id": "dec_heavy_1",
                    "trigger_id": "trig_heavy_1",
                    "ts": "2026-12-02T01:00:00Z",
                    "date_local": "2026-12-02",
                    "event": "guard_decision",
                    "mode": "advisory",
                    "policy_version": "2.7.0-autopilot",
                    "candidate": True,
                    "eligible": True,
                    "unknown_width": False,
                    "action": "nudge",
                    "reason": "heavy_intent_prompt",
                    "intent_tier": "heavy",
                    "intent_score": 5,
                    "recommended_model": "4 Neon",
                    "recommended_thinking": "XHigh",
                    "bg_skip_reason": "existing_chrome_policy",
                    "episode_id": 1,
                    "workspace_hash": "ws1",
                },
                # 2. Everyday nudge (4 Carbon), skipped bg due to local_repo_context, NOT converted
                {
                    "schema_version": 2,
                    "event_id": "gd_ev_1",
                    "decision_id": "dec_ev_1",
                    "ts": "2026-12-02T02:00:00Z",
                    "date_local": "2026-12-02",
                    "event": "guard_decision",
                    "mode": "advisory",
                    "policy_version": "2.7.0-autopilot",
                    "candidate": True,
                    "eligible": True,
                    "unknown_width": False,
                    "action": "nudge",
                    "reason": "everyday_intent_prompt",
                    "intent_tier": "everyday",
                    "intent_score": 2,
                    "recommended_model": "4 Carbon",
                    "bg_skip_reason": "local_repo_context",
                    "episode_id": 2,
                    "workspace_hash": "ws1",
                },
                # 3. Read-budget would_deny (4 Neon), NOT converted
                {
                    "schema_version": 2,
                    "event_id": "gd_rb_1",
                    "decision_id": "dec_rb_1",
                    "ts": "2026-12-02T03:00:00Z",
                    "date_local": "2026-12-02",
                    "event": "guard_decision",
                    "mode": "advisory",
                    "policy_version": "2.7.0-autopilot",
                    "candidate": True,
                    "eligible": True,
                    "unknown_width": False,
                    "action": "would_deny",
                    "reason": "large_file_budget_reached",
                    "recommended_model": "4 Neon",
                    "episode_id": 3,
                    "workspace_hash": "ws1",
                },
                # 4. Near-miss prompt (score=2 < 3)
                {
                    "schema_version": 2,
                    "event_id": "gd_nm_1",
                    "decision_id": "dec_nm_1",
                    "ts": "2026-12-02T04:00:00Z",
                    "date_local": "2026-12-02",
                    "event": "guard_decision",
                    "mode": "advisory",
                    "policy_version": "2.7.0-autopilot",
                    "candidate": False,
                    "eligible": False,
                    "unknown_width": False,
                    "action": "none",
                    "reason": "below_threshold",
                    "intent_score": 2,
                    "episode_id": 4,
                    "workspace_hash": "ws1",
                },
                # 5. Trivial score-0 prompt (must NOT count in near_miss)
                {
                    "schema_version": 2,
                    "event_id": "gd_triv_1",
                    "decision_id": "dec_triv_1",
                    "ts": "2026-12-02T04:30:00Z",
                    "date_local": "2026-12-02",
                    "event": "guard_decision",
                    "mode": "advisory",
                    "policy_version": "2.7.0-autopilot",
                    "candidate": False,
                    "eligible": False,
                    "unknown_width": False,
                    "action": "none",
                    "reason": "below_threshold",
                    "intent_score": 0,
                    "episode_id": 5,
                    "workspace_hash": "ws1",
                },
                # 6. Correlated bridge_run start -> complete for dec_heavy_1 (must NOT double-count 4 Neon)
                {
                    "schema_version": 2,
                    "event_id": "br_1_start",
                    "ts": "2026-12-02T01:01:00Z",
                    "date_local": "2026-12-02",
                    "event": "bridge_run",
                    "status": "start",
                    "role": "4 Neon",
                    "trigger_id": "trig_heavy_1",
                    "decision_id": "dec_heavy_1",
                    "last_decision_id": "dec_heavy_1",
                },
                {
                    "schema_version": 2,
                    "event_id": "br_1_done",
                    "ts": "2026-12-02T01:02:00Z",
                    "date_local": "2026-12-02",
                    "event": "bridge_run",
                    "status": "complete",
                    "role": "4 Neon",
                    "task_id": "task_heavy_1",
                    "trigger_id": "trig_heavy_1",
                    "decision_id": "dec_heavy_1",
                    "last_decision_id": "dec_heavy_1",
                },
                # 7. Unlinked bridge_run for 4 Hydrogen (partial) -> adds 1 to by_role["4 Hydrogen"]
                {
                    "schema_version": 2,
                    "event_id": "br_2_partial",
                    "ts": "2026-12-02T05:00:00Z",
                    "date_local": "2026-12-02",
                    "event": "bridge_run",
                    "status": "partial",
                    "role": "4 Hydrogen",
                    "task_id": "task_hydro_2",
                },
            ]
            self._write_jsonl(t_dir / "guard_funnel.jsonl", records)

            gf = analytics.summarize_guard_funnel(t_dir, days=14)
            self.assertEqual(
                gf["by_reason"],
                {"read-budget": 1, "heavy": 1, "everyday": 1, "near_miss": 1},
            )
            self.assertEqual(
                gf["by_role"],
                {"4 Neon": 2, "4 Hydrogen": 1, "4 Carbon": 1},
            )
            self.assertEqual(
                gf["bg_skip_reasons"],
                {"existing_chrome_policy": 1, "local_repo_context": 1},
            )
            self.assertEqual(gf["bridge_runs"]["total_runs"], 2)
            self.assertEqual(gf["bridge_runs"]["by_status"], {"complete": 1, "partial": 1})
            self.assertEqual(gf["bridge_runs"]["nudges_total"], 3)
            self.assertEqual(gf["bridge_runs"]["converted_nudges"], 1)
            self.assertEqual(gf["conversion_rate_pct"], 33.3)

            cu = analytics.compute_usage_report(Path(td), days=14)
            self.assertEqual(cu["by_reason"], gf["by_reason"])
            self.assertEqual(cu["by_role"], gf["by_role"])
            self.assertEqual(cu["bg_skip_reasons"], gf["bg_skip_reasons"])
            self.assertEqual(cu["conversion_rate_pct"], 33.3)

            u_json = Path(td) / "usage.json"
            u_md = Path(td) / "by_day.md"
            u_json.write_text(json.dumps(_sample_usage_json()), encoding="utf-8")
            u_md.write_text(
                _sample_by_day_md([("2026-12-01", 10, 0, 0.0, 1, 20.0, 100000, 10000, 2000, 90.0, 1.0)]),
                encoding="utf-8",
            )
            full_rep = analytics.build_analytics_report(t_dir, days=14, usage_json_path=u_json, usage_by_day_md_path=u_md)
            self.assertEqual(full_rep["trigger_observability"]["by_reason"], gf["by_reason"])
            md = analytics.render_markdown(full_rep)
            self.assertIn("Nudge -> bridge_run Conversion", md)
            self.assertIn("33.3%", md)
            self.assertIn("existing_chrome_policy=1", md)
            self.assertIn("4 Neon=2", md)


class TestPureTokensAndMismatchTelemetry(unittest.TestCase):
    def test_paired_bytes_tokens_mismatch_flag_and_pure_tokens_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            bridge_root = base / "bridge_work"
            t_dir = base / "telemetry"
            u_json = base / "usage.json"
            u_md = base / "by_day.md"
            today_str = analytics._local_today_str()
            u_json.write_text(json.dumps({"generated_at": f"{today_str}T10:00:00+08:00", "summary": {}}), encoding="utf-8")
            u_md.write_text(
                "| Date | Model | Steps | Mid / Cold | Avg/Step | CacheRead | Uncached | Output | Hit% | Cost |\n"
                "| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |\n"
                "| **2026-12-02** | **当日小计** | **1000** | **10 (1.0%) / 冷2** | **100.0K** | **90,000,000** | **10,000,000** | **1,000,000** | **90.00%** | **$10.00** |\n"
                f"| **{today_str}** | **当日小计** | **500** | **5 (1.0%) / 冷1** | **100.0K** | **45,000,000** | **5,000,000** | **500,000** | **90.00%** | **$5.00** |\n",
                encoding="utf-8",
            )
            analytics.freeze_baseline(t_dir, usage_json_path=u_json, usage_by_day_md_path=u_md, force=True)

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_BRIDGE_TELEMETRY_DIR", None)
                # 1) Legacy mismatched event: 101,732 bytes vs 438 tokens
                ev_bad = analytics.record_event(
                    bridge_root,
                    event_type="collect",
                    task_id="mismatch_101k",
                    task_type="research",
                    channel="ego-browser",
                    web_model="4 Neon",
                    raw_input_bytes=101732,
                    raw_input_tokens_est=438,
                    condensed_result_bytes=1200,
                    condensed_result_tokens_est=440,
                )
                self.assertTrue(ev_bad["telemetry_mismatch"])

                # 2) Valid paired event across stages: pack (consistent) + collect (zero/smaller)
                analytics.record_event(
                    bridge_root,
                    event_type="pack",
                    task_id="paired_bundle_1",
                    task_type="blind-audit",
                    channel="pack",
                    raw_input_bytes=101732,
                    raw_input_tokens_est=28258,
                    condensed_result_bytes=0,
                    condensed_result_tokens_est=0,
                    input_scope="bundle",
                    prompt_tokens_est=438,
                    bundle_tokens_est=27820,
                )
                analytics.record_event(
                    bridge_root,
                    event_type="collect",
                    task_id="paired_bundle_1",
                    task_type="blind-audit",
                    channel="ego-browser",
                    web_model="4 Neon",
                    raw_input_bytes=1500,
                    raw_input_tokens_est=438,
                    condensed_result_bytes=1200,
                    condensed_result_tokens_est=440,
                    input_scope="prompt_only",
                )

            rep = analytics.build_analytics_report(
                t_dir,
                days=14,
                complete_days_only=True,
                usage_json_path=u_json,
                usage_by_day_md_path=u_md,
            )
            self.assertEqual(rep["incomplete_days_excluded"], [today_str])
            self.assertEqual(rep["offload_summary"]["telemetry_mismatches"], 1)
            self.assertEqual(rep["offload_summary"]["unique_completed_tasks"], 2)
            # Total input tokens = 438 + 28258 = 28696 (consistent pack paired stage kept!)
            self.assertEqual(rep["offload_summary"]["raw_input_tokens_est"], 28696)
            self.assertIn("new_tokens_per_1k_steps", rep["before_after"]["pre_bridge_summary"])

            # Pure-Tokens defaults omit '$' unless show_cost=True
            md_pure = analytics.render_markdown(rep)
            self.assertNotIn("$", md_pure)
            self.assertIn("New Tokens / 1K Steps", md_pure)
            html_pure = analytics.render_html_dashboard(rep)
            self.assertNotIn("$", html_pure)
            md_cost = analytics.render_markdown(rep, show_cost=True)
            self.assertIn("$", md_cost)


class TestV2101FunnelReadinessLockAndSpeed(unittest.TestCase):
    def _v2_dec(
        self,
        *,
        event_id: str,
        decision_id: str,
        day: str,
        mode: str = "hybrid",
        action: str = "deny",
        reason: str = "large_file_budget_reached",
        policy_version: str = "2.10.1-autopilot",
        workspace_hash: str = "ws_v2101",
    ) -> dict:
        return {
            "schema_version": 2,
            "event_id": event_id,
            "decision_id": decision_id,
            "ts": f"{day}T10:00:00Z",
            "ts_utc": f"{day}T10:00:00Z",
            "date_local": day,
            "event": "guard_decision",
            "workspace_hash": workspace_hash,
            "mode": mode,
            "synthetic": False,
            "guard_version": "2.10.1",
            "policy_version": policy_version,
            "candidate": True,
            "eligible": True,
            "unknown_width": False,
            "action": action,
            "reason": reason,
        }

    def test_hybrid_deny_counted_in_readiness_and_cross_version_collection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "telemetry"
            t_dir.mkdir(parents=True, exist_ok=True)
            end_d = datetime(2026, 12, 5, tzinfo=timezone.utc).date()
            start_d = end_d - timedelta(days=13)
            records = []

            # 35 hybrid action="deny" + 65 allowed -> 100 eligible, 0 would_deny, 35 deny
            for i in range(100):
                day_str = (start_d + timedelta(days=(i % 14))).strftime("%Y-%m-%d")
                is_deny = i < 35
                records.append(
                    self._v2_dec(
                        event_id=f"hy_gd_{i}",
                        decision_id=f"hy_dec_{i}",
                        day=day_str,
                        mode="hybrid",
                        action="deny" if is_deny else "none",
                        reason="large_file_budget_reached" if is_deny else "sliced_within_budget",
                    )
                )

            # 30 episodes started under 2.10.1-autopilot:
            # - 15 collected via un-restarted mcp_server (versionless bridge_collected)
            # - 10 collected via older policy_version bridge_collected
            # - 5 collected via stop_audit(result="collected") on matching (workspace_hash, episode_id)
            for ep in range(30):
                day_str = (start_d + timedelta(days=(ep % 14))).strftime("%Y-%m-%d")
                records.append({
                    "schema_version": 2,
                    "event_id": f"bs_{ep}",
                    "ts": f"{day_str}T10:00:00Z",
                    "ts_utc": f"{day_str}T10:00:00Z",
                    "date_local": day_str,
                    "event": "bridge_started",
                    "workspace_hash": "ws_v2101",
                    "episode_id": ep + 1,
                    "mode": "hybrid",
                    "synthetic": False,
                    "policy_version": "2.10.1-autopilot",
                })
                if ep < 15:
                    records.append({
                        "schema_version": 2,
                        "event_id": f"bc_{ep}",
                        "ts": f"{day_str}T10:01:00Z",
                        "ts_utc": f"{day_str}T10:01:00Z",
                        "date_local": day_str,
                        "event": "bridge_collected",
                        "workspace_hash": "ws_v2101",
                        "episode_id": ep + 1,
                        "mode": "hybrid",
                        "synthetic": False,
                    })
                elif ep < 25:
                    records.append({
                        "schema_version": 2,
                        "event_id": f"bc_old_{ep}",
                        "ts": f"{day_str}T10:01:00Z",
                        "ts_utc": f"{day_str}T10:01:00Z",
                        "date_local": day_str,
                        "event": "bridge_collected",
                        "workspace_hash": "ws_v2101",
                        "episode_id": ep + 1,
                        "mode": "hybrid",
                        "synthetic": False,
                        "policy_version": "2.10.0-autopilot",
                    })
                else:
                    records.append({
                        "schema_version": 2,
                        "event_id": f"sa_ep_{ep}",
                        "ts": f"{day_str}T10:01:30Z",
                        "ts_utc": f"{day_str}T10:01:30Z",
                        "date_local": day_str,
                        "event": "stop_audit",
                        "workspace_hash": "ws_v2101",
                        "episode_id": ep + 1,
                        "audit_id": f"aud_ep_{ep}",
                        "result": "collected",
                        "mode": "hybrid",
                        "synthetic": False,
                        "policy_version": "2.10.1-autopilot",
                    })

            for sa in range(25):
                day_str = (start_d + timedelta(days=(sa % 14))).strftime("%Y-%m-%d")
                records.append({
                    "schema_version": 2,
                    "event_id": f"sa_extra_{sa}",
                    "ts": f"{day_str}T10:02:00Z",
                    "ts_utc": f"{day_str}T10:02:00Z",
                    "date_local": day_str,
                    "event": "stop_audit",
                    "workspace_hash": "ws_v2101",
                    "audit_id": f"aud_extra_{sa}",
                    "result": "collected",
                    "mode": "hybrid",
                    "synthetic": False,
                    "policy_version": "2.10.1-autopilot",
                })

            with open(t_dir / "guard_funnel.jsonl", "w", encoding="utf-8") as fh:
                for rec in records:
                    fh.write(json.dumps(rec) + "\n")

            gf = analytics.summarize_guard_funnel(t_dir, days=14)
            rd = gf["readiness"]
            self.assertEqual(rd["policy_version"], "2.10.1-autopilot")
            self.assertEqual(rd["status"], "READY_FOR_REVIEW")
            self.assertTrue(rd["checks"]["would_deny_decisions"]["passed"])
            self.assertEqual(rd["checks"]["would_deny_decisions"]["actual"], 35)
            self.assertTrue(rd["checks"]["bridge_collection_rate"]["passed"])
            self.assertAlmostEqual(rd["checks"]["bridge_collection_rate"]["actual"], 1.0, places=6)
            self.assertTrue(rd["advisory_readiness"]["checks"]["signal_hits_gte_5"]["passed"])
            self.assertEqual(rd["advisory_readiness"]["checks"]["signal_hits_gte_5"]["actual"], 35)
            self.assertEqual(gf["bridge"]["collected_episodes"], 30)

    def test_fast_prescreen_sanitizes_tainted_lines_and_skips_old_archives(self) -> None:
        sample_home = f"/{'home'}/alice"
        sample_users = f"/{'Users'}/bob"
        sample_emoji = chr(0x1F680)
        self.assertFalse(analytics._needs_line_sanitize('{"event":"guard_decision","mode":"hybrid"}'))
        self.assertTrue(analytics._needs_line_sanitize('{"note":"user@example.com"}'))
        self.assertTrue(analytics._needs_line_sanitize(f'{{"path":"{sample_home}/repo"}}'))
        self.assertTrue(analytics._needs_line_sanitize(f'{{"path":"{sample_users}/repo"}}'))
        self.assertTrue(analytics._needs_line_sanitize('{"path":"~/secret"}'))
        self.assertTrue(analytics._needs_line_sanitize(f'{{"note":"done {sample_emoji}"}}'))
        self.assertTrue(analytics._needs_line_sanitize('{"note":"escaped \\uD83D\\uDE80"}'))

        with tempfile.TemporaryDirectory() as td:
            t_dir = Path(td) / "telemetry"
            t_dir.mkdir(parents=True, exist_ok=True)
            # Archive .1 is strictly older than 1-day window around 2026-12-05
            old_rec = self._v2_dec(
                event_id="old_1",
                decision_id="old_d1",
                day="2026-11-20",
            )
            tainted_rec = self._v2_dec(
                event_id="new_1",
                decision_id="new_d1",
                day="2026-12-05",
            )
            tainted_rec["note"] = f"contact alice@example.com at {sample_home}/work {sample_emoji}"
            (t_dir / "guard_funnel.jsonl.1").write_text(json.dumps(old_rec) + "\n", encoding="utf-8")
            (t_dir / "guard_funnel.jsonl").write_text(
                json.dumps(tainted_rec, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

            events, meta = analytics._read_guard_funnel_files(t_dir, cutoff_date_str="2026-12-05")
            self.assertEqual(meta["skipped_older_archives"], ["guard_funnel.jsonl.1"])
            self.assertEqual(len(events), 1)
            self.assertNotIn("alice@example.com", events[0]["note"])
            self.assertNotIn(sample_home, events[0]["note"])
            self.assertNotIn(sample_emoji, events[0]["note"])
            self.assertIn("[REDACTED_EMAIL]", events[0]["note"])
            self.assertIn("[REDACTED_PATH]", events[0]["note"])

    def test_record_bridge_run_event_uses_funnel_lock_and_rotates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            b_root = base / "bridge_work"
            t_dir = base / "telemetry"
            with mock.patch.dict(
                os.environ,
                {"AGY_GUARD_FUNNEL_MAX_BYTES": "400", "AGY_GUARD_FUNNEL_MAX_ARCHIVES": "5"},
            ):
                for idx in range(18):
                    analytics.record_bridge_run_event(
                        b_root,
                        status="complete",
                        role="4 Hydrogen",
                        task_id=f"task_rot_{idx}",
                    )
            self.assertTrue((t_dir / ".guard_funnel.lock").is_file())
            self.assertTrue((t_dir / "guard_funnel.jsonl").is_file())
            self.assertTrue((t_dir / "guard_funnel.jsonl.1").is_file())
            self.assertFalse((t_dir / "guard_funnel.jsonl.6").exists())

    def test_legacy_jsonl_4x_ignored_and_reports_omit_4x_with_pricing_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            t_dir = base / "telemetry"
            t_dir.mkdir(parents=True, exist_ok=True)
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            u_json = base / "usage_stats_latest.json"
            u_md = base / "usage_stats_by_day_latest.md"
            u_json.write_text(json.dumps(_sample_usage_json(f"{today_str}T10:00:00+08:00")), encoding="utf-8")
            u_md.write_text(
                _sample_by_day_md(
                    [(today_str, 1000, 20, 2.0, 10, 200.0, 180000000, 20000000, 1500000, 90.0, 54.75)]
                ),
                encoding="utf-8",
            )

            legacy_events = [
                {
                    "schema_version": "1.0.0",
                    "ts_utc": f"{today_str}T09:00:00Z",
                    "date_local": today_str,
                    "event_type": "collect",
                    "task_id": "legacy_carbon_1",
                    "task_type": "research",
                    "channel": "browser-harness",
                    "web_model": "4 Carbon",
                    "raw_input_bytes": 40000,
                    "raw_input_tokens_est": 10000,
                    "condensed_result_bytes": 4000,
                    "condensed_result_tokens_est": 1000,
                    "compounded_tokens_saved_est": 36000,
                    "reuse_multiplier": 4.0,
                    "hydrogen_equiv_usd_4x": 9.99,
                    "neon_equiv_usd_4x": 19.99,
                    "latency_s": 5.0,
                    "status": "ok",
                    "synthetic": False,
                },
                {
                    "schema_version": "1.0.0",
                    "ts_utc": f"{today_str}T09:05:00Z",
                    "date_local": today_str,
                    "event_type": "collect",
                    "task_id": "legacy_local_1",
                    "task_type": "research",
                    "channel": "local-llm",
                    "web_model": "Qwen3.5-4B",
                    "raw_input_bytes": 8000,
                    "raw_input_tokens_est": 2000,
                    "condensed_result_bytes": 800,
                    "condensed_result_tokens_est": 200,
                    "compounded_tokens_saved_est": 7200,
                    "reuse_multiplier": 4.0,
                    "latency_s": 1.2,
                    "status": "ok",
                    "synthetic": False,
                },
            ]
            (t_dir / "offload_events.jsonl").write_text(
                "\n".join(json.dumps(e) for e in legacy_events) + "\n",
                encoding="utf-8",
            )

            pricing_override = base / "usage_pricing.json"
            pricing_override.write_text(
                json.dumps({"gemini-4-carbon": [4.0, 0.20, 20.0]}),
                encoding="utf-8",
            )
            loaded = analytics.load_pricing_rates(pricing_override)
            self.assertEqual(loaded["carbon"]["uncached_input"], 4.0)
            self.assertEqual(loaded["carbon"]["output"], 20.0)

            bad_pricing = base / "bad_pricing.json"
            bad_pricing.write_text("{not-json", encoding="utf-8")
            fallback_rates = analytics.load_pricing_rates(bad_pricing)
            self.assertEqual(fallback_rates["carbon"]["uncached_input"], 2.0)

            rep = analytics.build_analytics_report(
                t_dir,
                days=14,
                usage_json_path=u_json,
                usage_by_day_md_path=u_md,
            )
            off = rep["offload_summary"]
            self.assertEqual(off["unique_completed_tasks"], 2)
            self.assertEqual(off["direct_tokens_saved_est"], 10800)
            self.assertEqual(off["avg_input_per_task"], 6000.0)
            # 4 Carbon: 10000*2/1e6 + 1000*10/1e6 = 0.02 + 0.01 = 0.03; local-llm = 0.0
            self.assertAlmostEqual(off["api_equiv_cost_usd"], 0.03, places=4)
            self.assertAlmostEqual(off["by_channel"]["local-llm"]["api_equiv_cost_usd"], 0.0, places=4)

            serialized_rep = json.dumps(rep)
            for forbidden in ("compounded_tokens_saved_est", "reuse_multiplier", "_4x", "4x"):
                self.assertNotIn(forbidden, serialized_rep)

            for rendered in (
                analytics.render_markdown(rep, show_cost=False),
                analytics.render_markdown(rep, show_cost=True),
                analytics.render_x_thread(rep),
                analytics.render_html_dashboard(rep, show_cost=False),
                analytics.render_html_dashboard(rep, show_cost=True),
            ):
                self.assertNotIn("4x", rendered.lower())
                self.assertNotIn("compounded_tokens_saved_est", rendered)


if __name__ == "__main__":
    unittest.main()
