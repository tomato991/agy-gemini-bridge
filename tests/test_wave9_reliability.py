#!/usr/bin/env python3
"""Wave 9 PR 9.3 deterministic offline reliability, failover, watchdog, and crash-trap tests."""
from __future__ import annotations

import argparse
import io
import json
import os
import random
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import autopilot  # noqa: E402
import bridge  # noqa: E402
import web_relay  # noqa: E402


def _write_fake_proc_cmdline(proc_root: Path, pid: int, argv: List[str]) -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in argv) + b"\x00")


class _ListeningPort:
    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = int(self._sock.getsockname()[1])

    def __enter__(self) -> "_ListeningPort":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._sock.close()


def _closed_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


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
    monkeypatch.delenv("AGY_BRIDGE_EXPECTED_PROXY_PORT", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_FORCE_STREAM_GRACE", raising=False)
    return broot


def _make_fake_playwright_for_watchdog(chat_url: str = "https://gemini.google.com/app/w9_chat"):
    fake_page = mock.MagicMock()
    fake_page.url = chat_url
    editor_loc = mock.MagicMock()
    editor_loc.wait_for.return_value = None
    mode_loc = mock.MagicMock()
    mode_loc.is_visible.return_value = True
    mode_loc.inner_text.return_value = "4 Hydrogen"

    def loc_disp(sel: str):
        m = mock.MagicMock()
        if "contenteditable" in sel or sel == "textarea":
            m.first = editor_loc
        elif "bard-mode-menu-button" in sel or "mode-switcher" in sel:
            m.first = mode_loc
        else:
            m.first = mock.MagicMock()
            m.first.is_visible.return_value = False
            m.count.return_value = 0
        return m

    fake_page.locator.side_effect = loc_disp

    def fake_eval(expr: str, arg: Any = None) -> Any:
        if "boxInteractable" in expr and "hasAuthGate" in expr:
            return {
                "href": chat_url,
                "url": chat_url,
                "host": "gemini.google.com",
                "path": "/app/w9_chat",
                "readyState": "complete",
                "boxInteractable": True,
                "hasBox": True,
                "hasAuthGate": False,
                "signinVis": False,
            }
        if isinstance(arg, dict) and "text" in arg and "selectors" in arg:
            return {"ok": True, "method": "synthetic_paste", "text": str(arg["text"])}
        if "isStopActive" in expr or "mat-progress-spinner" in expr:
            return False
        if "clickSendButton" in expr or "canDispatchEnter" in expr:
            return True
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
    return fake_pw_pkg, fake_sync_api, fake_page, fake_ctx


# ---------------------------------------------------------------------------
# 1 & 2. Chrome Proxy Split-Brain Guard + Persistent 5-Min Circuit Breaker
# ---------------------------------------------------------------------------


def test_w9_proxy_split_brain_trips_breaker_under_50ms_and_fails_over_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)
    proc_root = tmp_path / "proc"
    _write_fake_proc_cmdline(
        proc_root,
        4201,
        ["/opt/google/chrome/chrome", "--remote-debugging-port=9222", "--proxy-server=http://127.0.0.1:7890"],
    )

    with _ListeningPort() as res_srv:
        t0 = time.monotonic()
        audit = web_relay.audit_chrome_proxy_split_brain(
            cdp_port=9222,
            residential_port=res_srv.port,
            pinned_proxy_port=7890,
            proc_root=proc_root,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        assert elapsed_ms < 50.0
        assert audit["split_brain"] is True
        assert audit["actual_proxy_port"] == 7890
        assert audit["residential_port_listening"] is True
        assert audit["reason"] == f"proxy_split_brain:7890!={res_srv.port}"

    # Explicit AGY_BRIDGE_EXPECTED_PROXY_PORT mismatch also flags split-brain
    monkeypatch.setenv("AGY_BRIDGE_EXPECTED_PROXY_PORT", "7897")
    audit_env = web_relay.audit_chrome_proxy_split_brain(proc_root=proc_root)
    assert audit_env["split_brain"] is True
    assert audit_env["reason"] == "proxy_split_brain:7890!=7897"

    # Trip persistent breaker -> 0600 JSON at 00_STATE/web_circuit_breaker.json
    tripped = web_relay.trip_web_circuit_breaker(broot, reason=audit_env["reason"], ttl_s=300.0)
    brk_path = broot / "00_STATE" / "web_circuit_breaker.json"
    assert brk_path.is_file()
    assert stat.S_IMODE(brk_path.stat().st_mode) == 0o600
    assert tripped["open"] is True

    cur = web_relay.read_web_circuit_breaker(broot)
    assert cur["open"] is True
    assert cur["reason"] == "proxy_split_brain:7890!=7897"
    assert cur["remaining_s"] > 290.0
    assert cur["expires_at_ts"] > time.time()

    # Dispatching to Web Gemini immediately raises WebRelayCircuitOpenError in < 50ms
    t1 = time.monotonic()
    with pytest.raises(web_relay.WebRelayCircuitOpenError) as exc_info:
        web_relay.relay_via_browser_harness("t_cb_open", "Hello", bridge_root=broot)
    assert (time.monotonic() - t1) * 1000.0 < 50.0
    assert "proxy_split_brain:7890!=7897" in str(exc_info.value)

    # Eligible <= 6K task fails over automatically to local-llm (:11435 4B)
    fake_proc = mock.MagicMock(pid=888001)
    fake_proc.poll.return_value = 0
    with mock.patch("subprocess.Popen", return_value=fake_proc):
        disp = autopilot.spawn_background_job(
            prompt="Summarize these invariants concisely",
            task_type="research",
            model="4 Hydrogen",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    assert disp["dispatched"] is True
    job_id = disp["job_id"]

    seen_modes: List[str] = []

    def fake_cmd_run(ns: argparse.Namespace) -> Dict[str, Any]:
        seen_modes.append(str(ns.mode))
        if str(ns.mode) != "local-llm":
            raise AssertionError("Web channel must not be invoked while circuit breaker is open")
        return {"status": "OK", "task_id": "loc-1", "channel": "local-llm", "pool": "local-llm", "result_md": "Local 4B OK"}

    with mock.patch.object(autopilot, "read_local_llm_health_cached", return_value=(True, {"healthy": True})), mock.patch.object(
        bridge, "cmd_run", side_effect=fake_cmd_run
    ):
        rc = autopilot._run_background_worker(job_id)

    assert rc == 0
    assert seen_modes == ["local-llm"]
    done_job = autopilot.get_job(job_id, include_result=True)
    assert done_job is not None
    assert done_job["status"] == "done"
    assert done_job["failover_reason"] == "web_circuit_breaker"
    assert done_job["pool"] == "local-llm"

    assert web_relay.clear_web_circuit_breaker(broot) is True
    assert web_relay.read_web_circuit_breaker(broot)["open"] is False


def test_w9_normal_host_7890_without_7897_listener_never_false_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated_env(tmp_path, monkeypatch)
    proc_root = tmp_path / "proc"
    _write_fake_proc_cmdline(
        proc_root,
        5100,
        ["/opt/google/chrome/chrome", "--remote-debugging-port=9222", "--proxy-server=http://127.0.0.1:7890"],
    )
    closed_port = _closed_loopback_port()
    audit = web_relay.audit_chrome_proxy_split_brain(
        cdp_port=9222,
        residential_port=closed_port,
        pinned_proxy_port=7890,
        proc_root=proc_root,
    )
    assert audit["split_brain"] is False
    assert audit["actual_proxy_port"] == 7890
    assert audit["residential_port_listening"] is False

    # Property check across randomized ports and expected_proxy_port values
    rng = random.Random(20261209)
    for idx in range(25):
        sub_proc = tmp_path / f"proc_prop_{idx}"
        actual = rng.choice([7890, 7897, 8080, 1080])
        _write_fake_proc_cmdline(sub_proc, 6000 + idx, ["chrome", f"--proxy-server=socks5://127.0.0.1:{actual}"])
        exp = rng.choice([None, actual, 9999])
        res_open = rng.choice([False, True])
        res = web_relay.audit_chrome_proxy_split_brain(
            expected_proxy_port=exp,
            residential_port=7897,
            pinned_proxy_port=7890,
            proc_root=sub_proc,
            tcp_probe_fn=lambda _p, _t, open_val=res_open: open_val,
        )
        expected_trip = (exp is not None and actual != exp) or (exp is None and actual == 7890 and res_open)
        assert res["split_brain"] is expected_trip

    # Blind-audit #370 edge cases: multi-scheme [;,] parsing, no --proxy-server= system proxy, and --remote-debugging-port=0 skip
    proc_edge = tmp_path / "proc_edge"
    _write_fake_proc_cmdline(proc_edge, 7100, ["chrome", "--remote-debugging-port=0", "--proxy-server=127.0.0.1:7890"])
    _write_fake_proc_cmdline(
        proc_edge,
        7200,
        ["chrome", "--remote-debugging-port=9222", '--proxy-server="http=127.0.0.1:7897,https=127.0.0.1:7897"'],
    )
    edge_ok = web_relay.audit_chrome_proxy_split_brain(
        expected_proxy_port=7897,
        proc_root=proc_edge,
        tcp_probe_fn=lambda _p, _t: True,
    )
    assert edge_ok["split_brain"] is False
    assert edge_ok["actual_proxy_port"] == 7897
    assert edge_ok["chrome_pid"] == 7200

    proc_sys = tmp_path / "proc_sys_proxy"
    _write_fake_proc_cmdline(proc_sys, 7300, ["chrome", "--remote-debugging-port=9222"])
    sys_ok = web_relay.audit_chrome_proxy_split_brain(
        expected_proxy_port=7897,
        proc_root=proc_sys,
        tcp_probe_fn=lambda _p, _t: True,
    )
    assert sys_ok["split_brain"] is False
    assert sys_ok["actual_proxy_port"] is None


def test_w9_sorry_or_429_occurrence_one_trips_5min_breaker_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)
    fake_bin = tmp_path / "fake-harness"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_HARNESS", str(fake_bin))
    monkeypatch.setenv("AGY_BRIDGE_LAUNCH_PACE_SECONDS", "0")

    sorry_cp = subprocess.CompletedProcess(
        [str(fake_bin)],
        0,
        stdout="AGY_RELAY_RESULT_JSON:" + json.dumps({"ok": False, "auth_error": True, "error": "redirect:https://www.google.com/sorry/index?continue=https://gemini.google.com"}) + "\n",
        stderr="",
    )
    with mock.patch.object(web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}), mock.patch.object(
        web_relay.subprocess, "run", return_value=sorry_cp
    ) as spy_run:
        with pytest.raises(web_relay.WebRelayAuthError):
            web_relay.relay_via_browser_harness("t_sorry_1", "Ping", bridge_root=broot, pace_seconds=0.0)
        assert spy_run.call_count == 1

    brk = web_relay.read_web_circuit_breaker(broot)
    assert brk["open"] is True
    assert brk["reason"] == "google_sorry_captcha"
    assert brk["remaining_s"] > 290.0

    # Occurrence #2 is short-circuited in <50ms without calling subprocess.run
    with mock.patch.object(web_relay.subprocess, "run") as spy_run_2:
        with pytest.raises(web_relay.WebRelayCircuitOpenError):
            web_relay.relay_via_browser_harness("t_sorry_2", "Ping", bridge_root=broot, pace_seconds=0.0)
        assert spy_run_2.call_count == 0


