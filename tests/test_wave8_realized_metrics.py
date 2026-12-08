#!/usr/bin/env python3
"""Behavior-only tests for Wave 8 realized token savings, cache retention, U_bridge, and tx cache v2."""
from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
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


def _append_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")


def _offload_row(
    ts: float,
    *,
    task_id: str,
    raw_in: int,
    cond_out: int,
    channel: str = "browser-harness",
    caller_kind: str = "coordinator",
    source: str = "",
    agy_session_id: str = "",
    session_hash: str = "",
    cache_epoch_id: str = "",
    artifact_sha: str = "",
    consumed_by_agy: Any = None,
    event_type: str = "collect",
    status: str = "ok",
    digest_key: str = "",
    decision_id: str = "",
) -> Dict[str, Any]:
    dt_local = datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d")
    ev: Dict[str, Any] = {
        "schema_version": "1.0.0",
        "ts_utc": _iso(ts),
        "date_local": dt_local,
        "event_type": event_type,
        "task_id": task_id,
        "task_type": "research",
        "channel": channel,
        "web_model": "4 Hydrogen",
        "caller_kind": caller_kind,
        "raw_input_bytes": raw_in * 4,
        "raw_input_tokens_est": raw_in,
        "condensed_result_bytes": cond_out * 4,
        "condensed_result_tokens_est": cond_out,
        "latency_s": 1.5,
        "status": status,
        "synthetic": False,
    }
    if source:
        ev["source"] = source
    if agy_session_id:
        ev["agy_session_id"] = agy_session_id
    if session_hash:
        ev["session_hash"] = session_hash
    if cache_epoch_id:
        ev["cache_epoch_id"] = cache_epoch_id
    if artifact_sha:
        ev["artifact_content_sha256"] = artifact_sha
    if digest_key:
        ev["digest_key"] = digest_key
    if decision_id:
        ev["decision_id"] = decision_id
    if consumed_by_agy is not None:
        ev["consumed_by_agy"] = consumed_by_agy
    return ev


@pytest.fixture()
def w8_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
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
        usage_report._MEM_W8_FALLBACK_CACHE,
        usage_report._MEM_SESS_ALIAS_CACHE,
        usage_report._MEM_SIDECAR_SUM_CACHE,
    ):
        cache_dict.clear()
    usage_report._MEM_W8_METRICS_CACHE.clear()
    for cache_dict in analytics._CACHES.values():
        cache_dict.clear()
    return {"home": home_dir, "telemetry": t_dir, "bridge_root": broot, "brain": brain_dir}


def test_zero_action_unconsumed_sidecar_and_guard_promotion(w8_env: Dict[str, Path]) -> None:
    now = time.time()
    brain = w8_env["brain"]
    t_dir = w8_env["telemetry"]
    broot = w8_env["bridge_root"]

    _write_transcript(
        brain,
        "sess_zero",
        [
            _pr_row(now - 600, inp=5000, cr=0, out=200),
            _pr_row(now - 500, inp=5000, cr=5000, out=300),
        ],
        mtime=now - 300,
    )
    rows = [
        _offload_row(
            now - 400 + i,
            task_id=f"sc_{i}",
            raw_in=12000,
            cond_out=800,
            caller_kind="swarm_sidecar",
            source="swarm_sidecar_digest",
            consumed_by_agy=False,
        )
        for i in range(100)
    ]
    _append_jsonl(t_dir / "offload_events.jsonl", rows)

    rep = usage_report.build_usage_report(broot, hours=1)
    w8 = rep["wave8_metrics"]
    assert w8["admission"]["consumed_events_raw"] == 0
    assert w8["admission"]["consumed_events_deduped"] == 0
    assert w8["input_saved"]["s_in_realized_tokens"] == 0
    assert w8["input_saved"]["eta_in_pct"] == 0.0
    assert w8["diagnostics"]["sidecar_total"] == 100
    assert w8["diagnostics"]["sidecar_consumed"] == 0
    assert w8["diagnostics"]["sidecar_hit_rate_pct"] == 0.0
    assert w8["diagnostics"]["sidecar_hit_rate_warn"] is True
    assert rep["sidecar"]["consumed_events"] == 0
    assert rep["sidecar"]["hit_rate_pct"] == 0.0
    assert rep["sidecar"]["hit_rate_warn"] is True

    # Guard consumption promotion promotes 20 unconsumed sidecar tasks to >= 20% hit rate
    _append_jsonl(
        t_dir / "guard_funnel.jsonl",
        [
            {
                "schema_version": 2,
                "event_id": f"cons_{i}",
                "ts": _iso(now - 450),
                "ts_utc": _iso(now - 450),
                "event": "bridge_result_consumed",
                "task_id": f"sc_{i}",
                "agy_session_id": "sess_zero",
                "source_kind": "sidecar_audit",
                "status": "ok",
                "synthetic": False,
            }
            for i in range(20)
        ],
    )
    rep_prom = usage_report.build_usage_report(broot, hours=1)
    w8_p = rep_prom["wave8_metrics"]
    assert w8_p["admission"]["consumed_events_deduped"] == 20
    assert w8_p["diagnostics"]["sidecar_consumed"] == 20
    assert w8_p["diagnostics"]["sidecar_hit_rate_pct"] == 20.0
    assert w8_p["diagnostics"]["sidecar_hit_rate_warn"] is False
    assert w8_p["input_saved"]["s_in_realized_tokens"] == 20 * (12000 - 800)


