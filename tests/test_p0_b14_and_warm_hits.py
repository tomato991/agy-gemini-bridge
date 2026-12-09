#!/usr/bin/env python3
"""Regression tests for B14 soft-error detection, unsubmitted blank /app fast-fail, and X3 warm hits."""
from __future__ import annotations

import ast
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import analytics  # noqa: E402
import bridge  # noqa: E402
import usage_report  # noqa: E402
import web_relay  # noqa: E402


def _make_fake_harness_bin(tmp_path: Path, payload: Dict[str, Any], name: str = "fake-harness") -> Path:
    script_path = tmp_path / name
    encoded = json.dumps(payload, ensure_ascii=False)
    script_path.write_text(
        f"#!/usr/bin/env python3\n"
        f"import sys\n"
        f"sys.stdin.read()\n"
        f"print('AGY_RELAY_RESULT_JSON:' + {encoded!r}, flush=True)\n",
        encoding="utf-8",
    )
    script_path.chmod(0o755)
    return script_path


# ---------------------------------------------------------------------------
# B14: Upstream Soft-Error Detection & Cascade / Non-Pooling
# ---------------------------------------------------------------------------


def test_b14_is_upstream_soft_error_text_precision_and_length_bound() -> None:
    soft_samples = (
        "I seem to be encountering an error. Can I try something else for you?",
        "# Result: blind_audit_20261207_100446_dde94f\n\nI seem to be encountering an error. Can I try something else for you?",
        "## Error\n> There was an error generating a response.",
        "An error occurred while generating the output.",
        "I'm not able to help with that right now.",
        "Unable to process your request.",
        "Sorry, something went wrong.",
        "I encountered an error doing what you asked.",
    )
    for sample in soft_samples:
        assert web_relay.is_upstream_soft_error_text(sample) is True, f"Missed soft error: {sample!r}"

    assert web_relay.is_upstream_soft_error_text("") is False
    assert web_relay.is_upstream_soft_error_text("   \n# Result: t1\n  ") is False

    # Long (>280 chars stripped) code review quoting the exact error phrase MUST NOT false-positive.
    long_review = (
        "# Result: blind_audit_long\n\n"
        "## Root Cause Analysis\n"
        "In production, Gemini returned the short refusal "
        '"I seem to be encountering an error. Can I try something else for you?" '
        "and web_relay marked it ok instead of cascading. We fixed the DOM probe and added a strict "
        "length-bounded Python check so multi-paragraph audit answers quoting that string remain valid "
        "and never trigger false-positive upstream_error retries across fallback models."
    )
    assert len(long_review) > 300
    assert web_relay.is_upstream_soft_error_text(long_review) is False


