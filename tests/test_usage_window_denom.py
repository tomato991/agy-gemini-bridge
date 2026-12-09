#!/usr/bin/env python3
"""Regression tests for B13 window-matched official AGY denominator and transcript cache."""
from __future__ import annotations

import json
import os
import stat
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

import _bridge_util
import analytics
import usage_report


def _iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr_row(
    ts: float,
    *,
    model: str = "gemini-4-hydrogen-high",
    inp: int = 1000,
    cr: int = 9000,
    out: int = 500,
) -> str:
    return json.dumps(
        {
            "type": "PLANNER_RESPONSE",
            "created_at": _iso(ts),
            "model": model,
            "input_tokens": inp,
            "cache_read_tokens": cr,
            "output_tokens": out,
        },
        separators=(",", ":"),
    )


def _write_transcript(brain_dir: Path, sess_id: str, lines: List[str], *, mtime: float) -> Path:
    p = brain_dir / sess_id / ".system_generated" / "logs" / "transcript.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(p, (mtime, mtime))
    return p


def _write_offload_event(t_dir: Path, ts: float, *, raw_in: int, cond_out: int, task_id: str = "t1") -> None:
    t_dir.mkdir(parents=True, exist_ok=True)
    dt_local = datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d")
    ev = {
        "schema_version": "1.0.0",
        "ts_utc": _iso(ts),
        "date_local": dt_local,
        "event_type": "collect",
        "task_id": task_id,
        "task_type": "research",
        "channel": "browser-harness",
        "web_model": "4 Hydrogen",
        "raw_input_bytes": raw_in * 4,
        "raw_input_tokens_est": raw_in,
        "condensed_result_bytes": cond_out * 4,
        "condensed_result_tokens_est": cond_out,
        "latency_s": 2.0,
        "status": "ok",
        "synthetic": False,
    }
    with (t_dir / "offload_events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev) + "\n")


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    t_dir = tmp_path / "telemetry"
    t_dir.mkdir()
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(t_dir))
    broot = tmp_path / "bridge_work"
    broot.mkdir()
    brain_dir = home_dir / ".gemini" / "antigravity-cli" / "brain"
    brain_dir.mkdir(parents=True)
    for cache_dict in (
        usage_report._MEM_TX_DISK_CACHE,
        usage_report._MEM_TX_DIR_CACHE,
        usage_report._MEM_TX_PARSED,
        usage_report._MEM_SETTLED_AGG_CACHE,
        usage_report._MEM_TL_CACHE,
        usage_report._MEM_PRICE_CACHE,
        usage_report._MEM_SNAP_CACHE,
    ):
        cache_dict.clear()
    for cache_dict in analytics._CACHES.values():
        cache_dict.clear()
    return {"home": home_dir, "telemetry": t_dir, "bridge_root": broot, "brain": brain_dir}


def test_1h_window_skips_old_files_and_filters_mixed_timestamps(isolated_env: Dict[str, Path]) -> None:
    now = datetime.now(timezone.utc).timestamp()
    brain = isolated_env["brain"]
    t_dir = isolated_env["telemetry"]
    broot = isolated_env["bridge_root"]

    # Direct saved = 10000 - 1000 = 9000 tokens within last 1h
    _write_offload_event(t_dir, now - 600, raw_in=10000, cond_out=1000, task_id="t_1h")

    # Old transcript file (mtime < now - 3600) must be skipped by mtime filter
    _write_transcript(
        brain,
        "sess_old",
        [_pr_row(now - 7200, inp=50000, cr=0, out=5000)],
        mtime=now - 5400,
    )

    # Mixed-timestamp transcript:
    # 1) Step before 1h window establishes seen_models -> makes zero-hit inside 1h a mid_zero!
    # 2) Step inside 1h with cache hit (inp=3000, cr=20000, out=1000)
    # 3) Step inside 1h with cr=0, inp=4000, out=500 -> mid_zero!
    # 4) Step after until_ts (when until_iso is provided) -> excluded when bounded
    _write_transcript(
        brain,
        "sess_mixed",
        [
            _pr_row(now - 5000, inp=2000, cr=10000, out=200),
            _pr_row(now - 1800, inp=3000, cr=20000, out=1000),
            _pr_row(now - 900, inp=4000, cr=0, out=500),
            _pr_row(now + 1200, inp=99999, cr=0, out=9999),
        ],
        mtime=now - 100,
    )

    until_iso = _iso(now)
    rep = usage_report.build_usage_report(broot, hours=1, until_iso=until_iso)
    snap = rep["official_agy_snapshot"]
    assert snap is not None
    assert snap["window_matched"] is True
    assert snap["window_label"] == "1h"
    assert snap["steps"] == 2
    assert snap["uncached_input_tokens"] == 7000
    assert snap["cache_read_tokens"] == 20000
    assert snap["output_tokens"] == 1500
    assert snap["total_fresh_tokens"] == 8500
    assert snap["mid_zero_steps"] == 1
    assert snap["mid_zero_input_tokens"] == 4000
    assert snap["non_mid_zero_fresh_tokens"] == 4500
    # 9000 / 8500 * 100 = 105.882%, 9000 / 4500 * 100 = 200.000%
    assert snap["direct_saved_share_of_total_fresh_pct"] == pytest.approx(105.882, abs=0.001)
    assert snap["direct_saved_share_of_non_mid_zero_fresh_pct"] == pytest.approx(200.0, abs=0.001)

    rendered = usage_report.render_usage_terminal(rep)
    assert "AGY Official (1h)" in rendered
    assert "saved/fresh=105.882%" in rendered
    assert "4x" not in rendered


