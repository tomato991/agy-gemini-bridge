"""Regression tests for macOS oMLX auth discovery, log_compress fallback, Sidecar ego-browser, and bridge_run funnel correlation."""
import http.server
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

import _bridge_util
import analytics
import bridge
import pool_router
import swarm_sidecar


ROOT = Path(__file__).resolve().parents[1]
GUARD_SCRIPTS = ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
if str(GUARD_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(GUARD_SCRIPTS))
import agy_guard  # noqa: E402


def test_omlx_loopback_api_key_precedence_and_host_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OMLX_API_KEY", raising=False)
    monkeypatch.delenv("CUSTOM_LOCAL_KEY", raising=False)
    omlx_dir = tmp_path / ".omlx"
    omlx_dir.mkdir(parents=True)
    (omlx_dir / "settings.json").write_text(
        json.dumps({"auth": {"api_key": "omlx-file-secret-123"}}), encoding="utf-8"
    )

    # 1) Loopback :9999 resolves key from ~/.omlx/settings.json
    h_9999 = _bridge_util.build_local_llm_headers(llm_url="http://127.0.0.1:9999/v1/chat/completions")
    assert h_9999["Authorization"] == "Bearer omlx-file-secret-123"
    h_lh = _bridge_util.build_local_llm_headers(llm_url="http://localhost:9999/v1/models", content_type_json=False)
    assert h_lh == {"Authorization": "Bearer omlx-file-secret-123"}

    # 2) OMLX_API_KEY overrides ~/.omlx/settings.json
    monkeypatch.setenv("OMLX_API_KEY", "omlx-env-secret-456")
    h_env = _bridge_util.build_local_llm_headers(llm_url="http://127.0.0.1:9999/v1/chat/completions")
    assert h_env["Authorization"] == "Bearer omlx-env-secret-456"

    # 3) Explicit api_key_env / api_key takes highest precedence
    monkeypatch.setenv("CUSTOM_LOCAL_KEY", "explicit-env-789")
    h_exp = _bridge_util.build_local_llm_headers("CUSTOM_LOCAL_KEY", llm_url="http://127.0.0.1:9999/v1/chat/completions")
    assert h_exp["Authorization"] == "Bearer explicit-env-789"
    h_direct = _bridge_util.build_local_llm_headers("CUSTOM_LOCAL_KEY", api_key="direct-000", llm_url="http://127.0.0.1:9999/v1/chat/completions")
    assert h_direct["Authorization"] == "Bearer direct-000"

    # 4) Security boundary: NEVER leak oMLX key to other ports or non-loopback hosts
    for forbidden in (
        "http://127.0.0.1:11435/v1/chat/completions",
        "http://127.0.0.1:8080/v1/chat/completions",
        "http://203.0.113.10:9999/v1/chat/completions",
        "https://127.0.0.1:9999/v1/chat/completions",
        "https://evil.example:9999/v1/chat/completions",
    ):
        hdrs = _bridge_util.build_local_llm_headers(llm_url=forbidden)
        assert "Authorization" not in hdrs, f"unexpected auth header leaked to {forbidden}"


def test_probe_local_llm_cached_uses_omlx_auth_and_relay_scrubs_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OMLX_API_KEY", "super-secret-omlx-key")
    seen_auth: List[str] = []

    class _AuthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            auth = self.headers.get("Authorization", "")
            seen_auth.append(auth)
            if auth != "Bearer super-secret-omlx-key":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"error":"unauthorized"}')
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"data": [{"id": "Qwen3.5-35B-Test"}]}).encode("utf-8"))

        def do_POST(self) -> None:
            clen = int(self.headers.get("Content-Length") or 0)
            if clen > 0:
                self.rfile.read(clen)
            auth = self.headers.get("Authorization", "")
            seen_auth.append(auth)
            body = f"upstream echoed {auth}".encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AuthHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        test_url = f"http://127.0.0.1:{port}/v1/chat/completions"
        monkeypatch.setattr(_bridge_util, "_is_omlx_loopback_url", lambda u: str(u or "").startswith(f"http://127.0.0.1:{port}/"))
        ok, info = pool_router.probe_local_llm_cached(
            test_url, ttl_s=10.0, allow_live_probe=True, cache_dir=tmp_path, force_probe=True
        )
        assert ok is True
        assert info["models"] == ["Qwen3.5-35B-Test"]
        assert seen_auth[-1] == "Bearer super-secret-omlx-key"

        with pytest.raises(bridge.BridgeError) as exc_info:
            bridge._relay_via_local_llm("t1", "hello", test_url, "Qwen3.5-35B-Test", timeout=5, cfg={})
        assert "super-secret-omlx-key" not in str(exc_info.value)
        assert "[REDACTED]" in str(exc_info.value)
    finally:
        server.shutdown()
        server.server_close()