def test_b14_harness_script_cascades_and_never_pools_warm_tab_on_soft_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_relay.os, "getuid", lambda: 99999981)
    monkeypatch.setattr(web_relay.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("AGY_BRIDGE_WARM_TABS_MAX", "2")
    monkeypatch.delenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", raising=False)

    assert web_relay.register_warm_tab(
        "warm-b14-tab",
        url="https://gemini.google.com/u/1/app",
        account_idx=1,
        live_target_ids=["warm-b14-tab"],
        now=1000.0,
    )

    script = web_relay._build_browser_harness_relay_script(
        task_id="t_b14_soft",
        task_text="Audit this repo",
        gemini_url="https://gemini.google.com/u/1/app",
        candidates=["4 Neon", "4 Carbon", "4 Hydrogen"],
        thinking="XHigh",
        timeout=180,
    )
    ast.parse(script)

    # Verify all B14 phrases are present in both browser-harness and ego-browser scripts.
    ego_js = web_relay._build_ego_browser_relay_script(
        task_id="t_b14_ego",
        task_text="Audit this repo",
        attachments=[],
        assets_out_dir="",
        gemini_url="https://gemini.google.com/u/1/app",
        candidates=["4 Neon", "4 Carbon", "4 Hydrogen"],
        thinking="XHigh",
        timeout=180,
    )
    for phrase in (
        "i seem to be encountering an error",
        "can i try something else for you",
        "there was an error generating",
        "an error occurred while generating",
        "i'm not able to help with that right now",
        "unable to process your request",
    ):
        assert phrase in script
        assert phrase in ego_js

    node_bin = shutil.which("node")
    if node_bin:
        js_file = tmp_path / "ego_b14_check.mjs"
        js_file.write_text(ego_js, encoding="utf-8")
        proc = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10, check=False)
        assert proc.returncode == 0, proc.stderr

    # Case 1: probe_expr misses soft error on every model, post-extraction check catches it ->
    # cascades through all 3 models, emits ok=False, closes tab, never returns to warm pool.
    clock = {"t": 100.0}
    models_tried: List[str] = []
    cdp_calls: List[tuple[str, dict]] = []
    soft_msg = "I seem to be encountering an error. Can I try something else for you?"

    def fake_js(expr: str) -> Any:
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "signinVis" in expr:
            return {"signinVis": False, "url": "https://gemini.google.com/u/1/app", "readyState": "complete", "hasBox": True, "hasModeBtn": True}
        if "new-chat-button" in expr:
            return True
        if "boxVis" in expr and "modeVis" in expr:
            return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 10}
        if "isStopActive" in expr and "stopActive" not in expr:
            return False
        if expr.strip() == "document.querySelectorAll('model-response').length":
            return 0
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return models_tried[-1] if models_tried else "4 Neon"
        if "const allowBare" in expr:
            for cand in ("4 Neon", "4 Carbon", "4 Hydrogen"):
                if cand.lower() in expr:
                    models_tried.append(cand)
                    return cand
            return ""
        if "execCommand" in expr or "Send message" in expr or ("model-response" in expr and "empty ||" in expr):
            return True
        if "stopActive" in expr and "imgCnt" in expr:
            return {
                "count": 1,
                "activeIdx": 0,
                "stopActive": False,
                "hasSpinner": False,
                "err": False,
                "len": len(soft_msg),
                "imgCnt": 0,
                "svgCnt": 0,
                "sig": f"{len(soft_msg)}:0:0:{soft_msg}",
                "unclosedFence": False,
                "href": "https://gemini.google.com/u/1/app/soft123",
            }
        if "window.__agyResp =" in expr:
            return len(soft_msg)
        if "window.__agyResp.slice(" in expr:
            return soft_msg
        if expr.strip() == "location.href":
            return "https://gemini.google.com/u/1/app/soft123"
        return ""

    def fake_cdp(method: str, **params: Any) -> Any:
        cdp_calls.append((method, params))
        if method == "Target.getTargets":
            return {"targetInfos": [{"targetId": "warm-b14-tab"}]}
        if method == "Target.createTarget":
            return {"targetId": "fresh-b14-tab"}
        if method == "Target.attachToTarget":
            return {"sessionId": f"sess-{params.get('targetId')}"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    out = io.StringIO()
    ns = {
        "list_tabs": lambda include_chrome=False: [],
        "current_tab": lambda: {},
        "cdp": fake_cdp,
        "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s)),
    }
    with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch(
        "time.sleep", return_value=None
    ), mock.patch.object(web_relay.time, "time", return_value=1100.0):
        exec(compile(script, "<b14_soft_test>", "exec"), ns, ns)

    parsed = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed is not None
    assert parsed["ok"] is False
    assert models_tried == ["4 Neon", "4 Carbon", "4 Hydrogen"]
    assert any(m == "Target.closeTarget" and p.get("targetId") == "warm-b14-tab" for m, p in cdp_calls)
    assert web_relay.acquire_warm_tab(account_idx=1, live_target_ids=["warm-b14-tab"], now=1200.0) is None


def test_b14_python_defense_in_depth_rejects_soft_error_and_prevents_ok_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    soft_payload = {
        "ok": True,
        "result_md": "I seem to be encountering an error. Can I try something else for you?",
        "selected_model": "4 Neon",
        "fallback_used": False,
        "warm_pool": True,
        "latency_s": 78.2,
        "saved_assets": [],
        "chat_url": "https://gemini.google.com/u/1/app/badsoft",
    }
    fake_bin = _make_fake_harness_bin(tmp_path, soft_payload, name="fake-harness-soft")
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_HARNESS", str(fake_bin))
    monkeypatch.setenv("AGY_BRIDGE_LAUNCH_PACE_SECONDS", "0")
    monkeypatch.setattr(web_relay, "CIRCUIT_BREAKER_COOLDOWN_SECONDS", 0.0)

    b_root = tmp_path / "bridge_work"
    t_dir = tmp_path / "telemetry"
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(t_dir))

    with pytest.raises(web_relay.WebRelayError, match="soft error"):
        web_relay.relay_via_browser_harness(
            "t_b14_py",
            "Analyze architecture",
            gemini_url="https://gemini.google.com/u/1/app",
            bridge_root=b_root,
        )

    assert bridge.main(["init", "--bridge-root", str(b_root), "--no-sync"]) == 0
    capsys.readouterr()
    rc = bridge.main([
        "run",
        "--bridge-root", str(b_root),
        "--no-sync",
        "--mode", "browser-harness",
        "--model", "4 Neon",
        "--thinking", "XHigh",
        "--instructions", "Audit this codebase thoroughly.",
    ])
    assert rc != 0
    err_out = capsys.readouterr().err
    assert "soft error" in err_out
    assert "4 Hydrogen" in err_out
    assert "4 Carbon" not in err_out

    events_file = t_dir / "offload_events.jsonl"
    if events_file.is_file():
        ok_events = [
            json.loads(line)
            for line in events_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line).get("status") == "ok"
        ]
        assert ok_events == []


