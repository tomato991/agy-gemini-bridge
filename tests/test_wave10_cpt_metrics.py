"""Wave 10 CPT real-USD ledger, fine-gap miss, 50K eviction, thinking-switch, and deny-bypass tests."""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import usage_report


def test_w10_cpt_ledger_and_probes(tmp_path):
    brain = tmp_path / "brain"
    sdir = brain / "sess_alpha" / ".system_generated" / "logs"
    sdir.mkdir(parents=True, exist_ok=True)
    tx = sdir / "transcript.jsonl"
    events = [
        # Step 1: cold neon-medium
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-10T02:00:00Z",
            "model": "gemini-4-neon-medium",
            "input_tokens": 120000,
            "cache_read_tokens": 0,
            "output_tokens": 1000,
            "tool_calls": [],
        },
        # Step 2: clean cached hit (+20s)
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-10T02:00:20Z",
            "model": "gemini-4-neon-medium",
            "input_tokens": 3000,
            "cache_read_tokens": 120000,
            "output_tokens": 1000,
            "tool_calls": [],
        },
        # Step 3: thinking switch medium -> xhigh (+15s) busts cache!
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-10T02:00:35Z",
            "model": "gemini-4-neon-xhigh",
            "input_tokens": 124000,
            "cache_read_tokens": 0,
            "output_tokens": 1000,
            "tool_calls": [],
        },
        # Guard deny between step 3 and 4 -> shell bypass
        {
            "type": "GENERIC",
            "created_at": "2026-12-10T02:00:40Z",
            "content": "[agy-guard] deny: read budget reached",
        },
        # Step 4: clean hit after deny (+70s -> 60-75s miss!) with shell bypass
        {
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-10T02:01:45Z",
            "model": "gemini-4-neon-xhigh",
            "input_tokens": 125000,
            "cache_read_tokens": 0,
            "output_tokens": 1000,
            "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "sed -n '1,200p' foo.py"}}],
        },
    ]
    tx.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    res = usage_report.compute_wave10_cpt_diagnostics(
        brain,
        since_ts=usage_report._parse_iso_epoch("2026-12-10T01:59:00Z"),
        until_ts=usage_report._parse_iso_epoch("2026-12-10T02:10:00Z"),
    )
    assert res is not None
    assert res["window_steps"] == 4
    assert res["sessions_count"] == 1
    cb = res["cost_breakdown"]
    assert cb["u_tokens"] == 372000
    assert cb["c_tokens"] == 120000
    assert cb["o_tokens"] == 4000
    assert abs(cb["u_usd"] - (0.372 * 3.0)) < 1e-3
    assert abs(cb["c_usd"] - (0.120 * 0.15)) < 1e-3
    assert abs(cb["o_usd"] - (0.004 * 15.0)) < 1e-3
    assert res["miss_by_gap_fine"]["0-30s"]["tot"] == 2
    assert res["miss_by_gap_fine"]["0-30s"]["miss"] == 1
    assert res["miss_by_gap_fine"]["60-75s"]["tot"] == 1
    assert res["miss_by_gap_fine"]["60-75s"]["miss"] == 1
    assert res["thinking_switch_miss"]["medium_to_xhigh"]["tot"] == 1
    assert res["thinking_switch_miss"]["medium_to_xhigh"]["miss"] == 1
    assert res["thinking_switch_miss"]["medium_to_xhigh"]["p_miss_pct"] == 100.0
    da = res["deny_followup_audit"]
    assert da["total_denies"] == 1
    assert da["bypassed_via_shell_read"] == 1
    assert da["shell_bypass_pct"] == 100.0


def test_w10_holdout_ab_and_zero_step_reread_audit(tmp_path):
    brain = tmp_path / "brain"
    tel = tmp_path / "telemetry"
    tel.mkdir(parents=True, exist_ok=True)
    for sid, model, in_t in (("sess_treat", "gemini-4-hydrogen-high", 10000), ("sess_ctrl", "gemini-4-neon-xhigh", 20000)):
        sdir = brain / sid / ".system_generated" / "logs"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "transcript.jsonl").write_text(
            json.dumps({
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-10T02:05:00Z",
                "model": model,
                "input_tokens": in_t,
                "cache_read_tokens": 50000,
                "output_tokens": 500,
                "tool_calls": [],
            }) + "\n",
            encoding="utf-8",
        )
    funnel = [
        {"ts_utc": "2026-12-10T02:04:00Z", "event": "session_arm_assigned", "agy_session_id": "sess_treat", "wave10_arm": "treatment"},
        {"ts_utc": "2026-12-10T02:04:00Z", "event": "session_arm_assigned", "agy_session_id": "sess_ctrl", "wave10_arm": "control_holdout"},
        {"ts_utc": "2026-12-10T02:05:10Z", "event": "zero_step_read_overwritten", "agy_session_id": "sess_treat", "wave10_arm": "treatment"},
        {"ts_utc": "2026-12-10T02:05:20Z", "event": "zero_step_read_overwritten", "agy_session_id": "sess_treat", "wave10_arm": "treatment"},
        {"ts_utc": "2026-12-10T02:05:30Z", "event": "zero_step_read_reread", "agy_session_id": "sess_treat", "wave10_arm": "treatment"},
    ]
    (tel / "guard_funnel.jsonl").write_text("\n".join(json.dumps(x) for x in funnel) + "\n", encoding="utf-8")

    res = usage_report.compute_wave10_cpt_diagnostics(
        brain,
        since_ts=usage_report._parse_iso_epoch("2026-12-10T02:00:00Z"),
        until_ts=usage_report._parse_iso_epoch("2026-12-10T02:10:00Z"),
        telemetry_dir=tel,
    )
    assert res is not None
    hab = res["holdout_ab"]
    assert hab["treatment"]["sessions"] == 1
    assert hab["control_holdout"]["sessions"] == 1
    assert hab["sample_adequate"] is False
    assert hab["status"] == "insufficient_sample"
    assert hab["deprecated_imbalanced"] is True
    assert hab["eta_net_per_step_pct"] is None
    assert hab["eta_net_per_session_pct"] is None
    zsa = res["zero_step_read_audit"]
    assert zsa["overwritten"] == 2
    assert zsa["rereads"] == 1
    assert zsa["reread_rate_pct"] == 50.0