def test_response_cache_admission_and_epoch_dedup(w8_env: Dict[str, Path]) -> None:
    now = time.time()
    brain = w8_env["brain"]
    t_dir = w8_env["telemetry"]
    broot = w8_env["bridge_root"]

    # Epoch 0: t-500 (cold_zero), t-400 (cached); Epoch 1: t-300 (mid_zero), t-200 (cached)
    _write_transcript(
        brain,
        "sess_a",
        [
            _pr_row(now - 500, inp=2000, cr=0, out=100),
            _pr_row(now - 400, inp=1000, cr=2000, out=100),
            _pr_row(now - 300, inp=4000, cr=0, out=100),
            _pr_row(now - 200, inp=1000, cr=4000, out=100),
        ],
        mtime=now - 100,
    )
    _write_transcript(
        brain,
        "sess_b",
        [
            _pr_row(now - 450, inp=3000, cr=0, out=100),
            _pr_row(now - 350, inp=1000, cr=3000, out=100),
        ],
        mtime=now - 100,
    )

    sha_same = "sha256_same_artifact"
    _append_jsonl(
        t_dir / "offload_events.jsonl",
        [
            # sess_a epoch 0 (admitted)
            _offload_row(
                now - 500,
                task_id="t_a0",
                raw_in=5000,
                cond_out=500,
                channel="response-cache",
                agy_session_id="sess_a",
                artifact_sha=sha_same,
                consumed_by_agy=True,
            ),
            # sess_a epoch 0 duplicate (dropped)
            _offload_row(
                now - 490,
                task_id="t_a0_dup",
                raw_in=5000,
                cond_out=500,
                channel="response-cache",
                agy_session_id="sess_a",
                artifact_sha=sha_same,
                consumed_by_agy=True,
            ),
            # sess_a epoch 1 after mid_zero (admitted!)
            _offload_row(
                now - 300,
                task_id="t_a1",
                raw_in=5000,
                cond_out=500,
                channel="response-cache",
                agy_session_id="sess_a",
                artifact_sha=sha_same,
                consumed_by_agy=True,
            ),
            # sess_b epoch 0 cross-session response-cache (admitted!)
            _offload_row(
                now - 450,
                task_id="t_b0",
                raw_in=5000,
                cond_out=500,
                channel="response-cache",
                agy_session_id="sess_b",
                artifact_sha=sha_same,
                consumed_by_agy=True,
            ),
        ],
    )

    rep = usage_report.build_usage_report(broot, hours=1)
    adm = rep["wave8_metrics"]["admission"]
    assert adm["consumed_events_raw"] == 4
    assert adm["consumed_events_deduped"] == 3
    assert adm["dedup_dropped"] == 1
    assert adm["response_cache_admitted"] == 3
    assert rep["wave8_metrics"]["input_saved"]["s_in_realized_tokens"] == 3 * 4500


