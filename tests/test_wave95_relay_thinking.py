#!/usr/bin/env python3
"""Wave 9.5 B6 regression tests for 4 Neon / XHigh 180s thinking idle and <=10s DOM health probes."""
from __future__ import annotations

import ast
import io
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import web_relay  # noqa: E402


def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    broot = tmp_path / "bridge_work"
    home.mkdir(parents=True, exist_ok=True)
    broot.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(broot))
    for k in (
        "AGY_BRIDGE_TTFT_S",
        "AGY_BRIDGE_STREAM_IDLE_S",
        "AGY_BRIDGE_THINKING_IDLE_S",
        "AGY_BRIDGE_MAX_WALL_S",
        "AGY_BRIDGE_FORCE_STREAM_GRACE",
        "AGY_BRIDGE_LEGACY_SINGLE_TAB",
    ):
        monkeypatch.delenv(k, raising=False)
    return broot


def _make_playwright_harness(
    *,
    model_label: str = "4 Neon",
    chat_url: str = "https://gemini.google.com/app/w95_chat",
    url_fn: Optional[Callable[[], str]] = None,
    stop_fn: Optional[Callable[[], bool]] = None,
    spinner_fn: Optional[Callable[[], bool]] = None,
    md_fn: Optional[Callable[[], str]] = None,
    resp_count_fn: Optional[Callable[[], int]] = None,
    health_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    send_callback: Optional[Callable[[], None]] = None,
):
    fake_page = mock.MagicMock()
    type(fake_page).url = mock.PropertyMock(side_effect=lambda: url_fn() if url_fn else chat_url)

    editor_loc = mock.MagicMock()
    editor_loc.wait_for.return_value = None
    mode_loc = mock.MagicMock()
    mode_loc.is_visible.return_value = True
    mode_loc.inner_text.return_value = model_label

    resp_loc = mock.MagicMock()
    resp_loc.count.side_effect = lambda: int(resp_count_fn()) if resp_count_fn else 0
    resp_loc.nth.side_effect = lambda _idx: mock.MagicMock(
        inner_text=mock.MagicMock(side_effect=lambda: md_fn() if md_fn else "")
    )
    resp_loc.first = mock.MagicMock(is_visible=mock.MagicMock(return_value=False))

    empty_loc = mock.MagicMock()
    empty_loc.count.return_value = 0
    empty_loc.first = mock.MagicMock(is_visible=mock.MagicMock(return_value=False))

    def loc_disp(sel: str):
        if "contenteditable" in sel or sel == "textarea":
            m = mock.MagicMock()
            m.first = editor_loc
            return m
        if "bard-mode-menu-button" in sel or "mode-switcher" in sel:
            m = mock.MagicMock()
            m.first = mode_loc
            return m
        if "model-response" in sel or "message-content" in sel:
            return resp_loc
        return empty_loc

    fake_page.locator.side_effect = loc_disp

    def fake_eval(expr: str, arg: Any = None) -> Any:
        if "boxInteractable" in expr and "hasAuthGate" in expr:
            cur = url_fn() if url_fn else chat_url
            return {
                "href": cur,
                "url": cur,
                "host": "gemini.google.com",
                "path": "/app/w95_chat",
                "readyState": "complete",
                "boxInteractable": True,
                "hasBox": True,
                "hasAuthGate": False,
                "signinVis": False,
            }
        if isinstance(arg, dict) and "text" in arg and "selectors" in arg:
            return {"ok": True, "method": "synthetic_paste", "text": str(arg["text"])}
        if "clickSendButton" in expr or "canDispatchEnter" in expr:
            if send_callback is not None:
                send_callback()
            return True
        if "banner" in expr and "auth_gate:" in expr:
            if health_fn is not None:
                return health_fn()
            cur = url_fn() if url_fn else chat_url
            return {"href": cur, "auth": "", "banner": ""}
        if "isStopActive" in expr or "stop-generating" in expr or "stopGenerating" in expr or "stop" in expr.lower() and "aria-label" in expr and "send" not in expr.lower():
            return bool(stop_fn()) if stop_fn else False
        if "mat-progress-spinner" in expr:
            return bool(spinner_fn()) if spinner_fn else False
        if isinstance(arg, dict) and "minIndex" in arg:
            return md_fn() if md_fn else ""
        return ""

    fake_page.evaluate.side_effect = fake_eval

    fake_ctx = mock.MagicMock()
    fake_ctx.new_page.return_value = fake_page
    fake_browser = mock.MagicMock()
    fake_browser.contexts = [fake_ctx]
    fake_pw = mock.MagicMock()
    fake_pw.chromium.connect_over_cdp.return_value = fake_browser
    fake_cm = mock.MagicMock()
    fake_cm.__enter__.return_value = fake_pw
    fake_cm.__exit__.return_value = False
    fake_sync_api = mock.MagicMock()
    fake_sync_api.sync_playwright.return_value = fake_cm
    fake_pw_pkg = mock.MagicMock()
    fake_pw_pkg.sync_api = fake_sync_api
    return fake_pw_pkg, fake_sync_api


