#!/usr/bin/env python3
"""Regression tests for B10-v2 (hydration stall recovery + warm tab pool), B11 (thinking grace), and B12 (cascade budget)."""
from __future__ import annotations

import io
import json
import os
import stat
import sys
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


# ---------------------------------------------------------------------------
# B10-v2: Warm Tab Pool + Progress-Aware Stall Recovery + Telemetry Blocklist
# ---------------------------------------------------------------------------


def test_b10_v2_warm_tab_pool_lifecycle_isolation_and_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_relay.os, "getuid", lambda: 99999991)
    monkeypatch.setattr(web_relay.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path / "fake_home"))
    monkeypatch.delenv("AGY_BRIDGE_WARM_TABS_MAX", raising=False)
    assert web_relay.DEFAULT_WARM_TABS_MAX == 4
    assert web_relay.resolve_warm_tabs_max() == 4
    monkeypatch.setenv("AGY_BRIDGE_WARM_TABS_MAX", "2")

    ipc_dir = web_relay._resolve_relay_ipc_dir(create=True)
    assert stat.S_IMODE(ipc_dir.stat().st_mode) == 0o700

    # Safety invariant: user-owned / non-bridge-owned tab must NEVER be registered.
    assert (
        web_relay.register_warm_tab(
            "user-tab-1",
            url="https://gemini.google.com/u/1/app",
            account_idx=1,
            live_target_ids=["user-tab-1"],
            owned_by_bridge=False,
            now=1000.0,
        )
        is False
    )

    # Register two bridge-owned tabs (cap=2); third exceeds max-cap and is rejected.
    assert (
        web_relay.register_warm_tab(
            "bridge-tab-a",
            url="https://gemini.google.com/u/1/app",
            account_idx=1,
            live_target_ids=["bridge-tab-a", "bridge-tab-b", "bridge-tab-c"],
            now=1000.0,
        )
        is True
    )
    assert (
        web_relay.register_warm_tab(
            "bridge-tab-b",
            url="https://gemini.google.com/u/0/app",
            account_idx=0,
            live_target_ids=["bridge-tab-a", "bridge-tab-b", "bridge-tab-c"],
            now=1010.0,
        )
        is True
    )
    assert (
        web_relay.register_warm_tab(
            "bridge-tab-c",
            url="https://gemini.google.com/u/1/app",
            account_idx=1,
            live_target_ids=["bridge-tab-a", "bridge-tab-b", "bridge-tab-c"],
            now=1020.0,
        )
        is False
    )

    pool_file = ipc_dir / "warm_tabs.json"
    lock_file = ipc_dir / "warm_tabs.lock"
    assert pool_file.is_file()
    assert stat.S_IMODE(pool_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(lock_file.stat().st_mode) == 0o600

    # Tampered/non-owned record in JSON must be ignored on acquire.
    raw = json.loads(pool_file.read_text(encoding="utf-8"))
    raw["tabs"].append(
        {
            "targetId": "hijacked-user-tab",
            "url": "https://gemini.google.com/u/1/app",
            "account_idx": 1,
            "last_used_at": 1050.0,
            "owned_by_bridge": False,
        }
    )
    pool_file.write_text(json.dumps(raw), encoding="utf-8")

    # Account isolation: account 2 does not match account 1 or 0.
    assert (
        web_relay.acquire_warm_tab(
            account_idx=2,
            live_target_ids=["bridge-tab-a", "bridge-tab-b", "hijacked-user-tab"],
            now=1100.0,
        )
        is None
    )

    # Acquire account 1 pops bridge-tab-a (and never hijacked-user-tab).
    got = web_relay.acquire_warm_tab(
        account_idx=1,
        live_target_ids=["bridge-tab-a", "bridge-tab-b", "hijacked-user-tab"],
        now=1100.0,
    )
    assert got is not None and got["targetId"] == "bridge-tab-a"

    # TTL expiry (1800s): bridge-tab-b expires at 1010 + 1801 = 2811.
    assert (
        web_relay.acquire_warm_tab(
            account_idx=0,
            live_target_ids=["bridge-tab-b"],
            now=2811.0,
        )
        is None
    )

    # Stale target pruning removes targets absent from live_target_ids.
    assert (
        web_relay.register_warm_tab(
            "dead-tab",
            url="https://gemini.google.com/app",
            live_target_ids=["dead-tab"],
            now=3000.0,
        )
        is True
    )
    assert (
        web_relay.acquire_warm_tab(
            account_idx=None,
            live_target_ids=["other-live-tab"],
            now=3010.0,
        )
        is None
    )

    # AGY_BRIDGE_WARM_TABS_MAX=0 disables both register and acquire.
    monkeypatch.setenv("AGY_BRIDGE_WARM_TABS_MAX", "0")
    assert web_relay.resolve_warm_tabs_max() == 0
    assert (
        web_relay.register_warm_tab(
            "disabled-tab",
            url="https://gemini.google.com/app",
            live_target_ids=["disabled-tab"],
            now=3020.0,
        )
        is False
    )


def test_b10_v2_should_reload_stalled_tab_and_blocked_telemetry_urls() -> None:
    # Frozen SSR shell at interactive, bodyLen=19502, scripts=6 -> False < 15s, True >= 15s
    stalled = {"readyState": "interactive", "hasBox": False, "bodyLen": 19502, "scripts": 6}
    assert web_relay.should_reload_stalled_tab(stalled, unchanged_s=14.9) is False
    assert web_relay.should_reload_stalled_tab(stalled, unchanged_s=15.0) is True

    # Active hydration or ready box must NEVER trigger stall reload
    assert web_relay.should_reload_stalled_tab({**stalled, "scripts": 13}, unchanged_s=20.0) is False
    assert web_relay.should_reload_stalled_tab({**stalled, "bodyLen": 30001}, unchanged_s=20.0) is False
    assert web_relay.should_reload_stalled_tab({**stalled, "hasBox": True}, unchanged_s=20.0) is False
    assert web_relay.should_reload_stalled_tab({**stalled, "readyState": "complete"}, unchanged_s=20.0) is False

    # Telemetry blocklist covers non-essential trackers and excludes all Gemini core domains
    blocked = tuple(web_relay.BLOCKED_TELEMETRY_URL_PATTERNS)
    assert any("googletagmanager.com/gtm.js" in p for p in blocked)
    assert any("googletagmanager.com/gtag/js" in p for p in blocked)
    assert any("play.google.com/log" in p for p in blocked)
    core_domains = (
        "gemini.google.com",
        "gemini.gstatic.com",
        "www.gstatic.com",
        "accounts.google.com",
        "ogs.google.com",
        "lh3.googleusercontent.com",
        "fonts.gstatic.com",
    )
    for dom in core_domains:
        assert all(dom not in p for p in blocked), f"Core domain {dom} must never be blocked"


def test_b10_v2_harness_warm_pool_reuse_and_error_never_pooled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_relay.os, "getuid", lambda: 99999992)
    monkeypatch.setattr(web_relay.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("AGY_BRIDGE_WARM_TABS_MAX", "2")
    monkeypatch.delenv("AGY_BRIDGE_LEGACY_SINGLE_TAB", raising=False)

    assert web_relay.register_warm_tab(
        "warm-tab-1",
        url="https://gemini.google.com/u/1/app",
        account_idx=1,
        live_target_ids=["warm-tab-1"],
        now=1000.0,
    )

    script = web_relay._build_browser_harness_relay_script(
        task_id="t_warm_reuse",
        task_text="Ping warm tab",
        gemini_url="https://gemini.google.com/u/1/app",
        candidates=["4 Carbon"],
        thinking="High",
        timeout=60,
    )

    def _run_harness(*, fail_mid: bool, live_ids: List[str]) -> tuple[Dict[str, Any], List[tuple[str, dict]]]:
        cdp_calls: List[tuple[str, dict]] = []
        clock = {"t": 100.0}
        resp_count = {"n": 0}

        def fake_js(expr: str) -> Any:
            if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
                return ""
            if "signinVis" in expr:
                return {
                    "signinVis": False,
                    "url": "https://gemini.google.com/u/1/app",
                    "readyState": "complete",
                    "hasBox": True,
                    "hasModeBtn": True,
                }
            if "new-chat-button" in expr:
                resp_count["n"] = 0
                return True
            if "boxVis" in expr and "modeVis" in expr:
                return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 10}
            if "isStopActive" in expr and "stopActive" not in expr:
                return False
            if expr.strip() == "document.querySelectorAll('model-response').length":
                return resp_count["n"]
            if "bard-mode-menu-button" in expr and "getBoundingClientRect" in expr:
                return True
            if "cur_label" in expr or "btn.innerText" in expr:
                return "4 Carbon"
            if "execCommand" in expr or "Send message" in expr or ("model-response" in expr and "empty ||" in expr):
                return True
            if "stopActive" in expr and "imgCnt" in expr:
                if fail_mid:
                    raise RuntimeError("boom_warm_err")
                resp_count["n"] = 1
                return {
                    "count": 1,
                    "activeIdx": 0,
                    "stopActive": False,
                    "hasSpinner": False,
                    "err": False,
                    "len": 20,
                    "imgCnt": 0,
                    "svgCnt": 0,
                    "sig": "20:0:0:ok",
                    "unclosedFence": False,
                    "href": "https://gemini.google.com/u/1/app/chat123456",
                }
            if "window.__agyResp =" in expr:
                return 20
            if "window.__agyResp.slice(" in expr:
                return "# Result: t_warm_reuse\nOK"
            if expr.strip() == "location.href":
                return "https://gemini.google.com/u/1/app/chat123456"
            return ""

        def fake_cdp(method: str, **params: Any) -> Any:
            cdp_calls.append((method, params))
            if method == "Target.getTargets":
                return {"targetInfos": [{"targetId": tid} for tid in live_ids]}
            if method == "Target.createTarget":
                return {"targetId": "fresh-tab-9"}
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
            exec(compile(script, "<warm_test>", "exec"), ns, ns)
        parsed = web_relay._parse_harness_result_stdout(out.getvalue())
        assert parsed is not None
        return parsed, cdp_calls

    # 1) Warm tab reused (no Target.createTarget, no Page.navigate) and returned to pool (no Target.closeTarget).
    ok_res, ok_calls = _run_harness(fail_mid=False, live_ids=["warm-tab-1"])
    assert ok_res["ok"] is True
    assert ok_res["warm_pool"] is True
    assert ok_res["spa_reset_used"] is True
    methods_ok = [m for m, _ in ok_calls]
    assert "Target.createTarget" not in methods_ok
    assert "Page.navigate" not in methods_ok
    assert "Target.closeTarget" not in methods_ok
    assert "Network.setBlockedURLs" in methods_ok

    # Re-popping succeeds because clean release re-registered warm-tab-1.
    # 2) Error mid-run MUST close the tab and NEVER return it to the pool!
    err_res, err_calls = _run_harness(fail_mid=True, live_ids=["warm-tab-1"])
    assert err_res["ok"] is False
    assert any(m == "Target.closeTarget" and p.get("targetId") == "warm-tab-1" for m, p in err_calls)
    assert web_relay.acquire_warm_tab(account_idx=1, live_target_ids=["warm-tab-1"], now=1200.0) is None