def test_negative_net_savings_and_denom_guard(w8_env: Dict[str, Path]) -> None:
    now = time.time()
    brain = w8_env["brain"]
    t_dir = w8_env["telemetry"]
    broot = w8_env["bridge_root"]

    _write_transcript(
        brain,
        "sess_neg",
        [
            _pr_row(now - 400, inp=1000, cr=0, out=100),
            _pr_row(now - 300, inp=1000, cr=2000, out=100),
        ],
        mtime=now - 100,
    )
    # Mild negative delta (-500) where U_actual = 2000 -> denom_raw = 1500 > 0 (denom_guarded=False)
    _append_jsonl(
        t_dir / "offload_events.jsonl",
        [
            _offload_row(
                now - 400,
                task_id="t_neg_1",
                raw_in=500,
                cond_out=1000,
                agy_session_id="sess_neg",
                consumed_by_agy=True,
            )
        ],
    )
    rep1 = usage_report.build_usage_report(broot, hours=1)
    in1 = rep1["wave8_metrics"]["input_saved"]
    assert in1["s_in_realized_tokens"] == -500
    assert in1["u_actual_tokens"] == 2000
    assert in1["eta_in_pct"] == 0.0
    assert in1["eta_in_signed_pct"] == pytest.approx(-33.33, abs=0.01)
    assert in1["denom_guarded"] is False

    # Extreme negative delta (-5000 total) where |delta| >= U_actual (2000) -> denom_guarded=True
    _append_jsonl(
        t_dir / "offload_events.jsonl",
        [
            _offload_row(
                now - 390,
                task_id="t_neg_2",
                raw_in=500,
                cond_out=5000,
                agy_session_id="sess_neg",
                consumed_by_agy=True,
            )
        ],
    )
    rep2 = usage_report.build_usage_report(broot, hours=1)
    in2 = rep2["wave8_metrics"]["input_saved"]
    assert in2["s_in_realized_tokens"] == -5000
    assert in2["eta_in_pct"] == 0.0
    assert in2["eta_in_signed_pct"] == -100.0
    assert in2["denom_guarded"] is True


def test_empirical_kj_resets_and_closed_until_truncation(w8_env: Dict[str, Path]) -> None:
    now = time.time()
    brain = w8_env["brain"]
    t_dir = w8_env["telemetry"]
    broot = w8_env["bridge_root"]

    # Timeline for sess_kj:
    # t-900: cold_zero (k_after should be 2: t-800 and t-700 before mid_zero at t-600)
    # t-800: cached (cr>0)
    # t-700: cached (cr>0)
    # t-600: mid_zero (cr=0, inp>0) -> k_after=1 (t-500 before COMPACT at t-450)
    # t-500: cached (cr>0) -> k_after=0 because COMPACT precedes t-400
    # COMPACT at t-450
    # t-400: cached (cr>0) -> k_after=1 (t-300), or 0 if until_ts=now-350
    # t-300: cached (cr>0) -> final step k_after=0
    lines = [
        _pr_row(now - 900, inp=1000, cr=0, out=100),
        _pr_row(now - 800, inp=500, cr=1000, out=100),
        _pr_row(now - 700, inp=500, cr=1500, out=100),
        _pr_row(now - 600, inp=2000, cr=0, out=100),
        _pr_row(now - 500, inp=500, cr=2000, out=100),
        json.dumps({"type": "COMPACT", "created_at": _iso(now - 450)}),
        _pr_row(now - 400, inp=500, cr=1000, out=100),
        _pr_row(now - 300, inp=500, cr=1500, out=100),
    ]
    _write_transcript(brain, "sess_kj", lines, mtime=now - 200)

    _append_jsonl(
        t_dir / "offload_events.jsonl",
        [
            _offload_row(now - 900, task_id="tk_1", raw_in=1100, cond_out=100, agy_session_id="sess_kj", consumed_by_agy=True),  # k=2 -> 2000
            _offload_row(now - 600, task_id="tk_2", raw_in=1100, cond_out=100, agy_session_id="sess_kj", consumed_by_agy=True),  # k=1 -> 1000
            _offload_row(now - 500, task_id="tk_3", raw_in=1100, cond_out=100, agy_session_id="sess_kj", consumed_by_agy=True),  # k=0 (COMPACT) -> 0
            _offload_row(now - 400, task_id="tk_4", raw_in=1100, cond_out=100, agy_session_id="sess_kj", consumed_by_agy=True),  # k=1 -> 1000
            _offload_row(now - 300, task_id="tk_5", raw_in=1100, cond_out=100, agy_session_id="sess_kj", consumed_by_agy=True),  # final k=0 -> 0
        ],
    )

    rep_open = usage_report.build_usage_report(broot, hours=1)
    cr_open = rep_open["wave8_metrics"]["cache_retention"]
    assert cr_open["delta_c_realized_tokens"] == 4000
    assert cr_open["k_j_matched_events"] == 5

    # Closed until_ts at now-350 excludes t-300 step, so tk_4's k_j drops from 1 to 0!
    rep_closed = usage_report.build_usage_report(broot, hours=1, until_iso=_iso(now - 350))
    cr_closed = rep_closed["wave8_metrics"]["cache_retention"]
    assert cr_closed["delta_c_realized_tokens"] == 3000