def _run_harness_sim(
    *,
    candidates: List[str],
    thinking: str,
    timeout: int,
    probe_fn: Callable[[float], Dict[str, Any]],
    answer_md: str,
    clock: Dict[str, float],
    stop_fn: Optional[Callable[[float], bool]] = None,
    health_fn: Optional[Callable[[float], Dict[str, Any]]] = None,
    bridge_root: Optional[Path] = None,
    step_override_fn: Optional[Callable[[float], float]] = None,
) -> Dict[str, Any]:
    script = web_relay._build_browser_harness_relay_script(
        task_id="t_w95_sim",
        task_text="Deep analysis task",
        gemini_url="https://gemini.google.com/app",
        candidates=candidates,
        thinking=thinking,
        timeout=timeout,
        bridge_root=bridge_root,
    )
    ast.parse(script)
    in_loop = {"active": False, "send_t": None}
    model_name = candidates[0] if candidates else "4 Neon"

    def fake_js(expr: str) -> Any:
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "signinVis" in expr:
            return {"signinVis": False, "url": "https://gemini.google.com/app", "readyState": "complete", "hasBox": True, "hasModeBtn": True}
        if "boxVis" in expr and "modeVis" in expr:
            return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 100}
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return model_name
        if "const allowBare" in expr:
            return model_name
        if expr.strip() == "document.querySelectorAll('model-response').length":
            return 0
        if "execCommand" in expr or "Send message" in expr or ("model-response" in expr and "empty ||" in expr):
            return True
        if "stopActive" in expr and "imgCnt" in expr:
            if not in_loop["active"]:
                in_loop["active"] = True
                in_loop["send_t"] = clock["t"]
            return probe_fn(clock["t"] - float(in_loop["send_t"]))
        if "banner" in expr and "auth_gate:" in expr:
            if health_fn is not None:
                return health_fn(clock["t"])
            return {"href": "https://gemini.google.com/app/w95chat", "auth": "", "banner": ""}
        if "isStopActive" in expr:
            st = float(in_loop["send_t"]) if in_loop["send_t"] is not None else clock["t"]
            return bool(stop_fn(clock["t"] - st)) if stop_fn is not None else False
        if "window.__agyResp =" in expr:
            return len(answer_md)
        if "window.__agyResp.slice(" in expr:
            return {"total": len(answer_md), "text": answer_md, "next": len(answer_md)}
        if expr.strip() == "location.href":
            return "https://gemini.google.com/app/w95chat"
        return ""

    def fake_cdp(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-w95"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-w95"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    def fake_wait(s: float) -> None:
        if in_loop["active"] and step_override_fn is not None:
            st = float(in_loop["send_t"]) if in_loop["send_t"] is not None else clock["t"]
            clock["t"] += float(step_override_fn(clock["t"] - st))
        else:
            clock["t"] += float(s)

    out = io.StringIO()
    ns = {
        "list_tabs": lambda include_chrome=False: [],
        "current_tab": lambda: {},
        "cdp": fake_cdp,
        "wait": fake_wait,
    }
    with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script, "<w95_harness>", "exec"), ns, ns)
    parsed = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed is not None
    parsed["_send_elapsed_s"] = (clock["t"] - float(in_loop["send_t"])) if in_loop["send_t"] is not None else 0.0
    return parsed


