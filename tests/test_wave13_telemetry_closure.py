"""Wave 13.1 telemetry closure tests: SessionStart holdout bucketing, strict deny_followup_audit, and Multi-Host savings."""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import usage_report

GUARD_PATH = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "agy_guard.py"


def _load_guard():
    spec = importlib.util.spec_from_file_location("agy_guard_w13_1_test", GUARD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_w13_1_session_start_logs_holdout_arm_once_including_subagents(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "home" / ".config" / "agy-gemini-bridge"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True, exist_ok=True)
    tel_dir = tmp_path / "telemetry"
    tel_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "guard.json").write_text(
        json.dumps({"mode": "hybrid", "autopilot": True, "wave10_holdout_pct": 15}),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(b_root))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tel_dir))
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.delenv("AGY_DISABLE_BRIDGE_GUARD_HOOK", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_GUARD_MODE", raising=False)

    g = _load_guard()
    sub_payload = {
        "conversationId": "sub_sess_999",
        "parentConversationId": "root_sess_001",
        "agentType": "worker",
        "cwd": str(tmp_path),
    }
    g.evaluate_hook("agy", "SessionStart", sub_payload)
    # Subsequent PreInvocation must not emit duplicate session_arm_assigned
    g.evaluate_hook("agy", "PreInvocation", {**sub_payload, "lastUserInput": "check tests"})

    lines = [json.loads(ln) for ln in (tel_dir / "guard_funnel.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    arm_evs = [e for e in lines if e.get("event") == "session_arm_assigned"]
    assert len(arm_evs) == 1
    assert arm_evs[0]["agy_session_id"] == "sub_sess_999"
    assert arm_evs[0]["wave10_arm"] in ("treatment", "control_holdout")


def test_w13_1_deny_audit_excludes_soft_budget_nudge_and_holdout_joins_pre_window_arm(tmp_path):
    brain = tmp_path / "brain"
    tel = tmp_path / "telemetry"
    tel.mkdir(parents=True, exist_ok=True)
    sdir = brain / "sess_long" / ".system_generated" / "logs"
    sdir.mkdir(parents=True, exist_ok=True)
    tx_events = [
        {"type": "PLANNER_RESPONSE", "created_at": "2026-12-10T10:00:00Z", "model": "gemini-4-hydrogen-high", "input_tokens": 5000, "cache_read_tokens": 60000, "output_tokens": 400, "tool_calls": []},
        # Soft advisory budget nudge (NOT a hard deny)
        {"type": "GENERIC", "created_at": "2026-12-10T10:00:10Z", "content": "[agy-guard] Cumulative context budget reached (400L). Consider bridge_run."},
        {"type": "PLANNER_RESPONSE", "created_at": "2026-12-10T10:00:20Z", "model": "gemini-4-hydrogen-high", "input_tokens": 3000, "cache_read_tokens": 65000, "output_tokens": 400, "tool_calls": [{"name": "run_command", "arguments": {"CommandLine": "cat foo.py"}}]},
        # Genuine hard block
        {"type": "GENERIC", "created_at": "2026-12-10T10:00:30Z", "content": "[agy-guard] Extreme unbounded read blocked (huge.log: 200 KiB >= 120 KiB)."},
        {"type": "PLANNER_RESPONSE", "created_at": "2026-12-10T10:00:40Z", "model": "gemini-4-hydrogen-high", "input_tokens": 3000, "cache_read_tokens": 68000, "output_tokens": 400, "tool_calls": [{"name": "mcp_agy-gemini-bridge_bridge_run", "arguments": {"prompt": "summarize"}}]},
    ]
    (sdir / "transcript.jsonl").write_text("\n".join(json.dumps(e) for e in tx_events) + "\n", encoding="utf-8")

    # Arm was logged 2 hours BEFORE the query window (08:00Z vs window 09:55Z..10:05Z)
    funnel = [
        {"ts_utc": "2026-12-10T08:00:00Z", "event": "session_arm_assigned", "agy_session_id": "sess_long", "wave10_arm": "control_holdout"},
        {"ts_utc": "2026-12-10T10:00:15Z", "platform": "opencode", "event": "opencode_tool_compacted", "raw_bytes": 102400, "compacted_bytes": 10240},
        {"ts_utc": "2026-12-10T10:00:25Z", "platform": "opencode", "event": "opencode_sidecar_digest_hit", "raw_bytes": 51200, "compacted_bytes": 2560},
        {"ts_utc": "2026-12-10T10:00:35Z", "platform": "pi", "event": "pi_tool_compacted", "raw_bytes": 40960, "compacted_bytes": 4096},
    ]
    (tel / "guard_funnel.jsonl").write_text("\n".join(json.dumps(e) for e in funnel) + "\n", encoding="utf-8")

    since_ts = usage_report._parse_iso_epoch("2026-12-10T09:55:00Z")
    until_ts = usage_report._parse_iso_epoch("2026-12-10T10:05:00Z")
    w10 = usage_report.compute_wave10_cpt_diagnostics(brain, since_ts=since_ts, until_ts=until_ts, telemetry_dir=tel)
    assert w10 is not None
    # Soft advisory nudge ignored; only genuine blocked event counted
    assert w10["deny_followup_audit"]["total_denies"] == 1
    assert w10["deny_followup_audit"]["followed_bridge"] == 1
    assert w10["deny_followup_audit"]["bypassed_via_shell_read"] == 0
    # Pre-window arm assignment properly joined
    assert w10["holdout_ab"]["control_holdout"]["sessions"] == 1
    assert w10["holdout_ab"]["unassigned"]["sessions"] == 0

    mhs = usage_report._summarize_multi_host_savings(tel, since_ts=since_ts, until_ts=until_ts)
    assert mhs["total_events"] == 3
    assert mhs["by_host"]["opencode"]["compactions"] == 1
    assert mhs["by_host"]["opencode"]["sidecar_hits"] == 1
    assert mhs["by_host"]["pi"]["compactions"] == 1
    assert mhs["saved_bytes"] == (102400 - 10240) + (51200 - 2560) + (40960 - 4096)