def test_b10_v2_wait_ready_two_stage_stall_recovery() -> None:
    clock = {"t": 0.0}
    actions: List[str] = []
    tab_gen = {"n": 0}

    class _FakeTransport(web_relay._BaseTransport):
        def sleep(self, sec: float) -> None:
            clock["t"] += float(sec)

        def check_auth(self) -> str:
            return ""

        def reload(self, *, ignore_cache: bool = False) -> None:
            actions.append(f"reload:{ignore_cache}@t={clock['t']:.1f}")

        def eval_js(self, expr: str, arg: Any = None, timeout_s: float = 30.0) -> Any:
            del arg, timeout_s
            if "boxVis" in expr:
                if tab_gen["n"] >= 1 and clock["t"] >= 36.0:
                    return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 200, "bodyLen": 500000, "scripts": 72}
                return {"boxVis": False, "modeVis": False, "readyState": "interactive", "textLen": 10, "bodyLen": 19502, "scripts": 6, "pendingBoq": 1}
            if "signinVis" in expr:
                return {"signinVis": False, "url": "https://gemini.google.com/u/1/app", "readyState": "interactive", "hasBox": False, "hasModeBtn": False, "bodyLen": 19502, "scripts": 6, "pendingBoq": 1}
            return None

    def _respawn() -> None:
        tab_gen["n"] += 1
        actions.append(f"respawn@t={clock['t']:.1f}")

    with mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock["t"]):
        ok, reason = web_relay.GeminiRelayDriver(_FakeTransport()).wait_ready(
            max_wait=35.0, timeout_s=180.0, on_respawn_tab=_respawn
        )

    assert ok is True and reason == ""
    assert any(a.startswith("reload:False@") for a in actions)
    assert any(a.startswith("respawn@") for a in actions)