def test_today_and_days_7_labeling_and_filtering(isolated_env: Dict[str, Path]) -> None:
    now_local = datetime.now().astimezone()
    midnight_today = now_local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    three_days_ago = (now_local - timedelta(days=3)).timestamp()
    ten_days_ago = (now_local - timedelta(days=10)).timestamp()
    now_ts = now_local.timestamp()

    brain = isolated_env["brain"]
    t_dir = isolated_env["telemetry"]
    broot = isolated_env["bridge_root"]
    _write_offload_event(t_dir, now_ts - 60, raw_in=2000, cond_out=200, task_id="t_today")

    _write_transcript(
        brain,
        "sess_multi_day",
        [
            _pr_row(ten_days_ago, inp=5000, cr=1000, out=100),
            _pr_row(three_days_ago, inp=2000, cr=8000, out=300),
            _pr_row(midnight_today + 60, inp=1000, cr=9000, out=200),
        ],
        mtime=now_ts,
    )

    rep_today = usage_report.build_usage_report(broot, today_only=True)
    snap_today = rep_today["official_agy_snapshot"]
    assert snap_today is not None
    assert snap_today["window_matched"] is True
    assert snap_today["window_label"] == "today"
    assert snap_today["steps"] == 1
    assert snap_today["uncached_input_tokens"] == 1000
    assert "AGY Official (today)" in usage_report.render_usage_terminal(rep_today)

    rep_7d = usage_report.build_usage_report(broot, days=7)
    snap_7d = rep_7d["official_agy_snapshot"]
    assert snap_7d is not None
    assert snap_7d["window_matched"] is True
    assert snap_7d["window_label"] == "7d"
    assert snap_7d["steps"] == 2
    assert snap_7d["uncached_input_tokens"] == 3000
    assert "AGY Official (7d)" in usage_report.render_usage_terminal(rep_7d)