# ---------------------------------------------------------------------------
# 1. Model / Thinking-Aware Watchdog Budgets & StreamSettleTracker
# ---------------------------------------------------------------------------


def test_w95_resolve_stream_watchdog_budgets_model_and_env_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated_env(tmp_path, monkeypatch)

    b_neon_xh = web_relay.resolve_stream_watchdog_budgets("4 Neon", "XHigh", None)
    assert b_neon_xh["stream_idle_s"] == 30.0
    assert b_neon_xh["thinking_idle_s"] == 180.0
    assert b_neon_xh["ttft_s"] == 45.0
    assert b_neon_xh["max_wall_s"] == 240.0

    b_neon_hi = web_relay.resolve_stream_watchdog_budgets("4 Neon", "High", None)
    assert b_neon_hi["thinking_idle_s"] == 180.0

    b_hyd_xh = web_relay.resolve_stream_watchdog_budgets("4 Hydrogen", "XHigh", None)
    assert b_hyd_xh["thinking_idle_s"] == 180.0

    b_hyd = web_relay.resolve_stream_watchdog_budgets("4 Hydrogen", "High", None)
    assert b_hyd["stream_idle_s"] == 30.0
    assert b_hyd["thinking_idle_s"] == 120.0
    assert b_hyd["ttft_s"] == 25.0
    assert b_hyd["max_wall_s"] == 150.0

    # Explicit AGY_BRIDGE_STREAM_IDLE_S overrides thinking_idle_s cleanly (1.5x) even for 4 Neon / XHigh
    monkeypatch.setenv("AGY_BRIDGE_STREAM_IDLE_S", "12.0")
    b_ovr = web_relay.resolve_stream_watchdog_budgets("4 Neon", "XHigh", None)
    assert b_ovr["stream_idle_s"] == 12.0
    assert b_ovr["thinking_idle_s"] == 18.0

    monkeypatch.setenv("AGY_BRIDGE_THINKING_IDLE_S", "75.0")
    b_think_ovr = web_relay.resolve_stream_watchdog_budgets("4 Neon", "XHigh", None)
    assert b_think_ovr["thinking_idle_s"] == 75.0