def test_u_bridge_60s_dedup_and_silent_heavy_bypass(w8_env: Dict[str, Path]) -> None:
    now = time.time()
    brain = w8_env["brain"]
    t_dir = w8_env["telemetry"]
    broot = w8_env["bridge_root"]

    sess_raw = "conv-uuid-u-bridge-1"
    sess_hash = hashlib.sha256(sess_raw.encode("utf-8")).hexdigest()[:16]

    # sess_raw has:
    # 1) t-500: cold step, t-490: heavy jump (12000 inp, cr>0) covered by deny+bridge at t-495..t-485
    # 2) t-200: silent heavy jump (15000 inp, cr>0) with NO guard trigger and NO bridge call
    _write_transcript(
        brain,
        sess_raw,
        [
            _pr_row(now - 520, inp=1000, cr=0, out=100),
            _pr_row(now - 490, inp=12000, cr=1000, out=200),
            _pr_row(now - 200, inp=15000, cr=2000, out=200),
        ],
        mtime=now - 100,
    )

    _append_jsonl(
        t_dir / "guard_funnel.jsonl",
        [
            {
                "schema_version": 2,
                "event_id": "gd_1",
                "ts": _iso(now - 495),
                "ts_utc": _iso(now - 495),
                "event": "guard_decision",
                "decision_id": "dec_1",
                "episode_id": 1,
                "session_hash": sess_hash,
                "action": "deny",
                "reason": "large_file_budget_reached",
                "synthetic": False,
            },
            {
                "schema_version": 2,
                "event_id": "bs_1",
                "ts": _iso(now - 485),
                "ts_utc": _iso(now - 485),
                "event": "bridge_started",
                "decision_id": "dec_1",
                "episode_id": 1,
                "session_hash": sess_hash,
                "synthetic": False,
            },
        ],
    )
    _append_jsonl(
        t_dir / "offload_events.jsonl",
        [
            _offload_row(
                now - 485,
                task_id="t_bridge_1",
                raw_in=12000,
                cond_out=1200,
                session_hash=sess_hash,
                decision_id="dec_1",
                consumed_by_agy=True,
            )
        ],
    )

    rep = usage_report.build_usage_report(broot, hours=1)
    oa = rep["wave8_metrics"]["offload_adoption"]
    assert oa["adopted_episodes"] == 1
    assert oa["guard_bypassed_episodes"] == 0
    assert oa["silent_heavy_bypass_episodes"] == 1
    assert oa["bypassed_episodes_total"] == 1
    assert oa["u_bridge_pct"] == 50.0