def test_explicit_usage_json_compat_and_mismatched_window_labeling(isolated_env: Dict[str, Path]) -> None:
    now = datetime.now(timezone.utc).timestamp()
    broot = isolated_env["bridge_root"]
    t_dir = isolated_env["telemetry"]
    _write_offload_event(t_dir, now - 120, raw_in=6000, cond_out=1000, task_id="t_ref")

    snap_file = isolated_env["home"] / "usage_stats_latest.json"
    snap_file.write_text(
        json.dumps(
            {
                "generated_at": _iso(now),
                "days_filter": 14,
                "since_ts": None,
                "until_ts": None,
                "summary": {
                    "steps": 10000,
                    "avg_input_per_step": 100000,
                    "total_input_tokens": 1000000000,
                    "uncached_input_tokens": 50000000,
                    "cache_read_tokens": 950000000,
                    "output_tokens": 5000000,
                    "cache_hit_rate_pct": 95.0,
                    "mid_zero_steps": 100,
                    "mid_zero_rate_pct": 1.0,
                    "mid_zero_input_tokens": 10000000,
                    "est_cost_usd": 123.45,
                },
            }
        ),
        encoding="utf-8",
    )

    rep_14d = usage_report.build_usage_report(broot, days=14, usage_json_path=snap_file)
    s14 = rep_14d["official_agy_snapshot"]
    assert s14 is not None
    assert s14["window_matched"] is True
    assert s14["window_label"] == "14d"

    # Explicit usage_json_path with 1h window must honestly mark window_matched=False
    rep_1h_mismatch = usage_report.build_usage_report(broot, hours=1, usage_json_path=snap_file)
    s1h = rep_1h_mismatch["official_agy_snapshot"]
    assert s1h is not None
    assert s1h["window_matched"] is False
    assert s1h["window_label"] == "14d ref"
    rendered = usage_report.render_usage_terminal(rep_1h_mismatch)
    assert "vs 14d ref, mismatched window" in rendered
    assert "4x" not in rendered

    # Missing brain transcripts + default usage_stats_latest.json fallback on 1h must mark mismatched
    default_json = isolated_env["home"] / ".gemini" / "antigravity-cli" / "usage_stats_latest.json"
    default_json.write_text(snap_file.read_text(encoding="utf-8"), encoding="utf-8")
    # Remove empty brain dir to simulate missing transcripts
    isolated_env["brain"].rmdir()
    rep_fallback = usage_report.build_usage_report(broot, hours=1)
    sfb = rep_fallback["official_agy_snapshot"]
    assert sfb is not None
    assert sfb["window_matched"] is False
    assert sfb["window_label"] == "14d ref"
    assert "vs 14d ref, mismatched window" in usage_report.render_usage_terminal(rep_fallback)


def test_stat_keyed_cache_hit_invalidation_and_corrupt_cache_resilience(isolated_env: Dict[str, Path]) -> None:
    now = datetime.now(timezone.utc).timestamp()
    brain = isolated_env["brain"]
    tx = _write_transcript(
        brain,
        "sess_grow",
        [_pr_row(now - 300, inp=1000, cr=5000, out=200)],
        mtime=now - 200,
    )

    s1 = usage_report._load_official_agy_snapshot(hours=1, brain_dir=brain, direct_saved=500)
    assert s1 is not None and s1["steps"] == 1 and s1["uncached_input_tokens"] == 1000

    cache_path = usage_report._tx_cache_path()
    assert cache_path.is_file()
    mode = stat.S_IMODE(cache_path.stat().st_mode)
    assert mode == 0o600

    # Warm hit using disk cache (clear memory caches first)
    usage_report._MEM_SNAP_CACHE.clear()
    usage_report._MEM_TX_DISK_CACHE.clear()
    s_warm = usage_report._load_official_agy_snapshot(hours=1, brain_dir=brain, direct_saved=500)
    assert s_warm is not None and s_warm["steps"] == 1 and s_warm["uncached_input_tokens"] == 1000

    # Append a new line to transcript -> stat key (size/mtime) changes -> cache invalidated
    with tx.open("a", encoding="utf-8") as fh:
        fh.write(_pr_row(now - 60, inp=2500, cr=0, out=400) + "\n")
    s2 = usage_report._load_official_agy_snapshot(hours=1, brain_dir=brain, direct_saved=500)
    assert s2 is not None
    assert s2["steps"] == 2
    assert s2["uncached_input_tokens"] == 3500
    assert s2["mid_zero_steps"] == 1
    assert s2["mid_zero_input_tokens"] == 2500

    # Corrupt disk cache file -> graceful fallback & self-heal
    usage_report._MEM_SNAP_CACHE.clear()
    usage_report._MEM_TX_DISK_CACHE.clear()
    cache_path.write_text("{corrupt-json", encoding="utf-8")
    s3 = usage_report._load_official_agy_snapshot(hours=1, brain_dir=brain, direct_saved=500)
    assert s3 is not None and s3["steps"] == 2 and s3["uncached_input_tokens"] == 3500
    assert isinstance(json.loads(cache_path.read_text(encoding="utf-8")), dict)