def test_w95_stream_settle_tracker_neon_180s_thinking_vs_30s_stalled_text() -> None:
    cfg_neon = web_relay.resolve_stream_watchdog_budgets("4 Neon", "XHigh", 420.0, env={})
    tr = web_relay.StreamSettleTracker(
        baseline_count=0,
        ttft_s=cfg_neon["ttft_s"],
        stream_idle_s=cfg_neon["stream_idle_s"],
        thinking_idle_s=cfg_neon["thinking_idle_s"],
        max_wall_s=cfg_neon["max_wall_s"],
        started_at=0.0,
    )
    # Emits a small preamble at t=1.0 then thinks silently with spinner/thinking_active up to 175s
    tr.update(text="Analyzing architecture...", response_count=1, stop_visible=True, has_spinner=True, now=1.0)
    assert tr.check_watchdog(60.0, has_spinner=True) is None
    assert tr.check_watchdog(121.0, has_spinner=True) is None
    assert tr.check_watchdog(176.0, has_spinner=True) is None
    # At 181.0 (180s idle), thinking_idle_timeout fires
    hit = tr.check_watchdog(181.0, has_spinner=True)
    assert hit is not None and hit["phase"] == "stream_idle" and hit["reason"] == "thinking_idle_timeout"
    assert hit["limit_s"] == 180.0

    # Non-thinking stalled text output (has_spinner=False) MUST still trip at 30.0s
    tr_stalled = web_relay.StreamSettleTracker(
        baseline_count=0,
        ttft_s=cfg_neon["ttft_s"],
        stream_idle_s=cfg_neon["stream_idle_s"],
        thinking_idle_s=cfg_neon["thinking_idle_s"],
        max_wall_s=cfg_neon["max_wall_s"],
        started_at=0.0,
    )
    tr_stalled.update(text="Stalled partial output", response_count=1, stop_visible=True, has_spinner=False, now=1.0)
    assert tr_stalled.check_watchdog(30.9, has_spinner=False) is None
    hit_stalled = tr_stalled.check_watchdog(31.0, has_spinner=False)
    assert hit_stalled is not None and hit_stalled["phase"] == "stream_idle" and hit_stalled["reason"] == "stream_idle_timeout"
    assert hit_stalled["limit_s"] == 30.0


# ---------------------------------------------------------------------------
# 2. Active 4 Neon / XHigh Silent Thinking Survives 120s-175s & Succeeds
# ---------------------------------------------------------------------------


def test_w95_neon_xhigh_silent_thinking_survives_175s_in_playwright_and_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)

    # A) Playwright relay_via_web_gemini with frozen-clock v_off virtualized eff_now
    clock = {"t": 100.0}
    sent = {"ok": False}
    tick = {"n": 0}
    final_md = "# Result: t_w95_pw\n\nDeep thinking completed at 175s."

    def pw_stop() -> bool:
        return tick["n"] < 175

    def pw_spin() -> bool:
        return tick["n"] < 175

    def pw_md() -> str:
        # Small initial chunk at t=0, then silent thinking for 175s, then final answer
        return "Thinking preamble..." if tick["n"] < 175 else final_md

    fake_pw_pkg, fake_sync_api = _make_playwright_harness(
        model_label="4 Neon",
        chat_url="https://gemini.google.com/app/w95_neon_think",
        stop_fn=pw_stop,
        spinner_fn=pw_spin,
        md_fn=pw_md,
        resp_count_fn=lambda: 1,
        send_callback=lambda: sent.__setitem__("ok", True),
    )

    def pw_sleep(sec: float) -> None:
        if not sent["ok"]:
            clock["t"] += float(sec)
        else:
            # No-op sleep in wait loop exercises virtualized v_off eff_now
            tick["n"] += 1

    t_start = time.monotonic()
    with mock.patch.dict(sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}), mock.patch.object(
        web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}
    ), mock.patch.object(
        web_relay,
        "discover_cdp_endpoint",
        return_value={"reachable": True, "state": "http_ok", "source": "http_json_version", "browser_ws_url": "ws://127.0.0.1:9222/devtools/browser/w95"},
    ), mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock["t"]), mock.patch.object(
        web_relay.time, "sleep", side_effect=pw_sleep
    ):
        res_pw = web_relay.relay_via_web_gemini(
            "t_w95_pw", "Deep architecture prompt", model="4 Neon", thinking="XHigh", timeout=420, bridge_root=broot
        )
    assert res_pw["result_md"] == final_md
    assert (time.monotonic() - t_start) < 1.0

    # B) Browser-harness relay script survives 175s silent thinking with spinner + thoughts
    clock_h = {"t": 1000.0}
    ans_h = "# Result: t_w95_sim\n\nHarness 4 Neon XHigh finished after 175s."

    def probe_h(elapsed: float) -> Dict[str, Any]:
        if elapsed < 175.0:
            return {
                "count": 1,
                "activeIdx": 0,
                "stopActive": True,
                "hasSpinner": True,
                "err": False,
                "len": 20,
                "thoughtsLen": 150,
                "imgCnt": 0,
                "svgCnt": 0,
                "sig": "20:0:0:Thinking preamble...",
                "unclosedFence": False,
                "authGate": False,
                "banner": "",
                "href": "https://gemini.google.com/app/w95chat",
            }
        return {
            "count": 1,
            "activeIdx": 0,
            "stopActive": False,
            "hasSpinner": False,
            "err": False,
            "len": len(ans_h),
            "thoughtsLen": 150,
            "imgCnt": 0,
            "svgCnt": 0,
            "sig": f"{len(ans_h)}:0:0:{ans_h}",
            "unclosedFence": False,
            "authGate": False,
            "banner": "",
            "href": "https://gemini.google.com/app/w95chat",
        }

    t_h0 = time.monotonic()
    res_h = _run_harness_sim(
        candidates=["4 Neon"],
        thinking="XHigh",
        timeout=420,
        probe_fn=probe_h,
        answer_md=ans_h,
        clock=clock_h,
        stop_fn=lambda el: el < 175.0,
        bridge_root=broot,
        step_override_fn=lambda el: 5.0 if el < 174.0 else 0.8,
    )
    assert res_h["ok"] is True, f"Expected harness ok=True after 175s thinking, got: {res_h}"
    assert res_h["result_md"] == ans_h
    assert (time.monotonic() - t_h0) < 1.0