# ---------------------------------------------------------------------------
# 3. < 200ms CDP Pre-Flight Tab Probe
# ---------------------------------------------------------------------------


def test_w9_cdp_preflight_tab_probe_rotates_unhealthy_and_trips_sorry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)

    # Healthy tab passes in < 200ms
    healthy = web_relay.preflight_cdp_tab(
        lambda _js, timeout_s=1.0: {
            "href": "https://gemini.google.com/u/1/app",
            "host": "gemini.google.com",
            "path": "/u/1/app",
            "readyState": "complete",
            "boxInteractable": True,
            "hasAuthGate": False,
        },
        bridge_root=broot,
    )
    assert healthy["ok"] is True
    assert healthy["action"] == "proceed"
    assert healthy["elapsed_ms"] < 200.0

    # Unhealthy states trigger clean rotation
    for bad_payload in (
        {"href": "https://gemini.google.com/app", "host": "gemini.google.com", "readyState": "interactive", "boxInteractable": True},
        {"href": "https://accounts.google.com/v3/signin", "host": "accounts.google.com", "readyState": "complete", "boxInteractable": False},
        {"href": "https://gemini.google.com/app", "host": "gemini.google.com", "readyState": "complete", "boxInteractable": False},
    ):
        res = web_relay.preflight_cdp_tab(lambda _js, p=bad_payload, timeout_s=1.0: p, bridge_root=broot)
        assert res["ok"] is False
        assert res["action"] == "rotate"

    def _frozen(_js: str, timeout_s: float = 1.0) -> Any:
        raise TimeoutError(f"Runtime.evaluate timed out after {timeout_s}s")

    frozen_res = web_relay.preflight_cdp_tab(_frozen, budget_s=0.2, bridge_root=broot)
    assert frozen_res["ok"] is False
    assert frozen_res["action"] == "rotate"
    assert web_relay.read_web_circuit_breaker(broot)["open"] is False

    # /sorry/index tab trips breaker immediately
    sorry_res = web_relay.preflight_cdp_tab(
        lambda _js, timeout_s=1.0: {
            "href": "https://www.google.com/sorry/index?continue=https://gemini.google.com/app",
            "host": "www.google.com",
            "path": "/sorry/index",
            "readyState": "complete",
            "boxInteractable": False,
            "hasAuthGate": True,
        },
        bridge_root=broot,
    )
    assert sorry_res["ok"] is False
    assert sorry_res["action"] == "trip_breaker"
    assert web_relay.read_web_circuit_breaker(broot)["open"] is True