def test_tx_cache_v1_to_v2_migration_and_warm_latency(w8_env: Dict[str, Path]) -> None:
    now = time.time()
    brain = w8_env["brain"]
    t_dir = w8_env["telemetry"]
    broot = w8_env["bridge_root"]

    tx_path = _write_transcript(
        brain,
        "sess_mig",
        [
            _pr_row(now - 1000, inp=2000, cr=0, out=100),
            _pr_row(now - 900, inp=1000, cr=2000, out=100),
        ],
        mtime=now - 800,
    )
    _append_jsonl(
        t_dir / "offload_events.jsonl",
        [_offload_row(now - 1000, task_id="tm_1", raw_in=4000, cond_out=400, agy_session_id="sess_mig", consumed_by_agy=True)],
    )

    # Pre-seed stale v1 cache with 6-element tuples
    st = tx_path.stat()
    v1_payload = {
        "version": 1,
        "tl_hash": "",
        "entries": {
            str(tx_path): {
                "sig": [int(st.st_dev), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns)],
                "min_ts": 0.0,
                "events": [
                    [now - 1000, "gemini-4-hydrogen-high", 2000, 0, 100, 1],
                    [now - 900, "gemini-4-hydrogen-high", 1000, 2000, 100, 0],
                ],
            }
        },
    }
    cache_path = usage_report._tx_cache_path()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(v1_payload), encoding="utf-8")

    rep = usage_report.build_usage_report(broot, hours=1)
    assert rep["wave8_metrics"]["cache_retention"]["delta_c_realized_tokens"] == 3600

    migrated = json.loads(cache_path.read_text(encoding="utf-8"))
    assert migrated["version"] == 2
    assert len(migrated["entries"][str(tx_path)]["events"][0]) == 9

    # Warm-cache latency p95 <= 15ms
    samples_ms: List[float] = []
    for _ in range(25):
        t0 = time.perf_counter()
        usage_report.build_usage_report(broot, hours=1)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    samples_ms.sort()
    p95 = samples_ms[int(len(samples_ms) * 0.95)]
    assert p95 <= 15.0, f"warm p95={p95:.2f}ms"


def test_executive_summary_formatting_and_legacy_keys(w8_env: Dict[str, Path], tmp_path: Path) -> None:
    now = time.time()
    t_dir = w8_env["telemetry"]
    broot = w8_env["bridge_root"]

    _append_jsonl(
        t_dir / "offload_events.jsonl",
        [
            _offload_row(
                now - 300,
                task_id="t_sc_warn",
                raw_in=3000,
                cond_out=300,
                caller_kind="swarm_sidecar",
                source="swarm_sidecar_audit",
                consumed_by_agy=False,
            )
        ],
    )

    # Missing official snapshot -> N/A for eta_in, eta_cache, mid_zero/U and [WARN <15%]
    rep = usage_report.build_usage_report(broot, hours=1, usage_json_path=tmp_path / "missing.json")
    for k in (
        "window",
        "invocations",
        "bridge_tokens",
        "pools_and_compression",
        "agy_savings",
        "official_agy_snapshot",
        "latency",
        "auto_triggers",
        "utilization",
        "sidecar",
        "wave8_metrics",
        "by_scenario",
        "by_channel",
        "by_model",
        "by_task_type",
        "by_caller_kind",
        "by_day",
    ):
        assert k in rep

    assert "slot_load_pct" in rep["utilization"]
    assert "local4b_slot_load_pct" in rep["utilization"]
    if isinstance(rep["official_agy_snapshot"], dict):
        assert "_wave8_tx" not in rep["official_agy_snapshot"]

    rendered = usage_report.render_usage_terminal(rep)
    lines = rendered.splitlines()
    sep_idx = lines.index("=" * 74)
    assert lines[sep_idx + 1].startswith("Realized Savings: eta_in=N/A")
    assert "eta_cache=N/A" in lines[sep_idx + 1]
    assert lines[sep_idx + 2].startswith("Bridge Adoption : U_bridge=N/A")
    assert lines[sep_idx + 3].startswith("Diagnostics     : mid_zero/U=N/A")
    assert "sidecar_hit=0.00% (0/1) [WARN <15%]" in lines[sep_idx + 3]
    assert "slot_load=" in lines[sep_idx + 3]
    assert "Slot Load       :" in rendered
    assert "Pool Utilization:" not in rendered