# ---------------------------------------------------------------------------
# 3. Dead / Crashed 4 Neon / XHigh Tab Health Probe Fails <= 15s (Playwright + Harness)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "redirect_url,expect_breaker",
    [
        ("https://www.google.com/sorry/index?continue=https://gemini.google.com/app", True),
        ("https://accounts.google.com/v3/signin/identifier", False),
        ("https://accounts.google.com/ServiceLogin?continue=https://gemini.google.com/app", False),
    ],
)
def test_w95_dead_tab_auth_and_sorry_redirect_fails_under_15s(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    redirect_url: str,
    expect_breaker: bool,
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)

    # A) Playwright relay_via_web_gemini
    clock_pw = {"t": 0.0}
    sent_pw = {"ok": False}
    t_send_pw = {"t": 0.0}

    def pw_url() -> str:
        if sent_pw["ok"] and (clock_pw["t"] - t_send_pw["t"]) >= 2.0:
            return redirect_url
        return "https://gemini.google.com/app/w95_redirect"

    fake_pw_pkg, fake_sync_api = _make_playwright_harness(
        model_label="4 Neon",
        url_fn=pw_url,
        stop_fn=lambda: True,
        spinner_fn=lambda: True,
        md_fn=lambda: "",
        resp_count_fn=lambda: 1,
        send_callback=lambda: (sent_pw.__setitem__("ok", True), t_send_pw.__setitem__("t", clock_pw["t"])),
    )

    with mock.patch.dict(sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}), mock.patch.object(
        web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}
    ), mock.patch.object(
        web_relay,
        "discover_cdp_endpoint",
        return_value={"reachable": True, "state": "http_ok", "source": "http_json_version", "browser_ws_url": "ws://127.0.0.1:9222/devtools/browser/w95"},
    ), mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock_pw["t"]), mock.patch.object(
        web_relay.time, "sleep", side_effect=lambda s: clock_pw.__setitem__("t", clock_pw["t"] + float(s))
    ):
        with pytest.raises(web_relay.WebRelayAuthError):
            web_relay.relay_via_web_gemini("t_w95_redir", "Deep think", model="4 Neon", thinking="XHigh", timeout=420, bridge_root=broot)

    assert (clock_pw["t"] - t_send_pw["t"]) <= 15.0
    brk_pw = web_relay.read_web_circuit_breaker(broot)
    assert brk_pw["open"] is expect_breaker

    web_relay.clear_web_circuit_breaker(broot)

    # B) Browser-harness relay script
    clock_h = {"t": 500.0}

    def probe_redir(elapsed: float) -> Dict[str, Any]:
        cur_href = redirect_url if elapsed >= 2.0 else "https://gemini.google.com/app/w95chat"
        return {
            "count": 1,
            "activeIdx": 0,
            "stopActive": True,
            "hasSpinner": True,
            "err": False,
            "len": 0,
            "thoughtsLen": 50,
            "imgCnt": 0,
            "svgCnt": 0,
            "sig": "0:0:0:",
            "unclosedFence": False,
            "authGate": False,
            "banner": "",
            "href": cur_href,
        }

    res_h = _run_harness_sim(
        candidates=["4 Neon"],
        thinking="XHigh",
        timeout=420,
        probe_fn=probe_redir,
        answer_md="",
        clock=clock_h,
        bridge_root=broot,
    )
    assert res_h["ok"] is False
    assert res_h["auth_error"] is True
    assert res_h["_send_elapsed_s"] <= 15.0
    brk_h = web_relay.read_web_circuit_breaker(broot)
    assert brk_h["open"] is expect_breaker