def test_w9_harness_warm_tab_preflight_rotates_stale_tab_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)
    monkeypatch.setattr(web_relay.os, "getuid", lambda: 99999971)
    monkeypatch.setattr(web_relay.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("AGY_BRIDGE_WARM_TABS_MAX", "2")
    monkeypatch.delenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", raising=False)

    assert web_relay.register_warm_tab(
        "stale-warm-tab",
        url="https://gemini.google.com/app",
        account_idx=None,
        live_target_ids=["stale-warm-tab"],
    )

    script = web_relay._build_browser_harness_relay_script(
        task_id="t_pf_rotate",
        task_text="Hello rotated tab",
        gemini_url="https://gemini.google.com/app",
        candidates=["4 Hydrogen"],
        thinking="High",
        timeout=30,
        bridge_root=broot,
    )

    clock = {"t": 100.0}
    cdp_calls: List[tuple] = []
    cur_tab = {"id": ""}

    def fake_js(expr: str) -> Any:
        if "boxInteractable" in expr and "hasAuthGate" in expr:
            if cur_tab["id"] == "stale-warm-tab":
                return {
                    "href": "https://gemini.google.com/app",
                    "host": "gemini.google.com",
                    "path": "/app",
                    "readyState": "loading",
                    "boxInteractable": False,
                    "hasBox": False,
                    "hasAuthGate": False,
                    "signinVis": False,
                }
            return {
                "href": "https://gemini.google.com/app",
                "host": "gemini.google.com",
                "path": "/app",
                "readyState": "complete",
                "boxInteractable": True,
                "hasBox": True,
                "hasAuthGate": False,
                "signinVis": False,
            }
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "boxVis" in expr and "modeVis" in expr:
            return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 50}
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return "4 Hydrogen"
        if "execCommand" in expr or "empty ||" in expr or "clickSendButton" in expr:
            return True
        if expr.strip() == "document.querySelectorAll('model-response').length":
            return 0
        if "stopActive" in expr and "imgCnt" in expr:
            return {"count": 1, "activeIdx": 0, "stopActive": False, "hasSpinner": False, "err": False, "len": 12, "imgCnt": 0, "svgCnt": 0, "sig": "12:0:0:Rotated ok.", "unclosedFence": False, "href": "https://gemini.google.com/app/rot123"}
        if "window.__agyResp =" in expr:
            return 11
        if "window.__agyResp.slice(" in expr:
            return {"total": 11, "text": "Rotated ok.", "next": 11}
        if expr.strip() == "location.href":
            return "https://gemini.google.com/app/rot123"
        return ""

    def fake_cdp(method: str, **params: Any) -> Any:
        cdp_calls.append((method, params))
        if method == "Target.getTargets":
            return {"targetInfos": [{"targetId": "stale-warm-tab"}, {"targetId": "fresh-rot-tab"}]}
        if method == "Target.createTarget":
            cur_tab["id"] = "fresh-rot-tab"
            return {"targetId": "fresh-rot-tab"}
        if method == "Target.attachToTarget":
            cur_tab["id"] = str(params.get("targetId") or "")
            return {"sessionId": f"sess-{cur_tab['id']}"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    out = io.StringIO()
    ns = {"list_tabs": lambda include_chrome=False: [], "current_tab": lambda: {}, "cdp": fake_cdp, "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s))}
    with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script, "<preflight_rotate>", "exec"), ns, ns)

    parsed = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed is not None and parsed["ok"] is True
    assert parsed["result_md"] == "Rotated ok."
    assert any(m == "Target.closeTarget" and p.get("targetId") == "stale-warm-tab" for m, p in cdp_calls)
    assert any(m == "Target.createTarget" for m, _ in cdp_calls)


