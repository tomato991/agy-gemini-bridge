#!/usr/bin/env python3
"""Wave 9.7 offline fault-injection tests for Chrome network/proxy error circuit breaker and fast-failover."""
from __future__ import annotations

import argparse
import ast
import io
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import autopilot  # noqa: E402
import bridge  # noqa: E402
import web_relay  # noqa: E402


CHROME_ERROR_CODES = (
    "ERR_PROXY_CONNECTION_FAILED",
    "ERR_CONNECTION_REFUSED",
    "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_TIMED_OUT",
    "ERR_EMPTY_RESPONSE",
    "ERR_SSL_PROTOCOL_ERROR",
    "ERR_NETWORK_CHANGED",
    "ERR_SOCKS_CONNECTION_FAILED",
)


def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    broot = tmp_path / "bridge_work"
    jdir = tmp_path / "jobs"
    home.mkdir(parents=True, exist_ok=True)
    broot.mkdir(parents=True, exist_ok=True)
    jdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_BRIDGE_LAUNCH_PACE_SECONDS", "0")
    monkeypatch.delenv("AGY_BRIDGE_EXPECTED_PROXY_PORT", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_FORCE_STREAM_GRACE", raising=False)
    return broot


def _make_playwright_mock(
    *,
    url_fn: Callable[[], str],
    body_text: str = "",
    goto_exc: Optional[BaseException] = None,
    editor_visible: bool = False,
):
    fake_page = mock.MagicMock()
    type(fake_page).url = mock.PropertyMock(side_effect=url_fn)
    if goto_exc is not None:
        fake_page.goto.side_effect = goto_exc

    editor_loc = mock.MagicMock()
    editor_loc.is_visible.return_value = editor_visible
    if not editor_visible:
        editor_loc.wait_for.side_effect = TimeoutError("editor not visible")
    else:
        editor_loc.wait_for.return_value = None

    err_loc = mock.MagicMock()
    err_loc.is_visible.return_value = bool(body_text)
    err_loc.inner_text.return_value = body_text

    empty_loc = mock.MagicMock()
    empty_loc.count.return_value = 0
    empty_loc.is_visible.return_value = False
    empty_loc.inner_text.return_value = ""

    def loc_disp(sel: str):
        m = mock.MagicMock()
        if "contenteditable" in sel or sel == "textarea":
            m.first = editor_loc
        elif "main-frame-error" in sel or "error-code" in sel or sel == "body":
            m.first = err_loc
        else:
            m.first = empty_loc
            m.count.return_value = 0
        return m

    fake_page.locator.side_effect = loc_disp
    fake_page.evaluate.return_value = {
        "href": url_fn(),
        "url": url_fn(),
        "host": "",
        "path": "",
        "readyState": "complete",
        "boxInteractable": False,
        "hasBox": False,
        "hasAuthGate": False,
        "signinVis": False,
        "bodyText": body_text,
    }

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


def test_w97_preflight_and_dom_health_detect_chrome_error_under_100ms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)
    assert web_relay.DEFAULT_CHROME_NETWORK_BREAKER_TTL_S == 150.0

    # 1) preflight_cdp_tab detects chrome-error://chromewebdata and trips 150s breaker in < 100ms
    t0 = time.monotonic()
    with pytest.raises(web_relay.WebRelayCircuitOpenError) as exc_info:
        web_relay.preflight_cdp_tab(
            lambda _js, timeout_s=1.0: {
                "href": "chrome-error://chromewebdata/",
                "url": "chrome-error://chromewebdata/",
                "host": "chromewebdata",
                "path": "/",
                "readyState": "complete",
                "boxInteractable": False,
                "hasBox": False,
                "hasAuthGate": False,
                "signinVis": False,
                "bodyText": "This site can't be reached ERR_PROXY_CONNECTION_FAILED",
            },
            bridge_root=broot,
        )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    assert elapsed_ms < 100.0
    assert "chrome_network_error" in exc_info.value.reason
    assert "ERR_PROXY_CONNECTION_FAILED" in exc_info.value.reason
    assert exc_info.value.remaining_s == 150.0

    brk = web_relay.check_web_circuit_breaker(broot)
    assert brk["open"] is True
    assert brk["reason"].startswith("chrome_network_error:")
    assert 140.0 < brk["remaining_s"] <= 150.0

    web_relay.clear_web_circuit_breaker(broot)

    # 2) classify_thinking_dom_health detects chrome-error:// and all 12 ERR_* codes cleanly
    issue_url = web_relay.classify_thinking_dom_health(href="chrome-error://chromewebdata/")
    assert issue_url is not None
    assert issue_url["trip_breaker"] is True
    assert issue_url["circuit_open"] is True
    assert issue_url["ttl_s"] == 150.0
    assert issue_url["reason"] == "chrome_network_error:chrome-error://chromewebdata/"

    for code in CHROME_ERROR_CODES:
        issue = web_relay.classify_thinking_dom_health(
            href="https://gemini.google.com/app",
            dom_health={"href": "https://gemini.google.com/app", "bodyText": f"net::{code}"},
        )
        assert issue is not None
        assert issue["trip_breaker"] is True
        assert issue["circuit_open"] is True
        assert issue["ttl_s"] == 150.0
        assert issue["reason"] == f"chrome_network_error:{code}"

    # 3) Normal Gemini Web UI soft banner ("Network error.") does NOT falsely trigger chrome_network_error
    soft_banner = web_relay.classify_thinking_dom_health(
        href="https://gemini.google.com/app",
        banner_text="Network error. Please check your internet connection.",
    )
    assert soft_banner is not None
    assert soft_banner["trip_breaker"] is False
    assert soft_banner["reason"] == "dom_error_banner"