# ---------------------------------------------------------------------------
# Unsubmitted Blank /app Fast-Fail & Safety
# ---------------------------------------------------------------------------


def test_unsubmitted_blank_helper_decisions_and_b11_safety() -> None:
    base_kw: Dict[str, Any] = {
        "href_or_path": "https://gemini.google.com/u/1/app",
        "response_count": 0,
        "initial_count": 0,
        "stop_active": False,
        "has_spinner": False,
        "response_len": 0,
        "submit_retry_used": False,
    }
    assert web_relay.should_retry_unsubmitted_blank(elapsed_since_send_s=74.9, **base_kw) == "none"
    assert web_relay.should_retry_unsubmitted_blank(elapsed_since_send_s=75.0, editor_has_text=True, **base_kw) == "retry_send"
    assert web_relay.should_retry_unsubmitted_blank(elapsed_since_send_s=75.0, editor_has_text=False, **base_kw) == "fast_fail"
    assert web_relay.should_retry_unsubmitted_blank(
        elapsed_since_send_s=85.0, **{**base_kw, "submit_retry_used": True}
    ) == "none"
    assert web_relay.should_retry_unsubmitted_blank(
        elapsed_since_send_s=95.0, **{**base_kw, "submit_retry_used": True}
    ) == "fast_fail"

    # B31: On bare /app with 0 responses and 0 len, stop_active/has_spinner suppress ONLY while elapsed < 95.0s;
    # at >= 95.0s they must fast_fail, while active turn (response_count > initial_count), non-empty len, or /app/<cid> stay "none".
    assert web_relay.should_retry_unsubmitted_blank(elapsed_since_send_s=94.9, **{**base_kw, "stop_active": True}) == "none"
    assert web_relay.should_retry_unsubmitted_blank(elapsed_since_send_s=94.9, **{**base_kw, "has_spinner": True}) == "none"
    assert web_relay.should_retry_unsubmitted_blank(elapsed_since_send_s=95.0, **{**base_kw, "stop_active": True}) == "fast_fail"
    assert web_relay.should_retry_unsubmitted_blank(elapsed_since_send_s=140.0, **{**base_kw, "has_spinner": True}) == "fast_fail"
    assert web_relay.should_retry_unsubmitted_blank(elapsed_since_send_s=140.0, **{**base_kw, "response_count": 1, "stop_active": True}) == "none"
    assert web_relay.should_retry_unsubmitted_blank(elapsed_since_send_s=140.0, **{**base_kw, "response_len": 12}) == "none"
    assert web_relay.should_retry_unsubmitted_blank(
        elapsed_since_send_s=140.0, **{**base_kw, "href_or_path": "https://gemini.google.com/u/1/app/abc123def", "stop_active": True}
    ) == "none"