# ---------------------------------------------------------------------------
# B11: Thinking Grace + Stream Idle 90s + 4 Carbon High/XHigh 420s Timeout
# ---------------------------------------------------------------------------


def test_b11_should_extend_grace_thinking_and_idle_pause() -> None:
    assert web_relay.DEFAULT_STREAM_IDLE_SECONDS == 90.0

    # 1) max_len=0, stop_visible=True -> True within thinking_grace_s, False after expiry
    tr_think = web_relay.StreamSettleTracker(baseline_count=0)
    tr_think.update(text="", response_count=1, stop_visible=True, now=10.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_think, 100.0, 90.0, thinking_grace_s=180.0) is True
    tr_think.update(text="Show thinking", response_count=1, stop_visible=True, now=185.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_think, 185.0, 90.0, thinking_grace_s=180.0) is True
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_think, 285.0, 90.0, thinking_grace_s=180.0) is False

    # 2) max_len=0, stop_visible=False -> False immediately
    tr_idle = web_relay.StreamSettleTracker(baseline_count=0)
    tr_idle.update(text="", response_count=1, stop_visible=False, now=10.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_idle, 12.0, 90.0) is False

    # 3) 35s pause at base_dl when stream_idle_s=90.0 (even when grace_entered is False) -> True
    tr_pause = web_relay.StreamSettleTracker(baseline_count=0)
    tr_pause.update(text="Initial paragraph", response_count=1, stop_visible=False, now=100.0)
    assert tr_pause.grace_entered is False
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_pause, 135.0, 90.0) is True

    # 4) Once grace_entered=True and Stop disappears, > 15s returns False
    tr_done = web_relay.StreamSettleTracker(baseline_count=0)
    tr_done.update(text="Streaming chunk", response_count=1, stop_visible=True, now=100.0)
    tr_done.update(text="Streaming chunk", response_count=1, stop_visible=False, now=105.0)
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_done, 118.0, 90.0) is True
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_done, 121.0, 90.0) is False