def test_w97_parsed_relay_error_and_playwright_trip_breaker_and_short_circuit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)

    # 1) _raise_parsed_relay_error on the exact live soak error message
    live_err = (
        "timeout_waiting_for_gemini_ready("
        "url=chrome-error://chromewebdata/,readyState=complete,hasBox=false,hasModeBtn=false)"
    )
    with pytest.raises(web_relay.WebRelayCircuitOpenError) as exc_info:
        web_relay._raise_parsed_relay_error(
            {"ok": False, "auth_error": False, "timeout_error": False, "error": live_err},
            "t_soak_err",
            180,
            "browser-harness",
            bridge_root=broot,
        )
    assert exc_info.value.reason == "chrome_network_error:chrome-error://chromewebdata/"
    assert exc_info.value.remaining_s == 150.0
    brk = web_relay.read_web_circuit_breaker(broot)
    assert brk["open"] is True
    assert brk["reason"] == "chrome_network_error:chrome-error://chromewebdata/"
    assert 140.0 < brk["remaining_s"] <= 150.0

    # Subsequent browser-harness call fails fast without spawning subprocess
    fake_bin = tmp_path / "fake-harness"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_HARNESS", str(fake_bin))

    t0 = time.monotonic()
    with mock.patch.object(web_relay.subprocess, "run") as spy_run:
        with pytest.raises(web_relay.WebRelayCircuitOpenError):
            web_relay.relay_via_browser_harness("t_sub_fastfail", "Hello", bridge_root=broot, pace_seconds=0.0)
        assert spy_run.call_count == 0
    assert (time.monotonic() - t0) * 1000.0 < 100.0

    web_relay.clear_web_circuit_breaker(broot)

    # 2) relay_via_web_gemini landing on chrome-error://chromewebdata trips 150s breaker in < 100ms
    fake_pw_pkg, fake_sync_api = _make_playwright_mock(
        url_fn=lambda: "chrome-error://chromewebdata/",
        body_text="ERR_TUNNEL_CONNECTION_FAILED",
    )
    t1 = time.monotonic()
    with mock.patch.dict(sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}), mock.patch.object(
        web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}
    ), mock.patch.object(
        web_relay,
        "discover_cdp_endpoint",
        return_value={"reachable": True, "state": "http_ok", "source": "http_json_version", "browser_ws_url": "ws://127.0.0.1:9222/devtools/browser/w97"},
    ):
        with pytest.raises(web_relay.WebRelayCircuitOpenError) as pw_exc:
            web_relay.relay_via_web_gemini("t_pw_chrome_err", "Hello", timeout=180, bridge_root=broot)
    assert (time.monotonic() - t1) * 1000.0 < 100.0
    assert "ERR_TUNNEL_CONNECTION_FAILED" in pw_exc.value.reason
    assert web_relay.read_web_circuit_breaker(broot)["open"] is True

    web_relay.clear_web_circuit_breaker(broot)

    # 3) relay_via_web_gemini page.goto raising net::ERR_PROXY_CONNECTION_FAILED trips 150s breaker
    fake_pw_pkg2, fake_sync_api2 = _make_playwright_mock(
        url_fn=lambda: "about:blank",
        goto_exc=RuntimeError("Page.goto: net::ERR_PROXY_CONNECTION_FAILED at https://gemini.google.com/app"),
    )
    with mock.patch.dict(sys.modules, {"playwright": fake_pw_pkg2, "playwright.sync_api": fake_sync_api2}), mock.patch.object(
        web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}
    ), mock.patch.object(
        web_relay,
        "discover_cdp_endpoint",
        return_value={"reachable": True, "state": "http_ok", "source": "http_json_version", "browser_ws_url": "ws://127.0.0.1:9222/devtools/browser/w97"},
    ):
        with pytest.raises(web_relay.WebRelayCircuitOpenError) as goto_exc:
            web_relay.relay_via_web_gemini("t_pw_goto_err", "Hello", timeout=180, bridge_root=broot)
    assert goto_exc.value.reason == "chrome_network_error:ERR_PROXY_CONNECTION_FAILED"
    assert web_relay.read_web_circuit_breaker(broot)["open"] is True

    # 4) Existing CAPTCHA/sorry 300s behavior remains unchanged
    web_relay.clear_web_circuit_breaker(broot)
    sorry_cp = subprocess.CompletedProcess(
        [str(fake_bin)],
        0,
        stdout="AGY_RELAY_RESULT_JSON:" + json.dumps({"ok": False, "auth_error": True, "error": "redirect:https://www.google.com/sorry/index"}) + "\n",
        stderr="",
    )
    with mock.patch.object(web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}), mock.patch.object(
        web_relay.subprocess, "run", return_value=sorry_cp
    ):
        with pytest.raises(web_relay.WebRelayAuthError):
            web_relay.relay_via_browser_harness("t_sorry_keep", "Hello", bridge_root=broot, pace_seconds=0.0)
    brk_sorry = web_relay.read_web_circuit_breaker(broot)
    assert brk_sorry["open"] is True
    assert brk_sorry["reason"] == "google_sorry_captcha"
    assert brk_sorry["remaining_s"] > 290.0