def test_w95_zero_token_stopped_tab_aborts_under_15s_with_typed_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)

    # A) Playwright relay_via_web_gemini: starts thinking for 2s then stop+spinner vanish with 0 output
    clock_pw = {"t": 0.0}
    sent_pw = {"ok": False}
    t_send_pw = {"t": 0.0}

    def pw_thinking() -> bool:
        return (clock_pw["t"] - t_send_pw["t"]) < 2.0

    fake_pw_pkg, fake_sync_api = _make_playwright_harness(
        model_label="4 Neon",
        stop_fn=pw_thinking,
        spinner_fn=pw_thinking,
        md_fn=lambda: "",
        resp_count_fn=lambda: 1,
        send_callback=lambda: (sent_pw.__setitem__("ok", True), t_send_pw.__setitem__("t", clock_pw["t"])),
    )

    with mock.patch.dict(sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}), mock.patch.object(
        web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}
    ), mock.patch.object(
        web_relay,
        "discover_cdp_endpoint",
        return_value={"reachable": True, "state": "http_ok", "source": "http_json_version", "browser_ws_url": "ws://127.0.0.1:9222/devtools/browser/w95"},
    ), mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock_pw["t"]), mock.patch.object(
        web_relay.time, "sleep", side_effect=lambda s: clock_pw.__setitem__("t", clock_pw["t"] + float(s))
    ):
        with pytest.raises(web_relay.WebRelayTimeoutError) as exc_info:
            web_relay.relay_via_web_gemini("t_w95_zero_pw", "Deep think", model="4 Neon", thinking="XHigh", timeout=420, bridge_root=broot)

    assert exc_info.value.phase == "thinking_dead_tab"
    assert (clock_pw["t"] - t_send_pw["t"]) <= 15.0

    # B) Browser-harness relay script: thinks for 2s then stops with 0 output -> fails <= 15s (not 180s)
    clock_h = {"t": 100.0}

    def probe_zero_stop(elapsed: float) -> Dict[str, Any]:
        still_thinking = elapsed < 2.0
        return {
            "count": 1,
            "activeIdx": 0,
            "stopActive": still_thinking,
            "hasSpinner": still_thinking,
            "err": False,
            "len": 0,
            "thoughtsLen": 40,
            "imgCnt": 0,
            "svgCnt": 0,
            "sig": "0:0:0:",
            "unclosedFence": False,
            "authGate": False,
            "banner": "",
            "href": "https://gemini.google.com/app/w95chat",
        }

    res_h = _run_harness_sim(
        candidates=["4 Neon"],
        thinking="XHigh",
        timeout=420,
        probe_fn=probe_zero_stop,
        answer_md="",
        clock=clock_h,
        stop_fn=lambda el: el < 2.0,
        bridge_root=broot,
    )
    assert res_h["ok"] is False
    assert res_h["timeout_error"] is True
    assert res_h["phase"] == "thinking_dead_tab"
    assert res_h["_send_elapsed_s"] <= 15.0