def test_b11_default_timeout_420_for_carbon_high_xhigh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = autopilot.load_autopilot_config()

    assert bridge.resolve_default_timeout_s("4 Carbon", "High") == 420
    assert bridge.resolve_default_timeout_s("4 Carbon", "XHigh") == 420
    assert bridge.resolve_default_timeout_s("4 Carbon", "Medium") == 300
    assert bridge.resolve_default_timeout_s("4 Carbon", "Low") == 180

    assert autopilot.resolve_model_routing(cfg, model="4 Carbon", thinking="High") == ("4 Carbon", "High", 420)
    assert autopilot.resolve_model_routing(cfg, model="4 Carbon", thinking="XHigh") == ("4 Carbon", "XHigh", 420)
    assert autopilot.resolve_model_routing(cfg, model="4 Carbon", thinking="Medium") == ("4 Carbon", "Medium", 300)
    assert autopilot.resolve_model_routing(cfg, model="4 Carbon", thinking="Low") == ("4 Carbon", "Low", 180)

    # Explicit timeout override on CLI must not be clobbered
    p = bridge.build_parser()
    ns_exp = p.parse_args(["run", "--model", "4 Carbon", "--thinking", "High", "--timeout", "250", "hello"])
    assert ns_exp.timeout == 250 and ns_exp.timeout_explicit is True
    ns_def = p.parse_args(["run", "--model", "4 Carbon", "--thinking", "High", "hello"])
    assert getattr(ns_def, "timeout_explicit", False) is False

    # End-to-end cmd_run verifies default 420 vs explicit 250 reaches relay
    seen_timeouts: List[int] = []

    def _cap_harness(**kwargs: Any) -> Dict[str, Any]:
        seen_timeouts.append(int(kwargs["timeout"]))
        return {"result_md": f"# Result: {kwargs['task_id']}\n\nok\n", "selected_model": kwargs["model"], "latency_s": 0.1}

    bus_root = tmp_path / "cli_bus"
    assert bridge.main(["init", "--bridge-root", str(bus_root), "--no-sync"]) == 0
    with mock.patch.object(bridge.web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
        bridge.web_relay, "relay_via_browser_harness", side_effect=_cap_harness
    ):
        assert bridge.main(["run", "--bridge-root", str(bus_root), "--no-sync", "--synthetic", "--mode", "browser-harness", "--model", "4 Carbon", "--thinking", "High", "default carbon"]) == 0
        assert bridge.main(["run", "--bridge-root", str(bus_root), "--no-sync", "--synthetic", "--mode", "browser-harness", "--model", "4 Carbon", "--thinking", "High", "--timeout", "250", "explicit carbon"]) == 0
    assert seen_timeouts == [420, 250]


