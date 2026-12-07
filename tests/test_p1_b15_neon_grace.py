#!/usr/bin/env python3
"""B15 regression tests for thinking-grace anchoring and 4 Neon XHigh default timeout."""
from __future__ import annotations

import ast
import io
import sys
from pathlib import Path
from typing import Any, List
from unittest import mock

import pytest

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import bridge  # noqa: E402
import web_relay  # noqa: E402


def test_b15_thinking_grace_anchors_at_grace_entry_not_send_time() -> None:
    """Silent thinking from t=0..420 must still get full thinking_grace_s after base_dl=420."""
    tr = web_relay.StreamSettleTracker(baseline_count=0)
    for t in (0.0, 10.0, 120.0, 240.0, 360.0, 419.0):
        tr.update(text="", response_count=1, stop_visible=True, now=t)

    # First grace check at base_deadline=420.0 anchors thinking_grace_start_at=420.0
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 420.0, 90.0, thinking_grace_s=180.0) is True
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 500.0, 90.0, thinking_grace_s=180.0) is True
    tr.update(text="Show thinking", response_count=1, stop_visible=True, now=599.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 599.0, 90.0, thinking_grace_s=180.0) is True
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 601.0, 90.0, thinking_grace_s=180.0) is False


def test_b15_thinking_grace_resets_when_text_starts_streaming() -> None:
    """Once text streams during thinking grace, normal stream_idle_s growth grace takes over."""
    tr = web_relay.StreamSettleTracker(baseline_count=0)
    tr.update(text="", response_count=1, stop_visible=True, now=0.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 420.0, 90.0, thinking_grace_s=180.0) is True
    assert tr.thinking_grace_start_at == pytest.approx(420.0)

    # Text begins streaming at t=470: thinking_grace_start_at clears and growth grace applies
    tr.update(text="First paragraph of answer", response_count=1, stop_visible=True, now=470.0)
    assert tr.thinking_grace_start_at is None
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 500.0, 90.0, thinking_grace_s=180.0) is True
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 559.0, 90.0, thinking_grace_s=180.0) is True

    # Further growth at t=555 then Stop disappears at t=560 -> 15s settle tail still honored
    tr.update(text="First paragraph of answer\nSecond paragraph.", response_count=1, stop_visible=False, now=555.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 565.0, 90.0, thinking_grace_s=180.0) is True
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 571.0, 90.0, thinking_grace_s=180.0) is False


def test_b15_midstream_stream_idle_strict_and_growth_extends_to_hard_deadline() -> None:
    """Once max_len > 0, stalled >stream_idle_s exits promptly while active growth within 90s extends."""
    tr = web_relay.StreamSettleTracker(baseline_count=0)
    tr.update(text="X" * 500, response_count=1, stop_visible=True, now=300.0)
    assert tr.max_len == 500
    assert tr.last_growth_at == pytest.approx(300.0)

    # Growing / within stream_idle_s=90.0 extends smoothly
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 389.0, 90.0, thinking_grace_s=180.0) is True
    tr.update(text="X" * 600, response_count=1, stop_visible=True, now=389.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 470.0, 90.0, thinking_grace_s=180.0) is True

    # Stalled > stream_idle_s=90.0 (485 - 389 = 96 > 90) exits promptly even if stop_visible=True
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr, 485.0, 90.0, thinking_grace_s=180.0) is False


def test_b15_blank_without_stop_still_expires_immediately() -> None:
    """max_len=0 and stop_visible=False (and stale last_stop_at > 15s) returns False immediately."""
    tr_never = web_relay.StreamSettleTracker(baseline_count=0)
    tr_never.update(text="", response_count=1, stop_visible=False, now=10.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_never, 12.0, 90.0) is False

    tr_stale = web_relay.StreamSettleTracker(baseline_count=0)
    tr_stale.update(text="", response_count=1, stop_visible=True, now=10.0)
    tr_stale.update(text="", response_count=1, stop_visible=False, now=20.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_stale, 36.0, 90.0) is False