def test_w97_generated_harness_script_fails_fast_on_chrome_error_ready_and_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)
    script = web_relay._build_browser_harness_relay_script(
        task_id="t_w97_harness",
        task_text="Diagnose issue",
        gemini_url="https://gemini.google.com/app",
        candidates=["4 Neon"],
        thinking="XHigh",
        timeout=180,
        bridge_root=broot,
    )
    ast.parse(script)
    assert "chrome-error://" in script
    assert "chrome_network_error" in script
    assert "startsWith('chrome-error://')" in script

    # A) Ready-wait loop fails immediately in <= 3s (0 sleeps) when tab is on chrome-error://
    clock_a = {"t": 100.0}
    waits_a: List[float] = []

    def fake_js_ready(expr: str) -> Any:
        if "chrome-error://" in expr and "authSel" in expr:
            return "chrome_network_error:ERR_PROXY_CONNECTION_FAILED:chrome-error://chromewebdata/"
        if "chromeError" in expr:
            return {"chromeError": True, "href": "chrome-error://chromewebdata/", "errorText": "ERR_PROXY_CONNECTION_FAILED", "boxVis": False, "modeVis": False}
        return ""

    def fake_cdp_ready(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-w97-a"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-w97-a"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js_ready(params.get("expression", ""))}}
        return {}

    out_a = io.StringIO()
    ns_a = {
        "list_tabs": lambda include_chrome=False: [],
        "current_tab": lambda: {},
        "cdp": fake_cdp_ready,
        "wait": lambda s: (waits_a.append(float(s)), clock_a.__setitem__("t", clock_a["t"] + float(s))),
    }
    with mock.patch("sys.stdout", out_a), mock.patch("time.monotonic", side_effect=lambda: clock_a["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script, "<w97_ready_fail>", "exec"), ns_a, ns_a)

    parsed_a = web_relay._parse_harness_result_stdout(out_a.getvalue())
    assert parsed_a is not None
    assert parsed_a["ok"] is False
    assert parsed_a.get("circuit_open") is True
    assert "chrome_network_error" in str(parsed_a.get("error") or "")
    assert "ERR_PROXY_CONNECTION_FAILED" in str(parsed_a.get("error") or "")
    assert (clock_a["t"] - 100.0) <= 3.0
    assert waits_a == []
    assert web_relay.read_web_circuit_breaker(broot)["open"] is True

    web_relay.clear_web_circuit_breaker(broot)

    # B) Thinking health probe fails fast mid-stream if tab navigates to chrome-error://
    clock_b = {"t": 200.0}
    in_stream = {"on": False}

    def fake_js_stream(expr: str) -> Any:
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "boxVis" in expr and "modeVis" in expr:
            return {"chromeError": False, "href": "https://gemini.google.com/app", "boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 100}
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return "4 Neon"
        if "execCommand" in expr or "Send message" in expr or ("model-response" in expr and "empty ||" in expr):
            return True
        if expr.strip() == "document.querySelectorAll('model-response').length":
            return 0
        if "stopActive" in expr and "imgCnt" in expr:
            in_stream["on"] = True
            return {
                "count": 1,
                "activeIdx": 0,
                "stopActive": True,
                "hasSpinner": True,
                "err": False,
                "len": 0,
                "thoughtsLen": 0,
                "imgCnt": 0,
                "svgCnt": 0,
                "sig": "0:0:0:",
                "unclosedFence": False,
                "authGate": False,
                "banner": "",
                "bodyText": "ERR_CONNECTION_RESET",
                "href": "chrome-error://chromewebdata/",
            }
        return ""

    def fake_cdp_stream(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-w97-b"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-w97-b"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js_stream(params.get("expression", ""))}}
        return {}

    out_b = io.StringIO()
    ns_b = {
        "list_tabs": lambda include_chrome=False: [],
        "current_tab": lambda: {},
        "cdp": fake_cdp_stream,
        "wait": lambda s: clock_b.__setitem__("t", clock_b["t"] + float(s)),
    }
    with mock.patch("sys.stdout", out_b), mock.patch("time.monotonic", side_effect=lambda: clock_b["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script, "<w97_stream_fail>", "exec"), ns_b, ns_b)

    parsed_b = web_relay._parse_harness_result_stdout(out_b.getvalue())
    assert parsed_b is not None
    assert parsed_b["ok"] is False
    assert parsed_b.get("circuit_open") is True
    assert "chrome_network_error" in str(parsed_b.get("error") or "")
    assert web_relay.read_web_circuit_breaker(broot)["open"] is True


def test_w97_autopilot_zero_retry_and_fast_failover_or_fail_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)
    fake_proc = mock.MagicMock(pid=997001)
    fake_proc.poll.return_value = 0

    # 1) Eligible <=6K prompt fails over immediately to local :11435 4B with zero crash retry
    with mock.patch("subprocess.Popen", return_value=fake_proc):
        disp_ok = autopilot.spawn_background_job(
            prompt="Short prompt eligible for local 4B failover",
            task_type="research",
            model="4 Hydrogen",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    assert disp_ok["dispatched"] is True
    job_ok_id = disp_ok["job_id"]

    seen_calls: List[str] = []

    def cmd_run_fail_then_local(ns: argparse.Namespace) -> Dict[str, Any]:
        seen_calls.append(str(ns.mode))
        if str(ns.mode) != "local-llm":
            raise web_relay.WebRelayCircuitOpenError(
                "Web Gemini circuit tripped (chrome_network_error:chrome-error://chromewebdata/)",
                reason="chrome_network_error:chrome-error://chromewebdata/",
                remaining_s=150.0,
            )
        return {"status": "OK", "task_id": "loc-97", "channel": "local-llm", "pool": "local-llm", "result_md": "Local 4B failover OK"}

    with mock.patch.object(autopilot, "read_local_llm_health_cached", return_value=(True, {"healthy": True})), mock.patch.object(
        bridge, "cmd_run", side_effect=cmd_run_fail_then_local
    ):
        rc_ok = autopilot._run_background_worker(job_ok_id)

    assert rc_ok == 0
    assert seen_calls == ["auto", "local-llm"]
    job_ok = autopilot.get_job(job_ok_id, include_result=True)
    assert job_ok is not None
    assert job_ok["status"] == "done"
    assert job_ok["failover_reason"] == "web_circuit_breaker"
    assert job_ok["pool"] == "local-llm"
    assert int(job_ok.get("retry_count") or 0) == 0

    # 2) Ineligible heavy (>6000 chars) prompt on chrome-error:// skips 1x crash retry and fails fast
    with mock.patch("subprocess.Popen", return_value=fake_proc):
        disp_heavy = autopilot.spawn_background_job(
            prompt="X" * 6500,
            task_type="architecture",
            model="4 Neon",
            thinking="XHigh",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    assert disp_heavy["dispatched"] is True
    job_heavy_id = disp_heavy["job_id"]

    heavy_calls: List[str] = []

    def cmd_run_chrome_err(ns: argparse.Namespace) -> Dict[str, Any]:
        heavy_calls.append(str(ns.mode))
        raise web_relay.WebRelayError("timeout_waiting_for_gemini_ready(url=chrome-error://chromewebdata/)")

    with mock.patch.object(autopilot, "read_local_llm_health_cached", return_value=(True, {"healthy": True})), mock.patch.object(
        bridge, "cmd_run", side_effect=cmd_run_chrome_err
    ):
        rc_heavy = autopilot._run_background_worker(job_heavy_id)

    assert rc_heavy != 0
    assert len(heavy_calls) == 1
    job_heavy = autopilot.get_job(job_heavy_id, include_result=True)
    assert job_heavy is not None
    assert job_heavy["status"] == "error"
    assert int(job_heavy.get("retry_count") or 0) == 0
    assert "chrome-error://chromewebdata/" in str(job_heavy.get("error") or "")

    # 3) When breaker is open, worker admission check_web_circuit_breaker blocks browser launch on ineligible prompt
    web_relay.trip_web_circuit_breaker(broot, reason="chrome_network_error:ERR_PROXY_CONNECTION_FAILED", ttl_s=150.0)
    with mock.patch("subprocess.Popen", return_value=fake_proc):
        disp_blocked = autopilot.spawn_background_job(
            prompt="Y" * 6500,
            task_type="architecture",
            model="4 Neon",
            thinking="XHigh",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    assert disp_blocked["dispatched"] is True
    job_blocked_id = disp_blocked["job_id"]

    with mock.patch.object(autopilot, "read_local_llm_health_cached", return_value=(False, {"healthy": False})), mock.patch.object(
        bridge, "cmd_run"
    ) as spy_cmd_run:
        rc_blk = autopilot._run_background_worker(job_blocked_id)

    assert rc_blk != 0
    assert spy_cmd_run.call_count == 0
    job_blk = autopilot.get_job(job_blocked_id, include_result=True)
    assert job_blk is not None
    assert job_blk["status"] == "error"
    assert int(job_blk.get("retry_count") or 0) == 0
    assert "ERR_PROXY_CONNECTION_FAILED" in str(job_blk.get("error") or "")


def test_w97_breaker_auto_recovers_after_ttl_expires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)
    t0 = 1000.0
    web_relay.trip_web_circuit_breaker(
        broot,
        reason="chrome_network_error:chrome-error://chromewebdata/",
        ttl_s=web_relay.DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
        now=t0,
    )
    active = web_relay.read_web_circuit_breaker(broot, now=t0 + 149.0)
    assert active["open"] is True
    assert active["remaining_s"] == pytest.approx(1.0, abs=0.01)

    expired = web_relay.read_web_circuit_breaker(broot, now=t0 + 150.1)
    assert expired["open"] is False
    assert expired.get("expired") is True
    assert expired["remaining_s"] == 0.0


def test_w97_audit_fixes_ttl_preserve_readonly_probe_no_false_positive_and_malformed_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)

    # 1) trip_web_circuit_breaker does NOT downgrade active 300s google_sorry_captcha to 150s
    t0 = 2000.0
    web_relay.trip_web_circuit_breaker(broot, reason="google_sorry_captcha", ttl_s=300.0, detail="sorry", now=t0)
    after = web_relay.trip_web_circuit_breaker(
        broot,
        reason="chrome_network_error:ERR_PROXY_CONNECTION_FAILED",
        ttl_s=150.0,
        detail="stale_worker",
        now=t0 + 5.0,
    )
    assert after["reason"] == "google_sorry_captcha"
    assert after["expires_at_ts"] == pytest.approx(t0 + 300.0, abs=0.01)

    # 2) _raise_parsed_relay_error preserves circuit_reason and circuit_ttl_s without clobbering
    web_relay.clear_web_circuit_breaker(broot)
    with pytest.raises(web_relay.WebRelayCircuitOpenError) as parsed_exc:
        web_relay._raise_parsed_relay_error(
            {
                "ok": False,
                "auth_error": False,
                "circuit_open": True,
                "circuit_reason": "chrome_network_error:ERR_NETWORK_CHANGED",
                "circuit_ttl_s": 150.0,
                "error": "transient network change",
            },
            "t_preserve",
            180,
            "browser-harness",
            bridge_root=broot,
        )
    assert parsed_exc.value.reason == "chrome_network_error:ERR_NETWORK_CHANGED"
    assert parsed_exc.value.remaining_s == 150.0
    assert web_relay.read_web_circuit_breaker(broot)["reason"] == "chrome_network_error:ERR_NETWORK_CHANGED"

    # 3) _probe_cdp_gemini_login (read-only status probe) NEVER mutates persistent breaker
    web_relay.clear_web_circuit_breaker(broot)
    fake_pw_probe, fake_sync_probe = _make_playwright_mock(
        url_fn=lambda: "chrome-error://chromewebdata/",
        body_text="ERR_PROXY_CONNECTION_FAILED",
    )
    with mock.patch.dict(sys.modules, {"playwright": fake_pw_probe, "playwright.sync_api": fake_sync_probe}):
        ok_login, needs_login, reachable, err = web_relay._probe_cdp_gemini_login("http://127.0.0.1:9222")
    assert ok_login is False
    assert reachable is False
    assert "chrome_network_error" in str(err or "")
    assert web_relay.read_web_circuit_breaker(broot)["open"] is False

    # 4) Healthy unhydrated gemini.google.com tab with ERR_CONNECTION_RESET in sidebar does NOT false-trip
    fake_pw_sidebar, _ = _make_playwright_mock(
        url_fn=lambda: "https://gemini.google.com/app",
        body_text="",
        editor_visible=False,
    )
    page_sidebar = fake_pw_sidebar.sync_api.sync_playwright.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value.contexts[0].new_page()
    orig_loc = page_sidebar.locator.side_effect

    def sidebar_loc(sel: str):
        if sel == "body":
            m = mock.MagicMock()
            m.first = mock.MagicMock(inner_text=mock.MagicMock(return_value="Recent chats: Debugging ERR_CONNECTION_RESET"))
            return m
        return orig_loc(sel)

    page_sidebar.locator.side_effect = sidebar_loc
    assert web_relay._check_auth_or_captcha(page_sidebar, bridge_root=broot) is None
    assert web_relay.read_web_circuit_breaker(broot)["open"] is False

    # 5) GeminiRelayDriver.upload_attachments does not misclassify chrome_network_error as AUTH_ERROR
    class _StubHarnessTransport:
        is_playwright = False

        def check_auth(self) -> str:
            return "chrome_network_error:chrome-error://chromewebdata/"

    with pytest.raises(RuntimeError) as up_exc:
        web_relay.GeminiRelayDriver(_StubHarnessTransport()).upload_attachments(
            [{"upload_path": str(tmp_path / "f.txt"), "display_name": "f.txt"}]
        )
    assert "AUTH_ERROR:" not in str(up_exc.value)
    assert "chrome_network_error" in str(up_exc.value)

    # 6) Malformed expires_at_ts in web_circuit_breaker.json never crashes read/check_web_circuit_breaker
    brk_file = broot / "00_STATE" / "web_circuit_breaker.json"
    brk_file.parent.mkdir(parents=True, exist_ok=True)
    brk_file.write_text(json.dumps({"open": True, "reason": "bad", "expires_at_ts": "not-a-float"}), encoding="utf-8")
    assert web_relay.read_web_circuit_breaker(broot)["open"] is False
    assert autopilot.check_web_circuit_breaker(broot)["open"] is False
