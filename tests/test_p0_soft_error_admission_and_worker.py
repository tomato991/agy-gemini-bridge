"""Regression tests for P0 safe integrations: soft-error literal-quote exemption, bounded admission bytes + cancel reclaim, and bridge-worker fail-closed contract."""
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict

import pytest

import autopilot
import web_relay

ROOT = Path(__file__).resolve().parents[1]


def test_soft_error_whitespace_collapse_and_literal_quote_exemption() -> None:
    # 1) Normal short upstream soft error (including multi-line / extra whitespace) is caught
    assert web_relay.is_upstream_soft_error_text("Sorry, something went wrong. Could you try again?") is True
    assert web_relay.is_upstream_soft_error_text("Sorry,\n   something   went   wrong.") is True
    assert web_relay.is_upstream_soft_error_text("# Result: t1\n> Sorry, something went wrong.") is True

    # 2) Literal-quote exemption: user prompt literally mentions the phrase -> quoting it is NOT a soft error
    audit_prompt = 'Inspect web_relay.py and explain why "sorry, something went wrong" triggers retry logic.'
    assert web_relay.is_upstream_soft_error_text('The check matches "Sorry, something went wrong" in short replies.', prompt_text=audit_prompt) is False

    # 3) Mixed phrases: if reply contains a DIFFERENT soft-error phrase NOT in the prompt, still caught!
    assert web_relay.is_upstream_soft_error_text(
        "Sorry, something went wrong. I'm not able to help with that right now.",
        prompt_text=audit_prompt,
    ) is True

    # 4) Long legitimate response (>= 280 chars) is never misclassified
    long_ok = "Sorry, something went wrong " + ("analysis details " * 25)
    assert web_relay.is_upstream_soft_error_text(long_ok) is False

    # 5) ego-browser JS carries literal-quote exemption too
    js_src = web_relay._build_ego_browser_relay_script(
        task_id="t_js", task_text="Audit something went wrong", attachments=(), assets_out_dir="",
        gemini_url="https://gemini.google.com/app", candidates=["4 Hydrogen"], thinking="High", timeout=60,
    )
    assert "function isSoftErrResult(md, promptTxt = \"\")" in js_src
    assert "hits.every((p) => plow.includes(p))" in js_src
    assert "isSoftErrResult(resultMd, TASK_TEXT)" in js_src


def test_bounded_admission_byte_cap_and_cancel_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jdir = tmp_path / "jobs"
    jdir.mkdir(parents=True, exist_ok=True)
    broot = tmp_path / "bridge_work"
    broot.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_BRIDGE_MAX_INFLIGHT_BG_BYTES", "2000")
    monkeypatch.setattr(autopilot, "load_autopilot_config", lambda: {"max_concurrent_bg_jobs": 10, "max_inflight_bg_bytes": 2000})
    monkeypatch.setattr(autopilot, "check_web_circuit_breaker", lambda _br=None: {"open": False})

    # Stub Popen with a dummy alive PID (our own PID) so _reconcile_job_liveness treats the job as running
    fake_pid = os.getpid()
    fake_ticks = autopilot.proc_start_ticks(fake_pid)

    class _FakeProc:
        pid = fake_pid

        def poll(self) -> Any:
            return None

        def wait(self, timeout: float = 0.0) -> int:
            return 0

    monkeypatch.setattr(autopilot.subprocess, "Popen", lambda *a, **kw: _FakeProc())
    monkeypatch.setattr(autopilot, "proc_start_ticks", lambda _p: fake_ticks)
    monkeypatch.setattr(autopilot, "_job_pid_alive", lambda pid, ticks=None: pid == fake_pid)

    # 1) First job (1400 bytes) fits under 2000-byte inflight cap and records estimated_bytes
    r1 = autopilot.spawn_background_job(prompt="A" * 1400, source="mcp_background", bridge_root=str(broot), dedup_window_s=0)
    assert r1["dispatched"] is True
    jid1 = r1["job_id"]
    rec1 = json.loads((jdir / f"{jid1}.json").read_text(encoding="utf-8"))
    assert rec1["estimated_bytes"] == 1400

    # 2) Second non-speculative job (1000 bytes -> 2400 > 2000) fails fast with admission_byte_cap (NOT skipped=True)
    r2 = autopilot.spawn_background_job(prompt="B" * 1000, source="mcp_background", bridge_root=str(broot), dedup_window_s=0)
    assert r2["dispatched"] is False
    assert r2["reason"] == "admission_byte_cap"
    assert r2["active_bytes"] == 1400
    assert r2["request_bytes"] == 1000
    assert r2.get("skipped") is not True

    # 3) Speculative m2_hook job exceeding budget returns skipped=True + skip_reason=admission_byte_cap
    r3 = autopilot.spawn_background_job(prompt="C" * 1000, source="m2_hook", bridge_root=str(broot), dedup_window_s=0)
    assert r3["dispatched"] is False
    assert r3["skipped"] is True
    assert r3["skip_reason"] == "admission_byte_cap"

    # 4) Cancel job 1 (stub os.kill so we never signal ourselves) -> immediately reclaims BOTH slot and bytes!
    monkeypatch.setattr(autopilot.os, "kill", lambda _pid, _sig: None)
    cres = autopilot.cancel_job(jid1)
    assert cres["ok"] is True and cres["status"] == "cancelled"

    r4 = autopilot.spawn_background_job(prompt="B" * 1000, source="mcp_background", bridge_root=str(broot), dedup_window_s=0)
    assert r4["dispatched"] is True

    # 5) Comma-joined & duplicate files are flattened and deduplicated cleanly
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "a.py").write_bytes(b"x" * 300)
    (proj / "b.py").write_bytes(b"y" * 200)
    assert autopilot._estimate_bg_job_bytes("hi", files=["a.py,b.py", "a.py"], project=str(proj)) == 502

    # 6) Explicit 0 disables byte cap
    monkeypatch.setenv("AGY_BRIDGE_MAX_INFLIGHT_BG_BYTES", "0")
    assert autopilot._resolve_max_inflight_bg_bytes({"max_inflight_bg_bytes": 2000}) == 0
    r5 = autopilot.spawn_background_job(prompt="D" * 5000, source="m2_hook", bridge_root=str(broot), dedup_window_s=0)
    assert r5["dispatched"] is True


def test_bridge_worker_agent_contract_is_fail_closed_and_compliant() -> None:
    agent_p = ROOT / "plugins" / "agy-gemini-bridge" / "agents" / "bridge-worker.md"
    assert agent_p.is_file()
    txt = agent_p.read_text(encoding="utf-8")
    assert "name: bridge-worker" in txt
    assert "subagent: true" in txt
    assert "mainAgent: false" in txt
    assert "tools: [read_file]" in txt
    for req_tok in ("[FEATURE_DISABLED]", ".agy-bridge-policy.toml", "signin_required", "web_circuit_open", "UNKNOWN"):
        assert req_tok in txt
    # Zero private RPC, OAuth client secrets, or CJK/Emoji
    for forbidden in ("robinfrontend-pa", "RobinService", "GOCSPX-", "npx -y"):
        assert forbidden not in txt
    assert not re.findall(r"[\u4e00-\u9fff\U0001f300-\U0001faff]", txt)
