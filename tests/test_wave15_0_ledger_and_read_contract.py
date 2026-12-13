"""Wave 15: replay the public usage report from local, measured delivery events."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import analytics
import usage_report


ROOT = Path(__file__).resolve().parents[1]
SINCE = "2026-05-01T09:55:00Z"
UNTIL = "2026-05-01T10:05:00Z"
AT = "2026-05-01T10:00:00Z"
SID = "same-prefix-session"
KEY = {
    "task_id": "task", "trace_id": "trace", "attempt_id": "attempt",
    "file_hash": "path-hash", "artifact_content_sha256": "content-sha",
    "agy_session_id": SID, "episode_id": 2,
    "read_range": {"start_line": 101, "end_line": 200},
}


def _write(path, rows, mode="a"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode, encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _off(**changes):
    return {**KEY, "ts_utc": AT, "event_type": "collect", "status": "ok",
            "raw_input_tokens_est": 1100, "condensed_result_tokens_est": 100,
            "consumed_by_agy": False, **changes}


def _guard(name, **changes):
    return {**KEY, "ts_utc": AT, "event": name, "status": "ok", **changes}


def _reread(a=None, b=None, **changes):
    scope = "full" if a is None else {"start_line": a, "end_line": b}
    return _guard("zero_step_read_reread", **{"read_range": scope, **changes})


def _step(second=0, u=5000):
    return {"type": "PLANNER_RESPONSE", "created_at": f"2026-05-01T10:00:{second:02d}Z",
            "model": "gemini-4-neon-high", "input_tokens": u, "cache_read_tokens": 10000 if second else 0,
            "output_tokens": 100, "tool_calls": []}


def _tx(brain, sid):
    return brain / sid / ".system_generated" / "logs" / "transcript.jsonl"


@pytest.fixture
def env(tmp_path, monkeypatch):
    tel = tmp_path / "telemetry"
    tel.mkdir()
    home = tmp_path / "home"
    brain = home / ".gemini" / "antigravity-cli" / "brain"
    _write(_tx(brain, SID), [_step(), _step(1), _step(2)])
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tel))
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")

    def report(**kwargs):
        return usage_report.build_usage_report(tmp_path, since_iso=SINCE, until_iso=UNTIL, **kwargs)

    return tel / "offload_events.jsonl", tel / "guard_funnel.jsonl", report


def test_late_reread_claws_back_once_without_touching_actual_tokens_or_cost(env):
    off, guard, report = env
    _write(off, [_off(), _off()])
    consume = _guard("bridge_result_consumed", event_id="delivered")
    _write(guard, [_guard("zero_step_read_overwritten"), consume, consume])
    before = report()
    assert before["realized_savings"]["s_in_realized_tokens"] == 1000
    assert before["realized_savings"]["delta_c_realized_tokens"] == 2000

    # One union: [101,120] U [110,160] => [101,160] => 60/100.
    _write(guard, [_reread(81, 120), _reread(110, 160), _reread(110, 160), _reread(230, 280)])
    partial = report()
    r = partial["realized_savings"]
    assert r["s_in_gross_tokens"] == 1000
    assert r["s_in_clawback_tokens"] == 600
    assert r["s_in_realized_tokens"] == 400
    assert r["delta_c_gross_tokens"] == 2000
    assert r["delta_c_clawback_tokens"] == 1200
    assert r["delta_c_realized_tokens"] == 800
    assert r["clawback_events"] == r["clawback_partial_events"] == 1
    assert partial["wave8_metrics"]["input_saved"]["eta_in_pct"] == round(100 * 400 / 15400, 2)
    assert partial["wave8_metrics"]["cache_retention"]["eta_cache_pct"] == round(100 * 800 / 20800, 2)
    assert report()["realized_savings"] == r

    # A subsequent full read exhausts the remaining credit, not a second 100%.
    _write(guard, [_reread(event_id="same"), _reread(event_id="same"), _reread(event_id="replay")])
    after = report()
    full = after["realized_savings"]
    assert full["s_in_realized_tokens"] == full["delta_c_realized_tokens"] == 0
    assert full["s_in_clawback_tokens"] == 1000
    assert full["delta_c_clawback_tokens"] == 2000
    assert (full["clawback_events"], full["clawback_partial_events"]) == (1, 0)
    assert after["wave10_cpt"]["zero_step_read_audit"]["clawback_events"] == 1
    assert after["wave8_metrics"]["input_saved"]["s_in_realized_tokens"] == 0
    assert after["wave8_metrics"]["cache_retention"]["delta_c_realized_tokens"] == 0
    assert after["bridge_tokens"] == before["bridge_tokens"]
    assert after["official_agy_snapshot"] == before["official_agy_snapshot"]
    assert after["official_agy_snapshot"]["saved_over_non_mid_z_is_cross_population_ratio"] is True
    for k in ("total_cost_usd", "cost_breakdown", "cost_per_step_usd", "cost_per_session_usd"):
        assert after["wave10_cpt"][k] == before["wave10_cpt"][k]
    actual = after["wave10_cpt"]["cost_breakdown"]
    assert (actual["u_tokens"], actual["c_tokens"], actual["o_tokens"]) == (15000, 20000, 300)
    assert after["wave10_cpt"]["total_cost_usd"] == 0.0525
    assert before["realized_savings"]["s_in_clawback_tokens"] == 0
    assert "saved/non_mid_z(cross-pop)" in usage_report.render_usage_terminal(after)


@pytest.mark.parametrize("change", [
    {"task_id": "other"}, {"trace_id": "other"}, {"attempt_id": "other"},
    {"file_hash": "other"}, {"artifact_content_sha256": "edited"}, {"episode_id": 3},
    {"agy_session_id": "other"}, {"status": "error"}, {"synthetic": True},
    {"read_range": {"start_line": 201, "end_line": 204}},
    {"read_range": {"start_line": 101, "end_line": 0}},
    {"read_range": {"start_line": "?", "end_line": 200}}, {"read_range": "unknown"},
    {"ts_utc": UNTIL},
])
def test_negative_join_cases_never_claw_back(env, change):
    off, guard, report = env
    _write(off, [_off(consumed_by_agy=True)])
    _write(guard, [_reread(**change)])
    assert report()["realized_savings"]["s_in_realized_tokens"] == 1000


@pytest.mark.parametrize("mismatch", [
    {"trace_id": "different"}, {"attempt_id": "failed-retry"}, {"task_id": "other"},
    {"artifact_content_sha256": "different"}, {"file_hash": "different"},
    {"read_range": {"start_line": 1, "end_line": 30}},
    {"status": "error"}, {"consumed_by_agy": False}, {"agy_session_id": "other"},
])
def test_no_guard_promotion_from_conflicting_or_failed_delivery(env, mismatch):
    off, guard, report = env
    _write(off, [_off()])
    _write(guard, [_guard("bridge_result_consumed", **mismatch), _reread()])
    assert not any(report()["realized_savings"].values())


def test_never_credit_unconfirmed_worker_pending_or_overwrite_alone(env):
    off, guard, report = env
    worker = _off(task_id="worker")
    del worker["consumed_by_agy"]
    _write(off, [_off(), worker, _off(task_id="pending", event_type="submit"),
                 _off(task_id="error", status="error", consumed_by_agy=True)])
    _write(guard, [_guard("zero_step_read_overwritten", raw_in=1100, cond_out=100), _reread()])
    assert not any(report(include_uncollected=True)["realized_savings"].values())


def test_out_of_order_across_rotated_files_and_replayed_entry_point(env):
    off, guard, report = env
    _write(off, [_off(attempt_id="failed", raw_input_tokens_est=99999, status="error"), _off()])
    _write(guard.with_suffix(".jsonl.1"), [_reread(150, 300, event_id="p1", ts_utc="2026-05-01T09:59:00Z")])
    _write(guard, [_reread(1, 149, event_id="p2"), _reread(event_id="p1"),
                   _guard("bridge_result_consumed"), _guard("zero_step_read_overwritten")])
    result = report()
    assert result["realized_savings"]["s_in_gross_tokens"] == 1000
    assert result["realized_savings"]["s_in_clawback_tokens"] == 1000
    assert result["zero_step_read_audit"]["rereads"] == 2
    assert result["zero_step_read_audit"]["clawback_partial_events"] == 0
    proc = subprocess.run(["bash", str(ROOT / "bin" / "bridge-usage"), "--since", SINCE, "--until", UNTIL, "--json"],
                          cwd=ROOT, check=True, capture_output=True, text=True,
                          env={**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]})
    assert json.loads(proc.stdout)["realized_savings"] == result["realized_savings"]


def test_legacy_join_via_overwrite_path_alias_and_daily_cache(env):
    off, guard, report = env
    legacy = {k: v for k, v in _off().items() if k not in ("trace_id", "attempt_id", "file_hash", "read_range", "episode_id")}
    _write(off, [legacy])
    common = {"ts_utc": AT, "episode_id": 7, "session_hash": "guard-filename-hash"}
    _write(guard, [
        {**common, "event": "zero_step_read_reread", "file_hash": "path-hash", "raw_bytes": 12000},
        {**common, "event": "bridge_result_consumed", "agy_session_id": SID, "artifact_content_sha256": "content-sha"},
        {**common, "event": "zero_step_read_overwritten", "file_hash": "path-hash", "artifact_content_sha256": "content-sha"},
    ])
    exact = report()["realized_savings"]
    assert exact["s_in_gross_tokens"] == exact["s_in_clawback_tokens"] == 1000
    cold = usage_report.build_usage_report(off.parent, days=0)
    analytics._CACHES["uday"].clear()
    warm = usage_report.build_usage_report(off.parent, days=0)
    assert cold["realized_savings"] == warm["realized_savings"] == exact
    _write(guard, [{**common, "event": "zero_step_read_reread", "episode_id": 8, "file_hash": "path-hash"},
                   {**common, "event": "bridge_result_consumed", "agy_session_id": SID, "artifact_content_sha256": "content-sha"},
                   {**common, "event": "zero_step_read_overwritten", "file_hash": "path-hash", "artifact_content_sha256": "content-sha"}], "w")
    # Same number of events, new episode: no stale memoized clawback.
    assert report()["realized_savings"]["s_in_realized_tokens"] == 1000


def test_full_digest_read_observed_and_rich_swarm_refs(env):
    off, guard, report = env
    logged = analytics.record_event(off.parent, event_type="collect", raw_input_tokens_est=1100,
                                    condensed_result_tokens_est=100, consumed_by_agy=False,
                                    **{**KEY, "read_range": "full"})
    logged["ts_utc"] = AT
    _write(off, [logged], "w")
    _write(guard, [
        {"event": "swarm_digest_inlined", "ts_utc": AT, "agy_session_id": SID, "episode_id": 2,
         "digest_refs": [{**KEY, "read_range": "full"}], "task_ids": ["task"], "file_shas": ["content-sha"]},
        _guard("read_observed", raw_bytes=3000, total_lines=200),
        _guard("read_observed", raw_bytes=0, read_range="full"),
    ])
    result = report()
    assert result["realized_savings"]["s_in_clawback_tokens"] == 500
    assert result["realized_savings"]["delta_c_realized_tokens"] == 1000
    assert len(analytics.summarize_guard_funnel_auto_triggers(off.parent)["consumed_refs"]) == 1


def test_holdout_requires_both_minima_per_arm_and_no_outcome_strata(tmp_path):
    tel, brain = tmp_path / "telemetry", tmp_path / "brain"
    guard = tel / "guard_funnel.jsonl"
    for arm in ("control_holdout", "treatment"):
        for i in range(30 if arm == "treatment" else 29):
            sid = f"common-prefix-{arm}-{i}"
            n = 4 if i < (10 if arm == "treatment" else 13) else 3
            _write(_tx(brain, sid), [_step(j, u=2000 if arm == "treatment" else 10000) for j in range(n)])
            _write(guard, [{"event": "session_arm_assigned", "wave10_arm": arm, "agy_session_id": sid,
                            "ts_utc": SINCE, "pre_dispatch_strata": {"model_tier": "neon", "task_type": "review"}},
                           {"event": "bridge_run", "wave10_arm": arm, "agy_session_id": sid, "ts_utc": AT,
                            "complexity_bucket": "post-hoc", "task_type": "post-outcome"}])

    def holdout():
        return usage_report.compute_wave10_cpt_diagnostics(brain, telemetry_dir=tel)["holdout_ab"]

    h = holdout()
    assert h["control_holdout"]["steps"] == 100
    assert h["control_holdout"]["sessions"] == 29
    assert h["sample_adequate"] is False
    assert h["eta_net_per_step_pct"] is h["eta_net_per_session_pct"] is None
    sid = "common-prefix-control_holdout-29"
    _write(guard, [{"event": "session_arm_assigned", "wave10_arm": "control_holdout", "agy_session_id": sid,
                    "ts_utc": SINCE}])
    _write(_tx(brain, sid), [_step()])
    _write(_tx(brain, "common-prefix-control_holdout-0"), [_step(), _step(1)], "w")
    h = holdout()
    assert h["control_holdout"]["steps"] == 99
    assert h["sample_adequate"] is False
    assert h["status"] == "insufficient_sample" and h["deprecated_imbalanced"] is True
    _write(_tx(brain, sid), [_step(1)])
    h = holdout()
    assert h["control_holdout"]["steps"] == h["treatment"]["steps"] == 100
    assert h["sample_adequate"] is True and h["deprecated_imbalanced"] is False
    assert h["eta_net_per_step_pct"] > 0 and h["eta_net_per_session_pct"] > 0
    dims = h["pre_dispatch_strata"]
    assert set(dims) == {"task_type", "input_size_bucket", "model_tier", "complexity_bucket"}
    assert dims["task_type"]["review"]["treatment"] == 30
    assert dims["model_tier"]["unknown"]["control_holdout"] == 1
    assert set(dims["complexity_bucket"]) == {"unknown"}


def test_replayed_delivery_does_not_move_cache_epoch_or_credit_pending_rows(env):
    off, guard, report = env
    _write(off, [_off(consumed_by_agy=True, event_id="original")])
    expected = report()["realized_savings"]
    assert expected["delta_c_gross_tokens"] == 2000
    _write(off, [
        _off(consumed_by_agy=True, event_id="replayed", ts_utc="2026-05-01T10:00:02Z"),
        _off(consumed_by_agy=True, task_id="submit", event_type="submit", artifact_content_sha256="pending"),
        _off(consumed_by_agy=True, task_id="no-meter", condensed_result_tokens_est=0, artifact_content_sha256="unmetered"),
    ])
    _write(guard, [_guard("bridge_result_consumed", task_id="submit", artifact_content_sha256="pending")])
    assert report(include_uncollected=True)["realized_savings"] == expected


def test_unlinked_guard_only_credit_requires_metering_stable_identity_and_no_filters(env):
    _, guard, report = env
    _write(guard, [_guard("bridge_result_consumed", raw_in=1100, cond_out=100, trace_id="")])
    assert not any(report()["realized_savings"].values())
    _write(guard, [_guard("bridge_result_consumed", raw_in=1100, cond_out=100)] * 2)
    gross = report()["realized_savings"]
    assert gross["s_in_gross_tokens"] == 1000
    assert gross["delta_c_gross_tokens"] == 2000
    assert not any(report(channel_filter="local-llm")["realized_savings"].values())


def test_no_transcript_retains_unknown_actuals_and_no_claim_for_unbounded_denominator(env, tmp_path):
    off, guard, report = env
    _write(off, [_off(consumed_by_agy=True, read_range="full")])
    _write(guard, [_reread(1, 10)])
    result = report(brain_dir=tmp_path / "missing")
    assert result["wave10_cpt"] is None
    assert result["wave8_metrics"]["input_saved"]["u_actual_tokens"] is None
    assert result["wave8_metrics"]["cache_retention"]["c_actual_tokens"] is None
    assert result["realized_savings"]["s_in_clawback_tokens"] == 0
    _write(guard, [_reread()])
    assert report(brain_dir=tmp_path / "missing")["realized_savings"]["s_in_realized_tokens"] == 0