@pytest.mark.parametrize(
    "banner_text,expect_auth,expect_breaker",
    [
        ("Network error. Please check your internet connection.", False, False),
        ("Something went wrong. Please try again later.", False, False),
        ("Disconnected from server. Reconnecting...", False, False),
        ("Unusual traffic from your computer network detected.", True, True),
    ],
)
def test_w95_dom_disconnect_or_error_banner_aborts_under_15s(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    banner_text: str,
    expect_auth: bool,
    expect_breaker: bool,
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)

    # A) Playwright relay_via_web_gemini
    clock_pw = {"t": 0.0}
    sent_pw = {"ok": False}
    t_send_pw = {"t": 0.0}

    def pw_health() -> Dict[str, Any]:
        show_banner = sent_pw["ok"] and (clock_pw["t"] - t_send_pw["t"]) >= 2.0
        return {
            "href": "https://gemini.google.com/app/w95_banner",
            "auth": "",
            "banner": banner_text if show_banner else "",
        }

    fake_pw_pkg, fake_sync_api = _make_playwright_harness(
        model_label="4 Neon",
        stop_fn=lambda: True,
        spinner_fn=lambda: True,
        md_fn=lambda: "",
        resp_count_fn=lambda: 1,
        health_fn=pw_health,
        send_callback=lambda: (sent_pw.__setitem__("ok", True), t_send_pw.__setitem__("t", clock_pw["t"])),
    )

    expected_exc = web_relay.WebRelayAuthError if expect_auth else web_relay.WebRelayError
    with mock.patch.dict(sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}), mock.patch.object(
        web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}
    ), mock.patch.object(
        web_relay,
        "discover_cdp_endpoint",
        return_value={"reachable": True, "state": "http_ok", "source": "http_json_version", "browser_ws_url": "ws://127.0.0.1:9222/devtools/browser/w95"},
    ), mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock_pw["t"]), mock.patch.object(
        web_relay.time, "sleep", side_effect=lambda s: clock_pw.__setitem__("t", clock_pw["t"] + float(s))
    ):
        with pytest.raises(expected_exc):
            web_relay.relay_via_web_gemini("t_w95_banner", "Deep think", model="4 Neon", thinking="XHigh", timeout=420, bridge_root=broot)

    assert (clock_pw["t"] - t_send_pw["t"]) <= 15.0
    assert web_relay.read_web_circuit_breaker(broot)["open"] is expect_breaker

    web_relay.clear_web_circuit_breaker(broot)

    # B) Browser-harness relay script
    clock_h = {"t": 200.0}

    def probe_banner(elapsed: float) -> Dict[str, Any]:
        show_banner = elapsed >= 2.0
        return {
            "count": 1,
            "activeIdx": 0,
            "stopActive": True,
            "hasSpinner": True,
            "err": False,
            "len": 0,
            "thoughtsLen": 30,
            "imgCnt": 0,
            "svgCnt": 0,
            "sig": "0:0:0:",
            "unclosedFence": False,
            "authGate": False,
            "banner": banner_text if show_banner else "",
            "href": "https://gemini.google.com/app/w95chat",
        }

    res_h = _run_harness_sim(
        candidates=["4 Neon"],
        thinking="XHigh",
        timeout=420,
        probe_fn=probe_banner,
        answer_md="",
        clock=clock_h,
        bridge_root=broot,
    )
    assert res_h["ok"] is False
    assert bool(res_h.get("auth_error")) is expect_auth
    assert res_h["_send_elapsed_s"] <= 15.0
    assert web_relay.read_web_circuit_breaker(broot)["open"] is expect_breaker