def test_corrupt_lines_and_large_file_tail_seek_and_unordered_fallback(isolated_env: Dict[str, Path]) -> None:
    now = datetime.now(timezone.utc).timestamp()
    brain = isolated_env["brain"]

    # Large ordered file (> 300 KB) starting with a cold step before 1h window,
    # followed by bulk tool output filler, then a zero-cache step inside 1h window.
    filler = json.dumps({"type": "TOOL_OUTPUT", "created_at": _iso(now - 7200), "payload": "x" * 4000})
    large_lines = [_pr_row(now - 8000, inp=1500, cr=0, out=100)]
    large_lines.extend(filler for _ in range(90))
    large_lines.extend(
        [
            "{not valid json",
            json.dumps(["PLANNER_RESPONSE", "not a dict"]),
            json.dumps({"type": "PLANNER_RESPONSE", "created_at": _iso(now - 100), "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0}),
            _pr_row(now - 300, inp=3200, cr=0, out=600),
        ]
    )
    _write_transcript(brain, "sess_large", large_lines, mtime=now - 50)

    s_large = usage_report._load_official_agy_snapshot(hours=1, brain_dir=brain, direct_saved=1000)
    assert s_large is not None
    assert s_large["steps"] == 1
    assert s_large["mid_zero_steps"] == 1
    assert s_large["mid_zero_input_tokens"] == 3200

    # Large unordered file (> 300 KB) where an in-window step appears near the top before old filler
    unordered_lines = [
        _pr_row(now - 200, inp=1100, cr=4000, out=250),
    ]
    unordered_lines.extend(filler for _ in range(90))
    unordered_lines.append(_pr_row(now - 7200, inp=900, cr=1000, out=50))
    _write_transcript(brain, "sess_unordered", unordered_lines, mtime=now - 40)

    s_both = usage_report._load_official_agy_snapshot(hours=1, brain_dir=brain, direct_saved=1000)
    assert s_both is not None
    assert s_both["steps"] == 2
    assert s_both["uncached_input_tokens"] == 4300
    assert s_both["cache_read_tokens"] == 4000
    assert s_both["output_tokens"] == 850


def test_b30_dir_cache_cutoff_reuse_and_no_hot_disk_rewrite(
    isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    now = time.time()
    brain = isolated_env["brain"]
    broot = isolated_env["bridge_root"]
    t_dir = isolated_env["telemetry"]
    _write_offload_event(t_dir, now - 120, raw_in=4000, cond_out=400, task_id="t_b30")

    # Settled transcript 5d ago (none in [since_ts-3600, since_ts] for days=30) + very old 45d transcript
    _write_transcript(brain, "sess_old_45d", [_pr_row(now - 45 * 86400, inp=9999, cr=0, out=999)], mtime=now - 45 * 86400)
    _write_transcript(brain, "sess_5d", [_pr_row(now - 5 * 86400, inp=1000, cr=5000, out=200)], mtime=now - 5 * 86400)

    rep_30d = usage_report.build_usage_report(broot, days=30)
    assert rep_30d["official_agy_snapshot"] is not None
    assert rep_30d["official_agy_snapshot"]["steps"] == 1
    cache_path = usage_report._tx_cache_path()
    assert cache_path.is_file()
    cache_sig_before = (cache_path.stat().st_ino, cache_path.stat().st_mtime_ns, cache_path.stat().st_size)

    # Narrower window (days=14) within dir TTL must reuse _MEM_TX_DIR_CACHE without rescanning brain
    scandir_calls: List[str] = []
    real_scandir = os.scandir

    def _counting_scandir(path: Any = ".") -> Any:
        scandir_calls.append(str(path))
        return real_scandir(path)

    with monkeypatch.context() as mp:
        mp.setattr(os, "scandir", _counting_scandir)
        rep_14d = usage_report.build_usage_report(broot, days=14)
        assert rep_14d["official_agy_snapshot"] is not None
        assert rep_14d["official_agy_snapshot"]["steps"] == 1
        assert [p for p in scandir_calls if str(brain) in p] == []

    # Active (<10s) transcript updates must stay accurate without rewriting disk cache
    hot_tx = _write_transcript(brain, "sess_hot", [_pr_row(now - 2.0, inp=2500, cr=0, out=300)], mtime=now - 1.0)
    rep_hot_1 = usage_report.build_usage_report(broot, days=30)
    assert rep_hot_1["official_agy_snapshot"] is not None
    assert rep_hot_1["official_agy_snapshot"]["steps"] == 2
    assert rep_hot_1["official_agy_snapshot"]["uncached_input_tokens"] == 3500

    with hot_tx.open("a", encoding="utf-8") as fh:
        fh.write(_pr_row(now - 0.5, inp=1500, cr=5000, out=100) + "\n")
    rep_hot_2 = usage_report.build_usage_report(broot, days=30)
    assert rep_hot_2["official_agy_snapshot"] is not None
    assert rep_hot_2["official_agy_snapshot"]["steps"] == 3
    assert rep_hot_2["official_agy_snapshot"]["uncached_input_tokens"] == 5000
    assert (cache_path.stat().st_ino, cache_path.stat().st_mtime_ns, cache_path.stat().st_size) == cache_sig_before


def test_b29_today_only_elapsed_local_hours_and_local_since_date(
    isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    if hasattr(time, "tzset"):
        time.tzset()
        request.addfinalizer(time.tzset)

    # 2026-12-08 06:00:00 +08:00 == 2026-12-07 22:00:00 UTC (local date != UTC date)
    fixed_dt = datetime(2026, 12, 8, 6, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    fixed_ts = fixed_dt.timestamp()

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return fixed_dt.astimezone(tz) if tz is not None else fixed_dt.replace(tzinfo=None)

    monkeypatch.setattr(usage_report, "datetime", _FixedDatetime)
    monkeypatch.setattr(analytics, "datetime", _FixedDatetime)
    monkeypatch.setattr(usage_report.time, "time", lambda: fixed_ts)
    monkeypatch.setattr(_bridge_util, "_local_today_str", lambda: "2026-12-08")
    monkeypatch.setattr(analytics, "_local_today_str", lambda: "2026-12-08")

    broot = isolated_env["bridge_root"]
    t_dir = isolated_env["telemetry"]
    _write_offload_event(t_dir, fixed_ts - 600, raw_in=5000, cond_out=500, task_id="t_early_morning")

    rep_today = usage_report.build_usage_report(broot, today_only=True)
    assert rep_today["window"]["since_date"] == "2026-12-08"
    assert rep_today["window"]["until_date"] == "2026-12-08"
    assert rep_today["utilization"]["window_hours"] == pytest.approx(6.0, abs=0.01)
    assert rep_today["utilization"]["window_hours"] < 24.0
    assert rep_today["invocations"]["completed_tasks"] == 1

    rep_7d = usage_report.build_usage_report(broot, days=7)
    assert rep_7d["window"]["since_date"] == "2026-12-02"
    assert rep_7d["utilization"]["window_hours"] == pytest.approx(6 * 24.0 + 6.0, abs=0.01)


def test_b29_guard_funnel_local_day_buckets_across_utc_midnight_and_v6_rebuild(
    isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")
    if hasattr(time, "tzset"):
        time.tzset()
        request.addfinalizer(time.tzset)

    # 2026-12-08 08:12:00 +08:00 == 2026-12-08 00:12:00 UTC
    fixed_dt = datetime(2026, 12, 8, 8, 12, 0, tzinfo=timezone(timedelta(hours=8)))
    fixed_ts = fixed_dt.timestamp()

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return fixed_dt.astimezone(tz) if tz is not None else fixed_dt.replace(tzinfo=None)

    monkeypatch.setattr(usage_report, "datetime", _FixedDatetime)
    monkeypatch.setattr(analytics, "datetime", _FixedDatetime)
    monkeypatch.setattr(usage_report.time, "time", lambda: fixed_ts)
    monkeypatch.setattr(_bridge_util, "_local_today_str", lambda: "2026-12-08")
    monkeypatch.setattr(analytics, "_local_today_str", lambda: "2026-12-08")

    broot = isolated_env["bridge_root"]
    t_dir = isolated_env["telemetry"]
    analytics._VALID_DATES.clear()

    # Events on local 2026-12-08: 01:00 +08 (17:00Z prev day), 07:50 +08 (23:50Z prev day, one without date_local), 08:12 +08 (00:12Z)
    funnel_rows = [
        {"schema_version": 2, "event_id": "e1", "ts": "2026-12-07T17:00:00Z", "ts_utc": "2026-12-07T17:00:00Z", "date_local": "2026-12-08", "event": "guard_decision", "event_type": "guard_decision", "decision_id": "d1", "episode_id": 1, "workspace_hash": "ws_tz", "mode": "hybrid", "policy_version": "v2", "candidate": True, "eligible": True, "action": "nudge", "reason": "everyday_intent_prompt", "synthetic": False},
        {"schema_version": 2, "event_id": "e2", "ts": "2026-12-07T17:05:00Z", "ts_utc": "2026-12-07T17:05:00Z", "date_local": "2026-12-08", "event": "swarm_s1_injected", "event_type": "swarm_s1_injected", "workspace_hash": "ws_tz", "mode": "hybrid", "policy_version": "v2", "synthetic": False},
        {"schema_version": 2, "event_id": "e3", "ts": "2026-12-07T23:50:00Z", "ts_utc": "2026-12-07T23:50:00Z", "event": "bridge_run", "event_type": "bridge_run", "status": "complete", "workspace_hash": "ws_tz", "mode": "hybrid", "policy_version": "v2", "synthetic": False},
        {"schema_version": 2, "event_id": "e4", "ts": "2026-12-08T00:12:00Z", "ts_utc": "2026-12-08T00:12:00Z", "date_local": "2026-12-08", "event": "guard_decision", "event_type": "guard_decision", "decision_id": "d2", "episode_id": 2, "workspace_hash": "ws_tz", "mode": "hybrid", "policy_version": "v2", "candidate": True, "eligible": True, "action": "none", "reason": "below_threshold", "synthetic": False},
        {"schema_version": 2, "event_id": "e5", "ts": "2026-12-08T00:12:00Z", "ts_utc": "2026-12-08T00:12:00Z", "date_local": "2026-12-08", "event": "bridge_run", "event_type": "bridge_run", "status": "error", "workspace_hash": "ws_tz", "mode": "hybrid", "policy_version": "v2", "synthetic": False},
        {"schema_version": 2, "event_id": "e6", "ts": "2026-12-08T00:12:00Z", "ts_utc": "2026-12-08T00:12:00Z", "date_local": "2026-12-08", "event": "swarm_digest_inlined", "event_type": "swarm_digest_inlined", "tier0_count": 1, "cached_count": 0, "workspace_hash": "ws_tz", "mode": "hybrid", "policy_version": "v2", "synthetic": False},
    ]
    (t_dir / "guard_funnel.jsonl").write_text("\n".join(json.dumps(r) for r in funnel_rows) + "\n", encoding="utf-8")
    _write_offload_event(t_dir, datetime(2026, 12, 8, 1, 30, 0, tzinfo=timezone(timedelta(hours=8))).timestamp(), raw_in=8000, cond_out=800, task_id="t_tz")

    # Pre-seed stale v6 disk caches with truncated UTC buckets to verify auto-rebuild
    (t_dir / analytics._FUNNEL_CACHE_FILE).write_text(json.dumps({"version": 6, "max_archives": 5, "snapshots": {}, "usage_daily": {"file_stamps": [], "days": {}}}), encoding="utf-8")
    (t_dir / analytics._FUNNEL_BUCKETS_FILE).write_text(json.dumps({"version": 6, "last_dup_eids": 0, "inodes": {}}), encoding="utf-8")

    rep = usage_report.build_usage_report(broot, today_only=True)
    trig = rep["auto_triggers"]
    ut = rep["utilization"]
    assert rep["invocations"]["completed_tasks"] == 1
    assert trig["total_guard_checks"] == 2
    assert trig["total_triggers"] == 1
    assert ut["swarm_s1_injected"] == 1
    assert ut["m2_digest_inlined_tier0_map"] == 1
    assert ut["bridge_runs_completed"] == 1
    assert ut["bridge_runs_errored"] == 1
    assert ut["bridge_error_rate_pct"] == 50.0
    assert ut["window_hours"] == pytest.approx(8.2, abs=0.01)

    rebuilt_meta = json.loads((t_dir / analytics._FUNNEL_CACHE_FILE).read_text(encoding="utf-8"))
    assert rebuilt_meta["version"] == analytics._FUNNEL_CACHE_VERSION
    assert rebuilt_meta["version"] >= 7