# ---------------------------------------------------------------------------
# 4. 3-Tier Streaming Watchdog (ttft_s, stream_idle_s normal/thinking, max_wall_s)
# ---------------------------------------------------------------------------


def test_w9_streaming_watchdog_budgets_and_all_three_tiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)
    for k in ("AGY_BRIDGE_TTFT_S", "AGY_BRIDGE_STREAM_IDLE_S", "AGY_BRIDGE_THINKING_IDLE_S", "AGY_BRIDGE_MAX_WALL_S"):
        monkeypatch.delenv(k, raising=False)

    b_hyd = web_relay.resolve_stream_watchdog_budgets("4 Hydrogen", "High", None)
    assert (b_hyd["ttft_s"], b_hyd["stream_idle_s"], b_hyd["thinking_idle_s"], b_hyd["max_wall_s"]) == (25.0, 30.0, 120.0, 150.0)

    b_neon = web_relay.resolve_stream_watchdog_budgets("4 Neon", "XHigh", None)
    assert (b_neon["ttft_s"], b_neon["stream_idle_s"], b_neon["thinking_idle_s"], b_neon["max_wall_s"]) == (45.0, 30.0, 180.0, 240.0)

    b_small = web_relay.resolve_stream_watchdog_budgets("4 Neon", "XHigh", 60.0)
    assert b_small["max_wall_s"] == 60.0 and b_small["max_wall_strict"] is False

    b_large = web_relay.resolve_stream_watchdog_budgets("4 Neon", "XHigh", 360.0)
    assert b_large["max_wall_s"] == 360.0 and b_large["ttft_s"] == 45.0 and b_large["max_wall_strict"] is False

    monkeypatch.setenv("AGY_BRIDGE_MAX_WALL_S", "12.0")
    b_env = web_relay.resolve_stream_watchdog_budgets("4 Neon", "XHigh", 360.0)
    assert b_env["max_wall_s"] == 12.0 and b_env["max_wall_strict"] is True
    monkeypatch.delenv("AGY_BRIDGE_MAX_WALL_S", raising=False)

    # Tier 1 (ttft_s) via relay_via_web_gemini with no-op sleep (virtualized eff_now)
    monkeypatch.setenv("AGY_BRIDGE_TTFT_S", "3.0")
    monkeypatch.setenv("AGY_BRIDGE_STREAM_IDLE_S", "4.0")
    monkeypatch.setenv("AGY_BRIDGE_MAX_WALL_S", "10.0")
    fake_pw_pkg, fake_sync_api, _page, _ctx = _make_fake_playwright_for_watchdog()

    with mock.patch.dict(sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_sync_api}), mock.patch.object(
        web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}
    ), mock.patch.object(
        web_relay,
        "discover_cdp_endpoint",
        return_value={"reachable": True, "state": "http_ok", "source": "http_json_version", "browser_ws_url": "ws://127.0.0.1:9222/devtools/browser/w9"},
    ), mock.patch.object(web_relay.time, "monotonic", return_value=100.0), mock.patch.object(
        web_relay.time, "sleep", return_value=None
    ):
        with pytest.raises(web_relay.WebRelayTimeoutError) as ttft_exc:
            web_relay.relay_via_web_gemini("t_wd_ttft", "Hi", model="4 Hydrogen", thinking="", timeout=60, bridge_root=broot)
    assert ttft_exc.value.phase == "ttft"

    # Tier 2 (stream_idle_s): normal (4.0s) vs thinking spinner active (6.0s = 4.0 * 1.5)
    tr_norm = web_relay.StreamSettleTracker(baseline_count=0, ttft_s=3.0, stream_idle_s=4.0, thinking_idle_s=6.0, max_wall_s=10.0, started_at=0.0)
    tr_norm.update(text="First chunk", response_count=1, stop_visible=True, has_spinner=False, now=1.0)
    assert tr_norm.check_watchdog(4.9, has_spinner=False) is None
    hit_idle = tr_norm.check_watchdog(5.0, has_spinner=False)
    assert hit_idle is not None and hit_idle["phase"] == "stream_idle"

    # With spinner actively ticking, 5.0s does NOT trip; 7.0s (6.0s idle) DOES trip
    assert tr_norm.check_watchdog(5.5, has_spinner=True) is None
    hit_think = tr_norm.check_watchdog(7.0, has_spinner=True)
    assert hit_think is not None and hit_think["phase"] == "stream_idle" and hit_think["reason"] == "thinking_idle_timeout"

    # Tier 3 (max_wall_s) fires in harness script even with continuous text growth
    monkeypatch.setenv("AGY_BRIDGE_TTFT_S", "3.0")
    monkeypatch.setenv("AGY_BRIDGE_STREAM_IDLE_S", "4.0")
    monkeypatch.setenv("AGY_BRIDGE_MAX_WALL_S", "5.0")
    script = web_relay._build_browser_harness_relay_script(
        task_id="t_wd_wall",
        task_text="Stream forever",
        candidates=["4 Hydrogen"],
        thinking="High",
        timeout=60,
        bridge_root=broot,
    )
    clock = {"t": 0.0}
    tick = {"n": 0}

    def fake_js(expr: str) -> Any:
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "boxVis" in expr and "modeVis" in expr:
            return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 10}
        if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
            return True
        if "cur_label" in expr or "btn.innerText" in expr:
            return "4 Hydrogen"
        if "execCommand" in expr or "empty ||" in expr or "clickSendButton" in expr:
            return True
        if expr.strip() == "document.querySelectorAll('model-response').length":
            return 0
        if "stopActive" in expr and "imgCnt" in expr:
            tick["n"] += 1
            txt = "Grow-" + ("x" * (tick["n"] * 10))
            return {"count": 1, "activeIdx": 0, "stopActive": True, "hasSpinner": False, "err": False, "len": len(txt), "imgCnt": 0, "svgCnt": 0, "sig": f"{len(txt)}:0:0:{txt}", "unclosedFence": False, "href": "https://gemini.google.com/app/wall1"}
        if "window.__agyResp =" in expr:
            return 14
        if "window.__agyResp.slice(" in expr:
            return {"total": 14, "text": "Partial-at-wall", "next": 14}
        if expr.strip() == "location.href":
            return "https://gemini.google.com/app/wall1"
        return ""

    def fake_cdp(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-wall"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-wall"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    out = io.StringIO()
    ns = {"list_tabs": lambda include_chrome=False: [], "current_tab": lambda: {}, "cdp": fake_cdp, "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s))}
    with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script, "<wd_wall>", "exec"), ns, ns)

    parsed_wall = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed_wall is not None and parsed_wall["ok"] is False
    assert parsed_wall["timeout_error"] is True
    assert parsed_wall["phase"] == "max_wall"
    assert parsed_wall["partial_md"] == "Partial-at-wall"