def test_log_compress_falls_back_to_auto_when_local_llm_cached_unhealthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    cache_path = tmp_path / "local_llm_health.json"
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache_path))
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(tmp_path / "guard_cache"))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    cfg_dir = tmp_path / ".config" / "agy-gemini-bridge"
    cfg_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_BRIDGE_GUARD_CONFIG", str(cfg_dir / "guard.json"))
    (cfg_dir / "guard.json").write_text(
        json.dumps({"mode": "advisory", "autopilot": True, "p1_log_compress_enabled": True, "p1_log_compress_precompact": False}),
        encoding="utf-8",
    )

    sent_frames: List[Dict[str, Any]] = []
    monkeypatch.setattr(agy_guard, "_fire_and_forget_uds_frames", lambda frames: sent_frames.extend(frames) or len(frames))

    def _run_failed_cmd(tag: str) -> Dict[str, Any]:
        sent_frames.clear()
        raw_err = (f"Traceback (most recent call last):\nE   AssertionError: boom {tag}!\n" + ("X" * 4300))[:4300]
        assert 4096 < len(raw_err.encode("utf-8")) <= 4500
        payload = {
            "conversationId": f"conv-{tag}",
            "cwd": str(tmp_path),
            "toolCall": {"id": f"tid-{tag}", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
            "tool_response": {"exitCode": 1, "output": raw_err},
        }
        agy_guard.evaluate_hook("agy", "PostToolUse", payload)
        assert len(sent_frames) == 1
        return sent_frames[0]["params"]

    # 1) No health cache yet -> preserves legacy local-llm route for <=4500 chars
    p_absent = _run_failed_cmd("absent")
    assert p_absent["mode"] == "local-llm"
    assert p_absent["source"] == "log_compress"

    # 2) Fresh unhealthy cache -> routes to auto (4 Hydrogen / High) instead of doomed local-llm
    now = time.time()
    cache_path.write_text(
        json.dumps({"healthy": False, "llm_url": "http://127.0.0.1:11435/v1/chat/completions", "checked_at": now, "expires_at": now + 180.0, "ttl_s": 180.0}),
        encoding="utf-8",
    )
    p_unhealthy = _run_failed_cmd("unhealthy")
    assert p_unhealthy["mode"] == "auto"
    assert p_unhealthy["model"] == "4 Hydrogen"
    assert p_unhealthy["thinking"] == "High"
    assert p_unhealthy["source"] == "log_compress"

    # 3) Fresh healthy cache -> routes back to local-llm (0 cloud tokens)
    cache_path.write_text(
        json.dumps({"healthy": True, "llm_url": "http://127.0.0.1:11435/v1/chat/completions", "checked_at": now, "expires_at": now + 180.0, "ttl_s": 180.0}),
        encoding="utf-8",
    )
    p_healthy = _run_failed_cmd("healthy")
    assert p_healthy["mode"] == "local-llm"


def test_sidecar_governor_recognizes_macos_ego_browser_and_dispatches_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True)
    base_cfg = {
        "mode": "advisory",
        "autopilot": True,
        "sidecar_enabled": True,
        "browser_policy": "existing-first",
        "local_llm_auto": False,
    }
    slots = {"max_slots": 4, "busy_slots": 0, "free_slots": 4, "legacy_lock_held": False}
    pool = {"healthy_accounts": 1, "accounts": [{"url": "https://gemini.google.com/app", "status": "healthy"}]}

    # 1) Explicit ego_probe enables web_allowed with web_channel="ego-browser"
    gov = swarm_sidecar.evaluate_governor(
        b_root,
        base_cfg,
        now=1700000000.0,
        state={},
        chrome_probe={"reachable": False, "state": "unreachable"},
        ego_probe={"reachable": True, "state": "ego_browser_ready", "channel": "ego-browser"},
        slot_summary=slots,
        account_pool=pool,
        local_health=(False, {"healthy": False, "reason": "disabled"}),
        active_jobs_list=[],
        web_breaker={"open": False},
        proxy_audit={"split_brain": False},
    )
    assert gov["web_allowed"] is True
    assert gov["web_reason"] == "ok"
    assert gov["web_channel"] == "ego-browser"

    # 2) Live darwin probe (chrome_probe=None) uses ego-browser when executable and policy allows,
    #    and fails closed under browser_policy="existing-only".
    ego_bin = tmp_path / "ego-browser"
    ego_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ego_bin.chmod(0o700)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("AGY_BRIDGE_EGO_BROWSER", str(ego_bin))
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")  # Matches launchd plist environment
    monkeypatch.setattr(swarm_sidecar, "probe_chrome_devtools_fast", lambda **kw: {"reachable": False, "state": "unreachable"})

    gov_mac = swarm_sidecar.evaluate_governor(
        b_root,
        base_cfg,
        now=1700000000.0,
        state={},
        slot_summary=slots,
        account_pool=pool,
        local_health=(False, {"healthy": False, "reason": "disabled"}),
        active_jobs_list=[],
        web_breaker={"open": False},
        proxy_audit={"split_brain": False},
    )
    assert gov_mac["web_allowed"] is True
    assert gov_mac["web_channel"] == "ego-browser"

    # Also verify daemon cfg=None path where launchd AGY_BRIDGE_NO_LAUNCH=1 coerces browser_policy
    monkeypatch.setenv("HOME", str(tmp_path))
    gcfg_dir = tmp_path / ".config" / "agy-gemini-bridge"
    gcfg_dir.mkdir(parents=True, exist_ok=True)
    (gcfg_dir / "guard.json").write_text(
        json.dumps({"mode": "advisory", "autopilot": True, "browser_policy": "existing-first", "local_llm_auto": False}),
        encoding="utf-8",
    )
    daemon_cfg = swarm_sidecar._load_sidecar_config(None)
    assert daemon_cfg["browser_policy"] == "existing-only"
    assert swarm_sidecar._probe_ego_browser_for_sidecar(daemon_cfg)["reachable"] is True
    (gcfg_dir / "guard.json").write_text(
        json.dumps({"mode": "advisory", "autopilot": True, "browser_policy": "existing-only", "local_llm_auto": False}),
        encoding="utf-8",
    )
    assert swarm_sidecar._probe_ego_browser_for_sidecar(swarm_sidecar._load_sidecar_config(None))["reachable"] is False

    gov_existing_only = swarm_sidecar.evaluate_governor(
        b_root,
        {**base_cfg, "browser_policy": "existing-only"},
        now=1700000000.0,
        state={},
        slot_summary=slots,
        account_pool=pool,
        local_health=(False, {"healthy": False, "reason": "disabled"}),
        active_jobs_list=[],
        web_breaker={"open": False},
        proxy_audit={"split_brain": False},
    )
    assert gov_existing_only["web_allowed"] is False
    assert gov_existing_only["web_reason"] == "chrome_unreachable"

    # 3) _dispatch_sidecar_job uses mode="ego-browser" without no_launch for ego channel,
    #    and preserves Zero Cold-Storm (mode="auto", no_launch=True) for Chrome channel.
    calls: List[Dict[str, Any]] = []
    seen_no_launch_env: List[Any] = []

    class _FakeAP:
        @staticmethod
        def spawn_background_job(**kwargs: Any) -> Dict[str, Any]:
            calls.append(kwargs)
            seen_no_launch_env.append(os.environ.get("AGY_BRIDGE_NO_LAUNCH"))
            return {"dispatched": True, "job_id": f"job-{len(calls)}", "source": kwargs["source"]}

    monkeypatch.setattr(swarm_sidecar, "_try_mod", lambda name: _FakeAP if name == "autopilot" else None)
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    item = {"kind": "audit", "prompt": "audit diff", "title": "Audit", "project": str(tmp_path)}
    swarm_sidecar._dispatch_sidecar_job(b_root, item, base_cfg, use_local=False, web_channel="ego-browser")
    assert os.environ.get("AGY_BRIDGE_NO_LAUNCH") == "1"
    swarm_sidecar._dispatch_sidecar_job(b_root, item, base_cfg, use_local=False, web_channel="auto")

    assert calls[0]["mode"] == "ego-browser"
    assert calls[0]["no_launch"] is False
    assert calls[0]["reuse_existing"] is False
    assert seen_no_launch_env[0] is None
    assert calls[1]["mode"] == "auto"
    assert calls[1]["no_launch"] is True
    assert calls[1]["reuse_existing"] is True
    assert seen_no_launch_env[1] == "1"