# ---------------------------------------------------------------------------
# B12: Bounded Cumulative Multi-Hop Model Cascade Budget
# ---------------------------------------------------------------------------


def test_b12_compute_cascade_budget_and_failover_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert bridge.compute_cascade_budget_s(180) == 360
    assert bridge.compute_cascade_budget_s(240) == 420
    assert bridge.compute_cascade_budget_s(300) == 480
    assert bridge.compute_cascade_budget_s(360) == 576
    assert bridge.compute_cascade_budget_s(420) == 600
    assert bridge.compute_cascade_budget_s(600) == 780

    root = tmp_path / "bus"
    (root / "00_STATE").mkdir(parents=True)
    cfg = {"model_cascade_enabled": True}

    # 1) Hop 0 burns 350s on 429 (budget=576s -> 226s left): Hop 1 gets clamped timeout=226s,
    #    then burns 200s (remaining=26s < 90s) -> Hop 2 aborts cleanly without 885s 3-hop runaway!
    clock = {"t": 1000.0}
    seen_hops: List[tuple[str, int]] = []

    def fake_harness(**kwargs: Any) -> Dict[str, Any]:
        seen_hops.append((kwargs["model"], kwargs["timeout"]))
        if kwargs["model"] == "4 Neon":
            clock["t"] += 350.0
            raise web_relay.WebRelayError("HTTP 429 Too Many Requests")
        clock["t"] += 200.0
        raise web_relay.WebRelayError("HTTP 429 Too Many Requests")

    with mock.patch.object(bridge.time, "monotonic", side_effect=lambda: clock["t"]), mock.patch.object(
        bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness
    ):
        with pytest.raises((bridge.BridgeError, web_relay.WebRelayError)) as exc_info:
            bridge._execute_web_relay_with_failover(
                root=root,
                task_id="t_b12_cap",
                selected_mode="browser-harness",
                task_text="Analyze",
                snapshot_path=None,
                extra_attachments=(),
                target_model="4 Neon",
                target_thinking="XHigh",
                timeout=360,
                explicit_gem_url="https://gemini.google.com/app",
                task_type="architecture",
                cfg=cfg,
                cdp_url="http://127.0.0.1:9222",
                llm_url="http://127.0.0.1:11435",
                llm_model="qwen",
                wait_allow_seconds=10.0,
                upload_timeout=10.0,
                debug_upload=False,
                active_port_file=None,
                tool_mode="",
                assets_out_dir=None,
                use_warm=True,
                cold=False,
                strict_warm=False,
                pool_size=None,
                inline_fallback=False,
                prompt_chars=10,
                has_files_or_diff=False,
                allow_cross_pool_fallback=False,
            )

    assert seen_hops == [("4 Neon", 360), ("4 Hydrogen", 226)]
    assert "cascade_budget_exhausted" in str(exc_info.value)
    assert "hops=2" in str(exc_info.value)

    # 2) Non-retryable signin_required / captcha short-circuits immediately with 0 fallback hops!
    for auth_msg in ("signin_required", "captcha challenge detected", "access_denied"):
        auth_hops: List[str] = []

        def fake_auth(**kwargs: Any) -> Dict[str, Any]:
            auth_hops.append(kwargs["model"])
            raise web_relay.WebRelayAuthError(auth_msg)

        with mock.patch.object(bridge.web_relay, "relay_via_browser_harness", side_effect=fake_auth):
            with pytest.raises((bridge.BridgeError, web_relay.WebRelayAuthError)):
                bridge._execute_web_relay_with_failover(
                    root=root,
                    task_id="t_b12_auth",
                    selected_mode="browser-harness",
                    task_text="Analyze",
                    snapshot_path=None,
                    extra_attachments=(),
                    target_model="4 Neon",
                    target_thinking="XHigh",
                    timeout=360,
                    explicit_gem_url="https://gemini.google.com/app",
                    task_type="architecture",
                    cfg=cfg,
                    cdp_url="http://127.0.0.1:9222",
                    llm_url="http://127.0.0.1:11435",
                    llm_model="qwen",
                    wait_allow_seconds=10.0,
                    upload_timeout=10.0,
                    debug_upload=False,
                    active_port_file=None,
                    tool_mode="",
                    assets_out_dir=None,
                    use_warm=True,
                    cold=False,
                    strict_warm=False,
                    pool_size=None,
                    inline_fallback=False,
                    prompt_chars=10,
                    has_files_or_diff=False,
                    allow_cross_pool_fallback=False,
                )
        assert auth_hops == ["4 Neon"]