def test_b15_neon_xhigh_default_timeout_420_and_cascade_budget(tmp_path: Path) -> None:
    """4 Neon XHigh defaults to 420s while High=360s, Low=240s, cascade=600s, explicit --timeout wins."""
    assert bridge.resolve_default_timeout_s("4 Neon", "XHigh") == 420
    assert bridge.resolve_default_timeout_s("4 Neon", "Extra High") == 420
    assert bridge.resolve_default_timeout_s("4 Neon", "extra-high") == 420
    assert bridge.resolve_default_timeout_s("4 Neon", "XHigh", files_or_diff=True) == 420
    assert bridge.resolve_default_timeout_s("4 Neon", "High") == 360
    assert bridge.resolve_default_timeout_s("4 Neon", "Low") == 240
    assert bridge.compute_cascade_budget_s(420) == 600
    assert web_relay.compute_cascade_budget_s(420) == 600

    seen_timeouts: List[int] = []

    def _cap_harness(**kwargs: Any) -> dict:
        seen_timeouts.append(int(kwargs["timeout"]))
        return {"result_md": f"# Result: {kwargs['task_id']}\n\nok\n", "selected_model": kwargs["model"], "latency_s": 0.1}

    bus_root = tmp_path / "b15_bus"
    assert bridge.main(["init", "--bridge-root", str(bus_root), "--no-sync"]) == 0
    with mock.patch.object(bridge.web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
        bridge.web_relay, "relay_via_browser_harness", side_effect=_cap_harness
    ):
        assert bridge.main(["run", "--bridge-root", str(bus_root), "--no-sync", "--synthetic", "--mode", "browser-harness", "--model", "4 Neon", "--thinking", "XHigh", "default neon xhigh"]) == 0
        assert bridge.main(["run", "--bridge-root", str(bus_root), "--no-sync", "--synthetic", "--mode", "browser-harness", "--model", "4 Neon", "--thinking", "XHigh", "--timeout", "250", "explicit neon xhigh"]) == 0
    assert seen_timeouts == [420, 250]


def test_b15_browser_harness_script_ast_and_silent_thinking_survives_base_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generated harness script parses cleanly for LEGACY_SINGLE_TAB=0/1 and survives t>base_deadline silent thinking."""
    for flag in ("0", "1"):
        monkeypatch.setenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", flag)
        src = web_relay._build_browser_harness_relay_script(
            task_id=f"tid_b15_{flag}",
            task_text="Analyze deeply",
            candidates=["4 Neon"],
            thinking="XHigh",
            timeout=420,
        )
        ast.parse(src)

    monkeypatch.setenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", "0")
    script = web_relay._build_browser_harness_relay_script(
        task_id="tid_b15_sim",
        task_text="Analyze deeply",
        candidates=["4 Neon"],
        thinking="XHigh",
        timeout=420,
    )
    clock = {"t": 1000.0}
    in_wait_loop = {"active": False, "stop": True}
    answer_md = "Complete answer after 440s deep thinking."

    def fake_js(expr: str) -> Any:
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "boxVis" in expr and "modeVis" in expr:
            return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 100}
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return "4 Neon"
        if "const allowBare" in expr:
            return "4 Neon"
        if "querySelectorAll('model-response').length" in expr:
            return 0
        if "execCommand" in expr or "Send message" in expr or ("model-response" in expr and "empty ||" in expr):
            return True
        if "stopActive" in expr and "imgCnt" in expr:
            in_wait_loop["active"] = True
            elapsed = clock["t"] - 1000.0
            if elapsed < 440.0:
                in_wait_loop["stop"] = True
                return {"count": 1, "activeIdx": 0, "stopActive": True, "hasSpinner": False, "err": False, "len": 0, "imgCnt": 0, "svgCnt": 0, "sig": "", "unclosedFence": False, "href": "https://gemini.google.com/app/b15chat"}
            in_wait_loop["stop"] = False
            return {"count": 1, "activeIdx": 0, "stopActive": False, "hasSpinner": False, "err": False, "len": len(answer_md), "imgCnt": 0, "svgCnt": 0, "sig": f"{len(answer_md)}:0:0:{answer_md}", "unclosedFence": False, "href": "https://gemini.google.com/app/b15chat"}
        if "isStopActive" in expr:
            return in_wait_loop["stop"]
        if "window.__agyExtractBuf = window.__agyResp = md" in expr:
            return len(answer_md)
        if "window.__agyResp.slice(off, e)" in expr:
            return {"total": len(answer_md), "text": answer_md, "next": len(answer_md)}
        if expr.strip() == "location.href":
            return "https://gemini.google.com/app/b15chat"
        return ""

    def fake_cdp(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-b15"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-b15"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    def fake_wait(s: float) -> None:
        elapsed = clock["t"] - 1000.0
        if in_wait_loop["active"] and elapsed < 420.0:
            clock["t"] += 60.0
        else:
            clock["t"] += float(s)

    out = io.StringIO()
    ns = {"list_tabs": lambda include_chrome=False: [], "current_tab": lambda: {}, "cdp": fake_cdp, "wait": fake_wait}
    with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script, "<b15_harness>", "exec"), ns, ns)
    parsed = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed is not None and parsed["ok"] is True, f"Expected ok=True after 440s thinking, got: {parsed}"
    assert parsed["result_md"] == "Complete answer after 440s deep thinking."