def test_unsubmitted_blank_harness_retries_at_75s_and_fast_fails_at_95s(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wave 9: bare /app blank turn retries Send at 0.6*ttft_s (27s) and fast-fails at ttft_s-1 (44s)."""
    for k in ("AGY_BRIDGE_TTFT_S", "AGY_BRIDGE_STREAM_IDLE_S", "AGY_BRIDGE_MAX_WALL_S", "AGY_BRIDGE_FORCE_STREAM_GRACE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", "0")
    script = web_relay._build_browser_harness_relay_script(
        task_id="t_blank_ff",
        task_text="Large 45KB prompt",
        gemini_url="https://gemini.google.com/u/1/app",
        candidates=["4 Neon"],
        thinking="XHigh",
        timeout=420,
    )

    clock = {"t": 0.0}
    send_clicks = {"n": 0}

    def fake_js(expr: str) -> Any:
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "signinVis" in expr:
            return {"signinVis": False, "url": "https://gemini.google.com/u/1/app", "readyState": "complete", "hasBox": True, "hasModeBtn": True}
        if "boxVis" in expr and "modeVis" in expr:
            return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 10}
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return "4 Neon"
        if ")().clickSendButton()" in expr:
            send_clicks["n"] += 1
            return True
        if "hasText" in expr and "ql-editor" in expr:
            return {"found": True, "hasText": True}
        if expr.strip() == "document.querySelectorAll('model-response').length":
            return 0
        if "execCommand" in expr or "rich-textarea div[role=\"textbox\"]" in expr:
            return True
        if "stopActive" in expr and "imgCnt" in expr:
            return {
                "count": 0,
                "activeIdx": -1,
                "stopActive": False,
                "hasSpinner": False,
                "err": False,
                "len": 0,
                "imgCnt": 0,
                "svgCnt": 0,
                "sig": "",
                "unclosedFence": False,
                "href": "https://gemini.google.com/u/1/app",
            }
        return ""

    def fake_cdp(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-blank"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-blank"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    out = io.StringIO()
    ns = {
        "list_tabs": lambda include_chrome=False: [],
        "current_tab": lambda: {},
        "cdp": fake_cdp,
        "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s)),
    }
    with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch(
        "time.sleep", return_value=None
    ):
        exec(compile(script, "<blank_fast_fail>", "exec"), ns, ns)

    parsed = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed is not None
    assert parsed["ok"] is False
    assert "submit_not_accepted" in parsed["error"]
    assert send_clicks["n"] == 2
    assert 44.0 <= clock["t"] <= 55.0


def test_unsubmitted_blank_never_triggers_when_stop_active_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", "0")
    script = web_relay._build_browser_harness_relay_script(
        task_id="t_b11_think_safe",
        task_text="Deep thinking prompt",
        gemini_url="https://gemini.google.com/u/1/app",
        candidates=["4 Neon"],
        thinking="XHigh",
        timeout=180,
    )
    clock = {"t": 0.0}
    send_clicks = {"n": 0}
    final_md = "# Result: t_b11_think_safe\n\nDeep thinking completed safely."

    def fake_js(expr: str) -> Any:
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "signinVis" in expr:
            return {"signinVis": False, "url": "https://gemini.google.com/u/1/app", "readyState": "complete", "hasBox": True, "hasModeBtn": True}
        if "boxVis" in expr and "modeVis" in expr:
            return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 10}
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return "4 Neon"
        if ")().clickSendButton()" in expr:
            send_clicks["n"] += 1
            return True
        if expr.strip() == "document.querySelectorAll('model-response').length":
            return 0
        if "execCommand" in expr or 'rich-textarea div[role="textbox"]' in expr:
            return True
        if "stopActive" in expr and "imgCnt" in expr:
            if clock["t"] < 85.0:
                return {
                    "count": 0,
                    "activeIdx": -1,
                    "stopActive": True,
                    "hasSpinner": False,
                    "err": False,
                    "len": 0,
                    "imgCnt": 0,
                    "svgCnt": 0,
                    "sig": "",
                    "unclosedFence": False,
                    "href": "https://gemini.google.com/u/1/app",
                }
            if clock["t"] < 110.0:
                return {
                    "count": 1,
                    "activeIdx": 0,
                    "stopActive": True,
                    "hasSpinner": False,
                    "err": False,
                    "len": 0,
                    "imgCnt": 0,
                    "svgCnt": 0,
                    "sig": "",
                    "unclosedFence": False,
                    "href": "https://gemini.google.com/u/1/app/think123",
                }
            return {
                "count": 1,
                "activeIdx": 0,
                "stopActive": False,
                "hasSpinner": False,
                "err": False,
                "len": len(final_md),
                "imgCnt": 0,
                "svgCnt": 0,
                "sig": f"{len(final_md)}:0:0:{final_md}",
                "unclosedFence": False,
                "href": "https://gemini.google.com/u/1/app/think123",
            }
        if "window.__agyResp =" in expr:
            return len(final_md)
        if "window.__agyResp.slice(" in expr:
            return final_md
        if expr.strip() == "location.href":
            return "https://gemini.google.com/u/1/app/think123"
        return ""

    def fake_cdp(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-think"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-think"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    out = io.StringIO()
    ns = {
        "list_tabs": lambda include_chrome=False: [],
        "current_tab": lambda: {},
        "cdp": fake_cdp,
        "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s)),
    }
    with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch(
        "time.sleep", return_value=None
    ):
        exec(compile(script, "<b11_thinking_safe>", "exec"), ns, ns)

    parsed = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed is not None
    assert parsed["ok"] is True
    assert parsed["result_md"] == final_md
    assert send_clicks["n"] == 1


# ---------------------------------------------------------------------------
# X3: Wire warm_pool -> warm hits in Telemetry & usage_report.py
# ---------------------------------------------------------------------------


def test_x3_warm_pool_propagates_to_usage_report_warm_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm_payload = {
        "ok": True,
        "result_md": "# Result: t_x3_warm\n\nVerified warm pool propagation.",
        "selected_model": "4 Carbon",
        "fallback_used": False,
        "warm_pool": True,
        "spa_reset_used": True,
        "latency_s": 4.2,
        "saved_assets": [],
        "chat_url": "https://gemini.google.com/u/1/app/warmchat99",
    }
    fake_bin = _make_fake_harness_bin(tmp_path, warm_payload, name="fake-harness-warm")
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_HARNESS", str(fake_bin))

    b_root = tmp_path / "bridge_work"
    t_dir = tmp_path / "telemetry"
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(t_dir))

    relay_out = web_relay.relay_via_browser_harness(
        "t_x3_direct",
        "Check warm propagation",
        gemini_url="https://gemini.google.com/u/1/app",
        bridge_root=b_root,
    )
    assert relay_out["warm_pool"] is True
    assert relay_out["spa_reset_used"] is True
    assert relay_out["chat_url"] == "https://gemini.google.com/u/1/app/warmchat99"

    assert bridge.main(["init", "--bridge-root", str(b_root), "--no-sync"]) == 0
    buf = io.StringIO()
    with mock.patch.object(sys, "stdout", buf):
        rc = bridge.main([
            "run",
            "--bridge-root", str(b_root),
            "--no-sync",
            "--mode", "browser-harness",
            "--model", "4 Carbon",
            "--thinking", "Low",
            "--instructions", "Summarize warm hit telemetry wiring.",
        ])
    assert rc == 0
    run_res = json.loads(buf.getvalue())
    assert run_res["warm_pool"] is True

    rep = usage_report.build_usage_report(b_root, days=14, include_synthetic=False)
    assert rep["invocations"]["completed_tasks"] == 1
    assert rep["invocations"]["warm_pool_hits"] >= 1
    assert rep["invocations"]["warm_pool_hits"] == 1
    term = usage_report.render_usage_terminal(rep)
    assert "warm hits: 1" in term

    # Backward compatibility: legacy warm_hit field and ego-browser-warm channel also count.
    analytics.record_event(
        b_root,
        event_type="collect",
        task_id="legacy_warm_hit",
        channel="browser-harness",
        web_model="4 Carbon",
        raw_input_tokens_est=1000,
        condensed_result_tokens_est=100,
        warm_hit=True,
    )
    analytics.record_event(
        b_root,
        event_type="collect",
        task_id="legacy_ego_warm",
        channel="ego-browser-warm",
        web_model="4 Carbon",
        raw_input_tokens_est=1000,
        condensed_result_tokens_est=100,
    )
    rep2 = usage_report.build_usage_report(b_root, days=14, include_synthetic=False)
    assert rep2["invocations"]["warm_pool_hits"] == 3


def test_build_browser_harness_script_ast_parses_both_legacy_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    for val in ("0", "1"):
        monkeypatch.setenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", val)
        script = web_relay._build_browser_harness_relay_script(
            task_id=f"t_ast_{val}",
            task_text="AST verification",
            gemini_url="https://gemini.google.com/u/1/app",
            candidates=["4 Neon", "4 Carbon", "4 Hydrogen"],
            thinking="High",
            timeout=180,
        )
        ast.parse(script)