def test_b12_harness_internal_upstream_error_cascade_respects_budget() -> None:
    script = web_relay._build_browser_harness_relay_script(
        task_id="t_b12_harness",
        task_text="Ping",
        gemini_url="https://gemini.google.com/app",
        candidates=["4 Neon", "4 Carbon", "4 Hydrogen"],
        thinking="XHigh",
        timeout=360,
    )
    assert "CASCADE_BUDGET_S = 576" in script

    clock = {"t": 1000.0}
    models_tried: List[str] = []

    def fake_js(expr: str) -> Any:
        if "authSel" in expr and "accounts.google.com" in expr and "return state" not in expr:
            return ""
        if "boxVis" in expr and "modeVis" in expr:
            return {"boxVis": True, "modeVis": True, "readyState": "complete", "textLen": 100}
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
            # Hop 0 burns 350s then hits upstream error; Hop 1 burns 200s (total 550s, <90s left of 576s) -> Hop 2 skipped
            clock["t"] += 350.0 if len(models_tried) <= 1 else 200.0
            return {"count": 1, "activeIdx": 0, "stopActive": False, "hasSpinner": False, "err": True, "len": 0, "imgCnt": 0, "svgCnt": 0, "sig": "", "unclosedFence": False, "href": "https://gemini.google.com/app"}
        return ""

    def fake_cdp(method: str, **params: Any) -> Any:
        if method == "Target.createTarget":
            return {"targetId": "tab-b12"}
        if method == "Target.attachToTarget":
            return {"sessionId": "sess-b12"}
        if method == "Runtime.evaluate":
            return {"result": {"value": fake_js(params.get("expression", ""))}}
        return {}

    out = io.StringIO()
    ns = {"list_tabs": lambda include_chrome=False: [], "current_tab": lambda: {}, "cdp": fake_cdp, "wait": lambda s: clock.__setitem__("t", clock["t"] + float(s))}
    with mock.patch("sys.stdout", out), mock.patch("time.monotonic", side_effect=lambda: clock["t"]), mock.patch("time.sleep", return_value=None):
        exec(compile(script, "<b12_harness>", "exec"), ns, ns)
    parsed = web_relay._parse_harness_result_stdout(out.getvalue())
    assert parsed is not None and parsed["ok"] is False
    assert "cascade_budget_exhausted" in parsed["error"]
    assert "hops=2" in parsed["error"]
    assert "4 Hydrogen" not in models_tried


