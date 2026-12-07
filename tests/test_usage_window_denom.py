#!/usr/bin/env python3
"""Regression tests for B13 window-matched official AGY denominator and transcript cache."""
from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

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
        usage_report._MEM_TL_CACHE,
        usage_report._MEM_PRICE_CACHE,
        usage_report._MEM_SNAP_CACHE,
    ):
        cache_dict.clear()
    analytics._CACHES["json"].clear()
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