def test_auto_trigger_followed_correlates_bridge_run_by_decision_id(tmp_path: Path) -> None:
    t_dir = tmp_path / "telemetry"
    t_dir.mkdir(parents=True)
    rows = [
        # Episode 1: triggered with did-1a & did-1b, followed by TWO m2_hook bridge_run(complete) events -> counts as 1 followed episode
        {"schema_version": 2, "event_id": "e1", "ts": "2026-12-13T08:00:00Z", "date_local": "2026-12-13", "event": "guard_decision", "action": "nudge", "reason": "large_file_budget_reached", "session_hash": "sessA", "episode_id": 1, "decision_id": "did-1a"},
        {"schema_version": 2, "event_id": "e2", "ts": "2026-12-13T08:00:05Z", "date_local": "2026-12-13", "event": "guard_decision", "action": "nudge", "reason": "cumulative_budget_reached", "session_hash": "sessA", "episode_id": 1, "decision_id": "did-1b"},
        {"schema_version": 2, "event_id": "e3", "ts": "2026-12-13T08:00:10Z", "date_local": "2026-12-13", "event": "bridge_run", "status": "complete", "source": "m2_hook", "decision_id": "did-1a", "last_decision_id": "did-1a"},
        {"schema_version": 2, "event_id": "e4", "ts": "2026-12-13T08:00:20Z", "date_local": "2026-12-13", "event": "bridge_run", "status": "complete", "source": "mcp_run", "decision_id": "did-1b", "last_decision_id": "did-1b"},
        # Episode 2: triggered with did-2, only log_compress & error ran -> MUST NOT count as followed!
        {"schema_version": 2, "event_id": "e5", "ts": "2026-12-13T08:05:00Z", "date_local": "2026-12-13", "event": "guard_decision", "action": "nudge", "reason": "heavy_intent_prompt", "session_hash": "sessB", "episode_id": 1, "decision_id": "did-2"},
        {"schema_version": 2, "event_id": "e6", "ts": "2026-12-13T08:05:10Z", "date_local": "2026-12-13", "event": "bridge_run", "status": "complete", "source": "log_compress", "decision_id": "did-2", "last_decision_id": "did-2"},
        {"schema_version": 2, "event_id": "e7", "ts": "2026-12-13T08:05:12Z", "date_local": "2026-12-13", "event": "bridge_run", "status": "error", "source": "mcp_run", "decision_id": "did-2", "last_decision_id": "did-2"},
        # Episode 3: triggered with did-3, followed by mcp_background -> counts as 2nd followed episode
        {"schema_version": 2, "event_id": "e8", "ts": "2026-12-13T08:10:00Z", "date_local": "2026-12-13", "event": "guard_decision", "action": "nudge", "reason": "everyday_intent_prompt", "session_hash": "sessC", "episode_id": 1, "decision_id": "did-3"},
        {"schema_version": 2, "event_id": "e9", "ts": "2026-12-13T08:10:15Z", "date_local": "2026-12-13", "event": "bridge_run", "status": "complete", "source": "mcp_background", "decision_id": "did-3", "last_decision_id": "did-3"},
    ]
    (t_dir / "guard_funnel.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    # Test BOTH cached daily path AND exact since_ts window path
    for res in (
        analytics.summarize_guard_funnel_auto_triggers(t_dir, today_only=False),
        analytics.summarize_guard_funnel_auto_triggers(t_dir, since_ts=1797148000.0),
    ):
        assert res["distinct_triggered_episodes"] == 3
        assert res["triggers_followed"] == 2
        assert res["episodes_started"] == 2
        assert res["episodes_collected"] == 2
        assert res["conversion_rate_pct"] == pytest.approx(66.7, abs=0.1)
        assert res["followed_by_day"] == {"2026-12-13": 2}
