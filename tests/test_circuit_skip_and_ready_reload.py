"""Regression tests for circuit-breaker skip accounting, m2_hook gating, readyState=complete reload, and tunnel-verified tripping."""
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

import analytics
import autopilot
import pool_router
import web_relay

ROOT = Path(__file__).resolve().parents[1]
GUARD_SCRIPTS = ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
if str(GUARD_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(GUARD_SCRIPTS))
import agy_guard  # noqa: E402
import mcp_server  # noqa: E402


def test_mcp_handle_run_logs_skipped_not_error_when_breaker_skips_spawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(b_root))
    monkeypatch.setenv("HOME", str(tmp_path))

    monkeypatch.setattr(
        autopilot,
        "spawn_background_job",
        lambda **kw: {
            "dispatched": False,
            "skipped": True,
            "skip_reason": "web_circuit_open",
            "reason": "chrome_network_error:tunnel_timeout",
            "remaining_s": 120.0,
        },
    )

    body_str, is_err = mcp_server._handle_run_tool(
        {"prompt": "Digest this file", "background": True, "source": "m2_hook"},
        ctx={"cwd": str(tmp_path), "env": {"AGY_BRIDGE_ROOT": str(b_root)}},
    )
    assert is_err is False
    parsed = json.loads(body_str)
    assert parsed["skipped"] is True

    # Ensure funnel records status=skipped, NOT status=error (0 bridge_runs_errored)
    funnel_p = b_root.parent / "telemetry" / "guard_funnel.jsonl"
    if not funnel_p.exists():
        funnel_p = b_root / "telemetry" / "guard_funnel.jsonl"
    rows = [json.loads(ln) for ln in funnel_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    br_rows = [r for r in rows if (r.get("event") or r.get("event_type")) == "bridge_run"]
    assert br_rows and all(r.get("status") == "skipped" for r in br_rows)
    rep = analytics.compute_usage_report(funnel_p.parent, days=14, include_synthetic=True)
    by_st = rep["bridge_runs"]["by_status"]
    assert by_st.get("error", 0) == 0
    assert by_st.get("skipped", 0) == 1
    assert rep["bridge_runs"].get("error_rate_pct", 0.0) == 0.0


def test_m2_speculative_web_digest_gate_respects_open_and_half_open_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True, exist_ok=True)

    # 1) Active open breaker -> skips immediately without probing
    web_relay.trip_web_circuit_breaker(b_root, reason="chrome_network_error:tunnel_timeout", ttl_s=150.0, now=1000.0)
    monkeypatch.setattr(time, "time", lambda: 1050.0)
    probed: List[float] = []
    monkeypatch.setattr(web_relay, "probe_gemini_proxy_reachability", lambda **kw: probed.append(1.0) or {"ok": True, "reason": "ok"})
    assert mcp_server._should_skip_speculative_web_digest(b_root) is True
    assert probed == []

    # 2) Expired network breaker + failing tunnel probe -> re-trips with exponential backoff (300s) and skips
    monkeypatch.setattr(time, "time", lambda: 1160.0)
    monkeypatch.setattr(
        web_relay,
        "probe_gemini_proxy_reachability",
        lambda **kw: {"ok": False, "reason": "tunnel_connect_failed:HTTP/1.1 502 Bad Gateway"},
    )
    assert mcp_server._should_skip_speculative_web_digest(b_root) is True
    brk2 = web_relay.read_web_circuit_breaker(b_root, now=1161.0)
    assert brk2["open"] is True
    assert brk2["consecutive_network_trips"] == 2
    assert brk2["ttl_s"] == 300.0

    # 3) Expired network breaker + healthy tunnel probe -> resets breaker and allows dispatch
    monkeypatch.setattr(time, "time", lambda: 1470.0)
    monkeypatch.setattr(web_relay, "probe_gemini_proxy_reachability", lambda **kw: {"ok": True, "reason": "ok"})
    assert mcp_server._should_skip_speculative_web_digest(b_root) is False
    brk3 = web_relay.read_web_circuit_breaker(b_root, now=1471.0)
    assert brk3["open"] is False
    assert brk3["consecutive_network_trips"] == 0