# ---------------------------------------------------------------------------
# B31, B32 & Dual-Cascade Elimination / sub_timeout Cap
# ---------------------------------------------------------------------------


def test_b31_bare_app_grace_guard_and_no_double_cascade_tag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    # 1) should_extend_grace refuses 180s thinking grace on bare /app with 0 responses
    tr_bare = web_relay.StreamSettleTracker(baseline_count=0)
    tr_bare.update(text="", response_count=0, stop_visible=True, now=10.0, href_or_path="https://gemini.google.com/u/1/app")
    assert tr_bare.ack is True
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_bare, 420.0, 90.0, thinking_grace_s=180.0) is False

    # 2) Non-bare /app/<cid> OR response_count > initial_count grants thinking grace
    tr_cid = web_relay.StreamSettleTracker(baseline_count=0)
    tr_cid.update(text="", response_count=0, stop_visible=True, now=10.0, href_or_path="https://gemini.google.com/u/1/app/abc123def")
    assert web_relay.GeminiRelayDriver.should_extend_grace(tr_cid, 420.0, 90.0, thinking_grace_s=180.0) is True

    # 3) Already-tagged cascade_budget_exhausted error does NOT get double-tagged
    err_already = web_relay.WebRelayError("Upstream fail [cascade_budget_exhausted: remaining=10.0s < 90.0s]")
    elig, reason = bridge._is_failover_eligible_error(err_already)
    assert (elig, reason) == (False, "cascade_budget_exhausted")

    root = tmp_path / "bus_b31"
    (root / "00_STATE").mkdir(parents=True)
    calls: List[str] = []

    def _fail_already(**kwargs: Any) -> Dict[str, Any]:
        calls.append(kwargs["model"])
        raise err_already

    with mock.patch.object(bridge.web_relay, "relay_via_browser_harness", side_effect=_fail_already):
        with pytest.raises((bridge.BridgeError, web_relay.WebRelayError)) as exc_info:
            bridge._execute_web_relay_with_failover(
                root=root,
                task_id="t_b31_nodup",
                selected_mode="browser-harness",
                task_text="Analyze",
                snapshot_path=None,
                extra_attachments=(),
                target_model="4 Neon",
                target_thinking="XHigh",
                timeout=360,
                explicit_gem_url="https://gemini.google.com/app",
                task_type="architecture",
                cfg={"model_cascade_enabled": True},
                cdp_url="http://127.0.0.1:9222",
                llm_url="http://127.0.0.1:11435",
                llm_model="qwen",
                wait_allow_seconds=10.0,
                upload_timeout=10.0,
                debug_upload=False,
                active_port_file=None,
                tool_mode="",
                assets_out_dir=None,
                use_warm=True,
                cold=False,
                strict_warm=False,
                pool_size=None,
                inline_fallback=False,
                prompt_chars=10,
                has_files_or_diff=False,
                allow_cross_pool_fallback=False,
            )
    assert calls == ["4 Neon"]
    assert str(exc_info.value).count("cascade_budget_exhausted") == 1


