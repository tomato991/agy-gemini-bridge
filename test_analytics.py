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
            self.assertEqual(ev["compounded_tokens_saved_est"], 400000)
            # 100k tokens = 0.1M:
            # hydrogen 1x = 0.1 * 1.5 = 0.15; 4x = 0.1 * (1.5 + 3*0.075) = 0.1725
            # neon     1x = 0.1 * 3.0 = 0.30; 4x = 0.1 * (3.0 + 3*0.15)  = 0.345
            self.assertAlmostEqual(ev["hydrogen_equiv_usd_1x"], 0.15, places=6)
            self.assertAlmostEqual(ev["hydrogen_equiv_usd_4x"], 0.1725, places=6)
            self.assertAlmostEqual(ev["neon_equiv_usd_1x"], 0.30, places=6)
            self.assertAlmostEqual(ev["neon_equiv_usd_4x"], 0.345, places=6)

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
            self.assertEqual(off["compounded_tokens_saved_est"], 200000)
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
                    repo_name="/home/dev/workspace/tier-iv-if",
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


if __name__ == "__main__":
    unittest.main()