def test_wait_ready_reloads_and_respawns_stalled_complete_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    # Mirrors office /u/1/ failure: readyState=complete, hasBox=false, bodyLen=33148, scripts=21
    state = {"reloaded": 0, "respawned": 0}

    def _make_driver(recover_on: str) -> web_relay.GeminiRelayDriver:
        def _js_fn(expr: str) -> Any:
            if "location.reload()" in expr:
                state["reloaded"] += 1
                return None
            if "auth_gate:" in expr:
                return ""
            recovered = (recover_on == "reload" and state["reloaded"] > 0) or (recover_on == "respawn" and state["respawned"] > 0)
            if "signinVis" in expr:
                return {
                    "url": "https://gemini.google.com/u/1/",
                    "readyState": "complete",
                    "hasBox": recovered,
                    "hasModeBtn": recovered,
                    "signinVis": False,
                    "bodyLen": 33148,
                    "scripts": 21,
                    "pendingBoq": 0,
                }
            if "boxVis" in expr and "modeVis" in expr:
                return {"readyState": "complete", "boxVis": recovered, "modeVis": recovered, "textLen": 120, "bodyLen": 33148, "scripts": 21}
            return None

        t = web_relay._HarnessTransport(js_fn=_js_fn, wait_fn=lambda _s: None, legacy_single_tab=True)
        return web_relay.GeminiRelayDriver(t)

    # Case 1: recovers after 1 reload on readyState=complete shell
    ok1, rsn1 = _make_driver("reload").wait_ready(ready_timeout_s=0.05)
    assert ok1 is True and rsn1 == "" and state["reloaded"] == 1

    # Case 2: reload alone fails, respawn recovers (non-short override)
    state["reloaded"] = 0
    state["respawned"] = 0

    def _on_respawn() -> None:
        state["respawned"] += 1

    t_clock = [100.0]

    def _fake_mono() -> float:
        t_clock[0] += 3.0
        return t_clock[0]

    monkeypatch.setattr(web_relay.time, "monotonic", _fake_mono)
    ok2, rsn2 = _make_driver("respawn").wait_ready(max_wait=5.0, timeout_s=60.0, on_respawn_tab=_on_respawn)
    assert ok2 is True and rsn2 == ""
    assert state["reloaded"] == 1 and state["respawned"] == 1


def test_raise_parsed_relay_error_trips_breaker_on_ready_timeout_when_proxy_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True, exist_ok=True)
    msg = "timeout_waiting_for_gemini_ready(url=https://gemini.google.com/app,readyState=complete,hasBox=false,hasModeBtn=false)"

    # 1) Proxy configured AND tunnel probe fails -> trips network breaker and raises WebRelayCircuitOpenError
    monkeypatch.delenv("AGY_BRIDGE_DISABLE_READY_TIMEOUT_TUNNEL_PROBE", raising=False)
    monkeypatch.setattr(web_relay, "_resolve_probe_proxy_url", lambda proxy_url=None: "http://127.0.0.1:7890")
    monkeypatch.setattr(
        web_relay,
        "probe_gemini_proxy_reachability",
        lambda timeout_s=2.0, proxy_url=None: {"ok": False, "reason": "tunnel_connect_failed:HTTP/1.1 502 Bad Gateway"},
    )
    with pytest.raises(web_relay.WebRelayCircuitOpenError) as exc_open:
        web_relay._raise_parsed_relay_error({"ok": False, "error": msg}, "t1", 120, "ego-browser", bridge_root=b_root)
    assert "502 Bad Gateway" in str(exc_open.value)
    brk = web_relay.read_web_circuit_breaker(b_root)
    assert brk["open"] is True
    assert brk["reason"].startswith("chrome_network_error:tunnel_connect_failed")

    # 2) Proxy healthy -> raises regular WebRelayError without tripping breaker
    web_relay.clear_web_circuit_breaker(b_root)
    monkeypatch.setattr(
        web_relay,
        "probe_gemini_proxy_reachability",
        lambda timeout_s=2.0, proxy_url=None: {"ok": True, "reason": "ok"},
    )
    with pytest.raises(web_relay.WebRelayError) as exc_plain:
        web_relay._raise_parsed_relay_error({"ok": False, "error": msg}, "t2", 120, "ego-browser", bridge_root=b_root)
    assert not isinstance(exc_plain.value, web_relay.WebRelayCircuitOpenError)
    assert web_relay.read_web_circuit_breaker(b_root)["open"] is False