def test_b32_cb_excludes_upload_and_submit_not_accepted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_harness = tmp_path / "browser-harness"
    fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_harness.chmod(0o755)
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_HARNESS", str(fake_harness))
    broot = tmp_path / "cb_bus"

    def _cp(payload: Dict[str, Any]) -> Any:
        import subprocess
        return subprocess.CompletedProcess([str(fake_harness)], 0, stdout="AGY_RELAY_RESULT_JSON:" + json.dumps(payload) + "\n", stderr="")

    for bad_payload in (
        {"ok": False, "upload_error": True, "error": "upload_stall: Timed out waiting for chip"},
        {"ok": False, "upload_error": True, "error": "Could not locate compatible non-image file upload input"},
        {"ok": False, "error": "submit_not_accepted on model 4 Neon (stuck on bare /app after 95.1s)"},
    ):
        with mock.patch.object(web_relay.subprocess, "run", return_value=_cp(bad_payload)):
            with pytest.raises(web_relay.WebRelayError):
                web_relay.relay_via_browser_harness("t_b32", "hi", bridge_root=broot, max_parallel_tabs=6, pace_seconds=0.0)
        assert web_relay.get_effective_parallel_tabs(broot, 6) == (6, 0.0)

    # Direct record_browser_slot_failure also excludes upload_stall & submit_not_accepted
    for msg in ("upload_stall: chip stall", "submit_not_accepted on model 4 Neon"):
        web_relay.record_browser_slot_failure(broot, 6, msg)
        web_relay.record_browser_slot_failure(broot, 6, msg)
    assert web_relay.get_effective_parallel_tabs(broot, 6) == (6, 0.0)


def test_dual_cascade_eliminated_and_sub_timeout_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    fake_harness = tmp_path / "browser-harness"
    fake_harness.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_harness.chmod(0o755)
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_HARNESS", str(fake_harness))
    bus_root = tmp_path / "dual_bus"
    assert bridge.main(["init", "--bridge-root", str(bus_root), "--no-sync"]) == 0

    seen_candidates: List[List[str]] = []
    seen_sub_timeouts: List[int] = []

    def _fake_sub(cmd: Any, **kwargs: Any) -> Any:
        import subprocess
        req_file = (kwargs.get("env") or {}).get("AGY_RELAY_REQ_FILE")
        assert req_file and Path(req_file).is_file()
        req_data = json.loads(Path(req_file).read_text(encoding="utf-8"))
        seen_candidates.append(list(req_data["candidates"]))
        seen_sub_timeouts.append(int(kwargs["timeout"]))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout="AGY_RELAY_RESULT_JSON:" + json.dumps({"ok": True, "result_md": "# Result: t\n\nOK", "selected_model": "4 Neon", "latency_s": 0.1}) + "\n",
            stderr="",
        )

    with mock.patch.object(web_relay.subprocess, "run", side_effect=_fake_sub), mock.patch.object(
        web_relay, "is_browser_harness_available", return_value=True
    ):
        assert bridge.main(["run", "--bridge-root", str(bus_root), "--no-sync", "--synthetic", "--mode", "browser-harness", "--model", "4 Neon", "--thinking", "XHigh", "Check single hop"]) == 0

    assert seen_candidates == [["4 Neon"]]
    assert seen_sub_timeouts[0] <= web_relay.compute_cascade_budget_s(420) + 60
    assert seen_sub_timeouts[0] == 660