# ---------------------------------------------------------------------------
# 5. Heavy 2-Slot Fast Admission Control (<=30s cap, cascade vs busy_deferred)
# ---------------------------------------------------------------------------


def test_w9_heavy_saturation_cascades_non_strict_and_defers_strict_heavy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)
    monkeypatch.setenv("AGY_BRIDGE_HEAVY_WAIT_CAP_S", "0.03")

    fake_proc = mock.MagicMock(pid=777101)
    fake_proc.poll.return_value = 0

    # A) Non-strict heavy (research with default 4 Neon) when heavy_all_busy=True but normal slots free -> cascades to 4 Hydrogen / High
    with mock.patch("subprocess.Popen", return_value=fake_proc):
        disp_ns = autopilot.spawn_background_job(
            prompt="Compare consensus protocols in depth",
            task_type="research",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    jid_ns = disp_ns["job_id"]
    captured_ns: List[argparse.Namespace] = []

    def fake_cmd_run(ns: argparse.Namespace) -> Dict[str, Any]:
        captured_ns.append(ns)
        return {"status": "OK", "task_id": "t_casc", "channel": "browser-harness", "result_md": "Cascaded OK"}

    sat_normal_free = {"max_slots": 4, "busy_slots": 2, "free_slots": 2, "all_busy": False, "max_heavy_slots": 2, "heavy_busy_slots": 2, "heavy_free_slots": 0, "heavy_all_busy": True}
    with mock.patch.object(autopilot, "get_browser_slot_summary", return_value=sat_normal_free), mock.patch.object(
        web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}
    ), mock.patch.object(bridge, "cmd_run", side_effect=fake_cmd_run):
        rc_ns = autopilot._run_background_worker(jid_ns)

    assert rc_ns == 0
    assert captured_ns[0].model == "4 Hydrogen"
    assert captured_ns[0].thinking == "High"
    rec_ns = autopilot.get_job(jid_ns)
    assert rec_ns is not None
    assert rec_ns["status"] == "done"
    assert rec_ns["cascade_reason"] == "heavy_slot_saturated_30s"

    # B) Strict heavy (architecture) when heavy_all_busy=True past cap -> busy_deferred with retry_after_s=45, 0 cmd_run calls
    with mock.patch("subprocess.Popen", return_value=fake_proc):
        disp_st = autopilot.spawn_background_job(
            prompt="Full repo architecture design",
            task_type="architecture",
            model="4 Neon",
            thinking="XHigh",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    jid_st = disp_st["job_id"]

    with mock.patch.object(autopilot, "get_browser_slot_summary", return_value=sat_normal_free), mock.patch.object(
        bridge, "cmd_run", side_effect=AssertionError("strict heavy must defer instead of running")
    ):
        rc_st = autopilot._run_background_worker(jid_st)

    assert rc_st == 0
    rec_st = autopilot.get_job(jid_st)
    assert rec_st is not None
    assert rec_st["status"] == "busy_deferred"
    assert rec_st["retry_after_s"] == 45
    assert rec_st["deferred_reason"] == "heavy_slots_saturated"
    assert rec_st.get("started_at") is None

    waited_st = autopilot.wait_job(jid_st, timeout_s=1.0)
    assert waited_st["ok"] is False
    assert waited_st["status"] == "busy_deferred"
    assert waited_st["retry_after_s"] == 45

    # C) Non-strict heavy when ALL browser slots busy and <=6K & local :11435 healthy -> cascades to local-llm
    with mock.patch("subprocess.Popen", return_value=fake_proc):
        disp_loc = autopilot.spawn_background_job(
            prompt="Short research question for local cascade",
            task_type="research",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    jid_loc = disp_loc["job_id"]
    sat_all_busy = {"max_slots": 4, "busy_slots": 4, "free_slots": 0, "all_busy": True, "max_heavy_slots": 2, "heavy_busy_slots": 2, "heavy_free_slots": 0, "heavy_all_busy": True}
    loc_modes: List[str] = []

    def fake_local_cmd_run(ns: argparse.Namespace) -> Dict[str, Any]:
        loc_modes.append(str(ns.mode))
        return {"status": "OK", "task_id": "t_loc_casc", "channel": "local-llm", "pool": "local-llm", "result_md": "Local cascade OK"}

    with mock.patch.object(autopilot, "get_browser_slot_summary", return_value=sat_all_busy), mock.patch.object(
        autopilot, "read_local_llm_health_cached", return_value=(True, {"healthy": True})
    ), mock.patch.object(bridge, "cmd_run", side_effect=fake_local_cmd_run):
        rc_loc = autopilot._run_background_worker(jid_loc)

    assert rc_loc == 0
    assert loc_modes == ["local-llm"]
    rec_loc = autopilot.get_job(jid_loc)
    assert rec_loc is not None
    assert rec_loc["status"] == "done"
    assert rec_loc["cascade_reason"] == "heavy_slot_saturated_30s"
    assert rec_loc["pool"] == "local-llm"


# ---------------------------------------------------------------------------
# 6. Top-Level Worker Crash Trap + SIGTERM + cancel_job Race + 1x Auto-Retry
# ---------------------------------------------------------------------------


def test_w9_worker_crash_retry_auth_no_retry_and_sigterm_trap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = _isolated_env(tmp_path, monkeypatch)
    fake_proc = mock.MagicMock(pid=777201)
    fake_proc.poll.return_value = 0

    # 1) Transient ttft failure in attempt 0 -> retry_count 0 -> 1 succeeds on attempt 1
    with mock.patch("subprocess.Popen", return_value=fake_proc):
        disp_r = autopilot.spawn_background_job(
            prompt="Transient ttft retry test",
            task_type="research",
            model="4 Hydrogen",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    jid_r = disp_r["job_id"]
    calls = {"n": 0}

    def fake_ttft_then_ok(_ns: argparse.Namespace) -> Dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            sys.stderr.write("diagnostic-stderr-ttft-attempt-1\n")
            raise web_relay.WebRelayTimeoutError("Timed out in ttft", timeout_s=25, task_id="t_r1", phase="ttft")
        return {"status": "OK", "task_id": "t_r2", "channel": "browser-harness", "result_md": "Recovered on retry"}

    with mock.patch.object(web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}), mock.patch.object(
        bridge, "cmd_run", side_effect=fake_ttft_then_ok
    ):
        rc_r = autopilot._run_background_worker(jid_r)

    assert rc_r == 0
    assert calls["n"] == 2
    rec_r = autopilot.get_job(jid_r, include_result=True)
    assert rec_r is not None
    assert rec_r["status"] == "done"
    assert rec_r["retry_count"] == 1
    assert rec_r["last_phase"] == "ttft"
    assert "diagnostic-stderr-ttft-attempt-1" in rec_r.get("stderr_tail", "")

    # 2) Auth/captcha error -> 0 retries
    with mock.patch("subprocess.Popen", return_value=fake_proc):
        disp_a = autopilot.spawn_background_job(
            prompt="Auth failure zero retry test",
            task_type="research",
            model="4 Hydrogen",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    jid_a = disp_a["job_id"]
    auth_calls = {"n": 0}

    def fake_auth_fail(_ns: argparse.Namespace) -> Dict[str, Any]:
        auth_calls["n"] += 1
        raise web_relay.WebRelayAuthError("Web Gemini requires manual login (signin_required)")

    with mock.patch.object(web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}), mock.patch.object(
        bridge, "cmd_run", side_effect=fake_auth_fail
    ):
        rc_a = autopilot._run_background_worker(jid_a)

    assert rc_a == 1
    assert auth_calls["n"] == 1
    rec_a = autopilot.get_job(jid_a)
    assert rec_a is not None
    assert rec_a["status"] == "error"
    assert int(rec_a.get("retry_count") or 0) == 0

    # 3) Real detached worker subprocess killed via SIGTERM persists phase/rc/signal/stderr_tail
    jpath_sig = autopilot._job_file_path("bg-sigterm-trap-1")
    autopilot._atomic_write_json(
        jpath_sig,
        {
            "job_id": "bg-sigterm-trap-1",
            "status": "queued",
            "task_type": "research",
            "model": "4 Hydrogen",
            "thinking": "High",
            "mode": "auto",
            "prompt": "Sleep for SIGTERM test",
            "timeout_seconds": 30,
            "bridge_root": str(broot),
            "created_at_ts": time.time(),
        },
    )
    ready_sig = tmp_path / "sig_worker_ready.flag"
    runner_py = (
        f"from pathlib import Path\n"
        f"import sys, time\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        f"import autopilot\n"
        f"import bridge\n"
        f"def _slow(_ns):\n"
        f"    sys.stderr.write('worker-sigterm-stderr-evidence\\n')\n"
        f"    sys.stderr.flush()\n"
        f"    Path({str(ready_sig)!r}).write_text('1', encoding='utf-8')\n"
        f"    time.sleep(30)\n"
        f"bridge.cmd_run = _slow\n"
        f"raise SystemExit(autopilot._main(['_worker', '--job-id', 'bg-sigterm-trap-1']))\n"
    )
    with subprocess.Popen(
        [sys.executable, "-B", "-c", runner_py],
        env={**os.environ, "AGY_BRIDGE_JOBS_DIR": str(autopilot.jobs_dir()), "AGY_BRIDGE_ROOT": str(broot)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc:
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl:
            if ready_sig.exists():
                break
            time.sleep(0.02)
        assert ready_sig.exists(), "worker did not enter _slow in time"
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5.0)
    rec_sig = autopilot.get_job("bg-sigterm-trap-1")
    assert rec_sig is not None
    assert rec_sig["status"] == "error"
    assert rec_sig["signal"] == int(signal.SIGTERM)
    assert rec_sig["returncode"] == 128 + int(signal.SIGTERM)
    assert rec_sig["phase"] in ("probe", "nav", "send", "stream", "finalize")
    assert "worker-sigterm-stderr-evidence" in rec_sig.get("stderr_tail", "")

    # 4) cancel_job writes status='cancelled' FIRST, BEFORE SIGTERM, so cancelled job is never resurrected
    jpath_can = autopilot._job_file_path("bg-cancel-race-1")
    autopilot._atomic_write_json(
        jpath_can,
        {
            "job_id": "bg-cancel-race-1",
            "status": "queued",
            "task_type": "research",
            "model": "4 Hydrogen",
            "thinking": "High",
            "mode": "auto",
            "prompt": "Cancel race test",
            "timeout_seconds": 30,
            "bridge_root": str(broot),
            "created_at_ts": time.time(),
        },
    )
    with subprocess.Popen(
        [sys.executable, "-B", "-c", runner_py.replace("bg-sigterm-trap-1", "bg-cancel-race-1")],
        env={**os.environ, "AGY_BRIDGE_JOBS_DIR": str(autopilot.jobs_dir()), "AGY_BRIDGE_ROOT": str(broot)},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as proc_c:
        dl_c = time.monotonic() + 5.0
        while time.monotonic() < dl_c:
            cur_c = autopilot._read_job_file(jpath_can)
            if cur_c and cur_c.get("status") == "running":
                break
            time.sleep(0.02)
        c_res = autopilot.cancel_job("bg-cancel-race-1")
        assert c_res["ok"] is True and c_res["status"] == "cancelled"
        proc_c.wait(timeout=5.0)
    rec_can = autopilot.get_job("bg-cancel-race-1")
    assert rec_can is not None
    assert rec_can["status"] == "cancelled"


def test_w9_concurrent_respawn_dead_worker_once_spawns_single_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two concurrent callers must claim retry_count 0->1 at most once (spawns == 1)."""
    broot = _isolated_env(tmp_path, monkeypatch)
    jpath = autopilot._job_file_path("bg-concurrent-respawn-1")
    initial_rec = {
        "job_id": "bg-concurrent-respawn-1",
        "status": "running",
        "phase": "nav",
        "retry_count": 0,
        "task_type": "research",
        "model": "4 Hydrogen",
        "thinking": "High",
        "mode": "auto",
        "prompt": "Concurrent respawn test",
        "timeout_seconds": 30,
        "bridge_root": str(broot),
        "created_at_ts": time.time(),
    }
    autopilot._atomic_write_json(jpath, initial_rec)

    barrier = threading.Barrier(2)
    spawn_lock = threading.Lock()
    spawns = {"count": 0}
    results: List[Any] = []

    def fake_popen(*_args: Any, **_kwargs: Any) -> mock.MagicMock:
        with spawn_lock:
            spawns["count"] += 1
        p = mock.MagicMock(pid=888100 + spawns["count"])
        p.poll.return_value = None
        return p

    def _call() -> None:
        barrier.wait(timeout=3.0)
        res = autopilot._respawn_dead_worker_once(jpath, dict(initial_rec), "dead stderr tail")
        with spawn_lock:
            results.append(res)

    with mock.patch("subprocess.Popen", side_effect=fake_popen):
        threads = [threading.Thread(target=_call) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
            assert not t.is_alive()

    assert spawns["count"] == 1
    assert sum(1 for r in results if r is not None) == 1
    assert sum(1 for r in results if r is None) == 1
    final_rec = autopilot._read_job_file(jpath)
    assert final_rec is not None and final_rec["retry_count"] == 1