def test_predigest_dirty_hot_files_skips_when_web_breaker_open_and_local_unhealthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    big = repo / "big.py"
    big.write_text("\n".join(f"x_{i} = {i}" for i in range(200)), encoding="utf-8")

    monkeypatch.setattr(agy_guard, "_resolve_hot_mcp_sock", lambda: "/tmp/fake.sock")
    monkeypatch.setattr(agy_guard, "_with_session_state", lambda *a, **kw: False)
    monkeypatch.setattr(
        agy_guard,
        "_run_git_bounded",
        lambda *a, **kw: type("R", (), {"returncode": 0, "stdout": " M big.py\n"})(),
    )
    monkeypatch.setattr(agy_guard, "_is_web_circuit_breaker_open", lambda _br=None: True)
    monkeypatch.setattr(agy_guard, "_read_local_llm_health_cached_fast", lambda _cfg: False)
    fired: List[Any] = []
    monkeypatch.setattr(agy_guard, "_fire_and_forget_uds_digest", lambda *a, **kw: fired.append(a) or True)

    res = agy_guard._predigest_dirty_hot_files("agy", str(repo), {"p1_hot_file_predigest": True, "m2_predigest_inline": True}, {}, "hybrid")
    assert res is False
    assert fired == []


def test_ego_js_wait_ready_detects_chrome_error_and_reloads_stalled_complete() -> None:
    assert "chrome_network_error:" in web_relay._EGO_GEMINI_CORE_JS
    assert "ERR_TUNNEL_CONNECTION_FAILED" in web_relay._EGO_GEMINI_CORE_JS
    assert "!st || !st.boxVis" in web_relay._EGO_GEMINI_CORE_JS


def test_generate_local_4b_digest_passes_llm_url_for_omlx_bearer_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_hdr_kwargs: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        pool_router,
        "probe_local_llm_cached",
        lambda *a, **kw: (True, {"healthy": True, "models": ["qwen4-oQ4e-mtp"]}),
    )

    class _FakeResp:
        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *a: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({"choices": [{"message": {"content": "summary ok"}}]}).encode("utf-8")

    class _FakeOpener:
        def open(self, req: Any, timeout: float = 15.0) -> _FakeResp:
            return _FakeResp()

    monkeypatch.setattr(pool_router, "_loopback_opener", lambda: _FakeOpener())
    real_bu = pool_router._bu()

    def _fake_hdrs(ke: Any = None, **kw: Any) -> Dict[str, str]:
        seen_hdr_kwargs.append({"ke": ke, **kw})
        return {"Content-Type": "application/json", "Authorization": "Bearer test-omlx"}

    monkeypatch.setattr(real_bu, "build_local_llm_headers", _fake_hdrs)
    out = pool_router.generate_local_4b_digest("a.py", "def f():\n    return 1\n", endpoint=pool_router.OMLX_CHAT_URL, cfg={})
    assert out == "summary ok"
    assert seen_hdr_kwargs and seen_hdr_kwargs[0].get("llm_url") == pool_router.OMLX_CHAT_URL

    # Passing endpoint=None with a profile returning None falls back cleanly to default :11435 (not "None/v1/...")
    monkeypatch.setattr(pool_router, "detect_host_capability_profile", lambda **kw: {"local_llm_url": None, "local_llm_source": "default"})
    seen_hdr_kwargs.clear()
    out2 = pool_router.generate_local_4b_digest("b.py", "def g():\n    return 2\n", endpoint=None, cfg={})
    assert out2 == "summary ok"
    assert seen_hdr_kwargs and seen_hdr_kwargs[0].get("llm_url") == pool_router.DEFAULT_LOCAL_LLM_URL
