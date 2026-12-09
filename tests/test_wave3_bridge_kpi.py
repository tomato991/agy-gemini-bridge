#!/usr/bin/env python3
"""Behavior-only tests for Wave 3 Slice PR-W3-2: local-llm overflow failover, 402 isolation, and wall-clock KPIs."""
from __future__ import annotations

import http.server
import json
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import analytics  # noqa: E402
import bridge  # noqa: E402
import pool_router  # noqa: E402
import usage_report  # noqa: E402
import web_relay  # noqa: E402


def _iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _start_mock_llm_server(
    *,
    chat_status: int = 200,
    chat_body: Optional[Dict[str, Any]] = None,
) -> Tuple[http.server.HTTPServer, str, List[Dict[str, Any]]]:
    calls: List[Dict[str, Any]] = []
    payload = chat_body if chat_body is not None else {"choices": [{"message": {"content": "local ok"}}]}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"Qwen3.5-4B"}]}')

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            calls.append({"path": self.path, "body": raw})
            self.send_response(chat_status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        def log_message(self, *_args: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions", calls


def _start_mock_http_api_server(
    *,
    status_code: int = 402,
    body: Optional[Dict[str, Any]] = None,
) -> Tuple[http.server.HTTPServer, str, List[str]]:
    hits: List[str] = []
    payload = body if body is not None else {"error": {"code": status_code, "message": "prepayment credits are depleted"}}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length)
            hits.append(self.path)
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        def log_message(self, *_args: Any) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/v1beta", hits


def _setup_isolated_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    guard_cfg: Optional[Dict[str, Any]] = None,
) -> Dict[str, Path]:
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    broot = tmp_path / "bridge_work"
    broot.mkdir(parents=True, exist_ok=True)
    tdir = tmp_path / "telemetry"
    tdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_BRIDGE_NO_SYNC", "1")
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(tmp_path / "local_health.json"))
    monkeypatch.setenv("AGY_BRIDGE_HTTP_API_STATE", str(tmp_path / "http_api_billing.json"))
    monkeypatch.setenv("AGY_BRIDGE_ACCOUNT_HEALTH_CACHE", str(tmp_path / "acct_health.json"))
    cfg_dir = home / ".config" / "agy-gemini-bridge"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "guard.json"
    cfg_path.write_text(json.dumps(guard_cfg or {}), encoding="utf-8")
    for cache_dict in analytics._CACHES.values():
        cache_dict.clear()
    for cache_dict in (
        usage_report._MEM_TX_DISK_CACHE,
        usage_report._MEM_TX_DIR_CACHE,
        usage_report._MEM_TX_PARSED,
        usage_report._MEM_SETTLED_AGG_CACHE,
        usage_report._MEM_TL_CACHE,
        usage_report._MEM_PRICE_CACHE,
        usage_report._MEM_SNAP_CACHE,
        usage_report._MEM_SESS_ALIAS_CACHE,
        usage_report._MEM_SIDECAR_SUM_CACHE,
    ):
        cache_dict.clear()
    usage_report._MEM_W8_METRICS_CACHE.clear()
    return {"home": home, "bridge_root": broot, "telemetry": tdir, "guard_cfg": cfg_path}


def test_part_a_local_llm_overflow_auto_failover_to_hydrogen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    srv, llm_url, llm_calls = _start_mock_llm_server(
        chat_status=400,
        chat_body={"error": {"code": 400, "message": "request exceeds the available context size", "type": "exceed_context_size"}},
    )
    try:
        env = _setup_isolated_env(
            tmp_path,
            monkeypatch,
            guard_cfg={
                "local_llm_auto": True,
                "local_llm_url": llm_url,
                "local_llm_max_chars": 6000,
                "local_llm_max_input_tokens": 1800,
                "api_pool_enabled": False,
                "response_cache_ttl_s": 0,
            },
        )
        captured_web: List[Dict[str, Any]] = []

        def _fake_harness(**kwargs: Any) -> Dict[str, Any]:
            captured_web.append(dict(kwargs))
            return {
                "result_md": f"# Result: {kwargs['task_id']}\n\nweb hydrogen fallback ok\n",
                "selected_model": kwargs.get("model"),
                "channel": "browser-harness",
            }

        with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
            web_relay, "relay_via_browser_harness", side_effect=_fake_harness
        ):
            rc = bridge.main(
                [
                    "run",
                    "--bridge-root",
                    str(env["bridge_root"]),
                    "--no-sync",
                    "--llm-url",
                    llm_url,
                    "--title",
                    "overflow_test",
                    "Summarize short prompt that hits n_ctx",
                ]
            )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["mode"] == "browser-harness"
        assert out["selected_model"] == "4 Hydrogen"
        assert out["fallback_used"] is True
        assert out["channel_failover_from"] == "local-llm"
        assert out["channel_failover_reason"] == "local_llm_context_overflow"
        assert out["cascade_hops"] >= 1
        assert len(llm_calls) == 1
        assert len(captured_web) == 1
        assert captured_web[0]["model"] == "4 Hydrogen"
        assert captured_web[0]["thinking"] == "High"

        # Server must remain marked healthy after prompt context overflow
        healthy, health_info = pool_router.probe_local_llm_cached(llm_url, allow_live_probe=False)
        assert healthy is True
        assert health_info.get("reason") == "ok"
    finally:
        srv.shutdown()
        srv.server_close()


def test_part_a_explicit_mode_local_llm_raises_overflow_with_zero_web_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, llm_url, llm_calls = _start_mock_llm_server(
        chat_status=400,
        chat_body={"error": {"message": "context_length_exceeded: n_ctx=4096"}},
    )
    try:
        env = _setup_isolated_env(
            tmp_path,
            monkeypatch,
            guard_cfg={"local_llm_auto": True, "local_llm_url": llm_url, "response_cache_ttl_s": 0},
        )
        web_calls: List[Any] = []
        with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
            web_relay, "relay_via_browser_harness", side_effect=lambda **kw: web_calls.append(kw)
        ):
            with pytest.raises(bridge.BridgeContextOverflowError) as ei:
                args = bridge.build_parser().parse_args(
                    [
                        "run",
                        "--bridge-root",
                        str(env["bridge_root"]),
                        "--no-sync",
                        "--mode",
                        "local-llm",
                        "--llm-url",
                        llm_url,
                        "--title",
                        "explicit_local_overflow",
                        "Short prompt",
                    ]
                )
                bridge.cmd_run(args)
        assert isinstance(ei.value, bridge.BridgeError)
        assert len(llm_calls) == 1
        assert len(web_calls) == 0
    finally:
        srv.shutdown()
        srv.server_close()


def test_part_a_preflight_token_gate_and_relay_lazy_failover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    srv, llm_url, llm_calls = _start_mock_llm_server(
        chat_status=400,
        chat_body={"error": {"message": "maximum context length exceeded (n_ctx=4096)"}},
    )
    try:
        env = _setup_isolated_env(
            tmp_path,
            monkeypatch,
            guard_cfg={
                "local_llm_auto": True,
                "local_llm_url": llm_url,
                "local_llm_max_chars": 6000,
                "local_llm_max_input_tokens": 1800,
                "response_cache_ttl_s": 0,
            },
        )
        with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True):
            # Oversized token count rejects local-llm and selects web
            m_over, _ = bridge.select_auto_mode(
                llm_url=llm_url,
                prompt_chars=1500,
                prompt_tokens=2200,
                local_llm_auto=True,
                cfg={"local_llm_url": llm_url, "local_llm_max_input_tokens": 1800},
            )
            assert m_over == "browser-harness"

            # Short prompt tokens still auto-selects local-llm
            m_ok, _ = bridge.select_auto_mode(
                llm_url=llm_url,
                prompt_chars=200,
                prompt_tokens=100,
                local_llm_auto=True,
                cfg={"local_llm_url": llm_url, "local_llm_max_input_tokens": 1800},
            )
            assert m_ok == "local-llm"

            # Backward compatibility when prompt_tokens is omitted
            m_compat, _ = bridge.select_auto_mode(
                llm_url=llm_url,
                prompt_chars=200,
                local_llm_auto=True,
                cfg={"local_llm_url": llm_url},
            )
            assert m_compat == "local-llm"

        # Dense CJK prompt (<6000 chars, >1800 tokens) skips local-llm via pre-flight gate
        dense_text = "\u6d4b\u8bd5" * 700  # 1400 CJK chars ~= 2100 tokens > 1800
        web_calls: List[Dict[str, Any]] = []

        def _fake_harness(**kwargs: Any) -> Dict[str, Any]:
            web_calls.append(dict(kwargs))
            return {
                "result_md": f"# Result: {kwargs['task_id']}\n\nweb ok\n",
                "selected_model": kwargs.get("model"),
                "channel": "browser-harness",
            }

        with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
            web_relay, "relay_via_browser_harness", side_effect=_fake_harness
        ):
            rc = bridge.main(
                [
                    "run",
                    "--bridge-root",
                    str(env["bridge_root"]),
                    "--no-sync",
                    "--llm-url",
                    llm_url,
                    "--title",
                    "dense_preflight",
                    dense_text,
                ]
            )
        assert rc == 0
        _ = capsys.readouterr()
        assert len(llm_calls) == 0
        assert len(web_calls) == 1

        # Relay command (prefer_gem_slots=True) lazily prepares browser payload on local-llm overflow
        assert (
            bridge.main(
                [
                    "pack",
                    "--bridge-root",
                    str(env["bridge_root"]),
                    "--no-sync",
                    "--type",
                    "research",
                    "--title",
                    "relay_lazy",
                    "--instructions",
                    "Short instructions",
                ]
            )
            == 0
        )
        pack_out = json.loads(capsys.readouterr().out)
        tid = pack_out["taskId"]
        with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
            web_relay, "relay_via_browser_harness", side_effect=_fake_harness
        ):
            rc_relay = bridge.main(
                [
                    "relay",
                    "--bridge-root",
                    str(env["bridge_root"]),
                    "--no-sync",
                    "--task-id",
                    tid,
                    "--mode",
                    "auto",
                    "--llm-url",
                    llm_url,
                ]
            )
        assert rc_relay == 0
        relay_out = json.loads(capsys.readouterr().out)
        assert relay_out["mode"] == "browser-harness"
        assert relay_out["channel_failover_from"] == "local-llm"
        assert relay_out["channel_failover_reason"] == "local_llm_context_overflow"
        assert len(llm_calls) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_part_a_cascade_advances_past_local_llm_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    srv, llm_url, llm_calls = _start_mock_llm_server(
        chat_status=400,
        chat_body={"error": {"message": "exceed_context_size"}},
    )
    try:
        env = _setup_isolated_env(
            tmp_path,
            monkeypatch,
            guard_cfg={
                "local_llm_auto": False,
                "local_llm_url": llm_url,
                "allow_local_heavy_fallback": True,
                "api_pool_enabled": False,
                "response_cache_ttl_s": 0,
            },
        )
        seen_models: List[str] = []

        def _fake_harness(**kwargs: Any) -> Dict[str, Any]:
            m = str(kwargs.get("model") or "")
            seen_models.append(m)
            if "Neon" in m:
                raise web_relay.WebRelayError("HTTP 429 rate limit on 4 Neon")
            return {"result_md": f"# Result: {kwargs['task_id']}\n\nrecovered on {m}\n", "selected_model": m, "channel": "browser-harness"}

        cascade = [("web-gemini", "4 Neon", "XHigh"), ("local-llm", "Qwen3.5-4B", "Low"), ("web-gemini", "4 Hydrogen", "High")]
        with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
            web_relay, "relay_via_browser_harness", side_effect=_fake_harness
        ), mock.patch.object(pool_router, "build_model_cascade", return_value=cascade):
            rc = bridge.main(
                [
                    "run",
                    "--bridge-root",
                    str(env["bridge_root"]),
                    "--no-sync",
                    "--llm-url",
                    llm_url,
                    "--title",
                    "cascade_local_overflow",
                    "Prompt",
                ]
            )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["selected_model"] == "4 Hydrogen"
        assert seen_models == ["4 Neon", "4 Hydrogen"]
        assert len(llm_calls) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_part_b_http_api_402_cooldown_does_not_mask_web_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srv, api_url, api_hits = _start_mock_http_api_server(status_code=402)
    try:
        monkeypatch.setenv("AGY_GEMINI_API_KEY", "test-secret-key-402")
        cfg = {
            "local_llm_auto": False,
            "api_pool_enabled": True,
            "api_pool_key_env": "AGY_GEMINI_API_KEY",
            "api_pool_base_url": api_url,
            "api_pool_billing_cooldown_seconds": 3600,
            "response_cache_ttl_s": 0,
        }
        env = _setup_isolated_env(tmp_path, monkeypatch, guard_cfg=cfg)

        # Case 1: Pre-tripped 402 cooldown skips http-api and preserves original browser-harness exception
        pool_router.trip_http_api_billing_cooldown(cfg, api_key="test-secret-key-402", detail="prepayment depleted", status_code=402)
        cascade = [("web-gemini", "4 Neon", "XHigh"), ("http-api", "gemini-2.5-pro", "High")]
        with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
            web_relay, "relay_via_browser_harness", side_effect=web_relay.WebRelayTimeoutError("browser stall waiting on Gemini")
        ), mock.patch.object(pool_router, "build_model_cascade", return_value=cascade):
            with pytest.raises(bridge.BridgeTimeoutError) as ei:
                bridge.cmd_run(
                    bridge.build_parser().parse_args(
                        [
                            "run",
                            "--bridge-root",
                            str(env["bridge_root"]),
                            "--no-sync",
                            "--title",
                            "mask_test_1",
                            "Test prompt",
                        ]
                    )
                )
        msg = str(ei.value)
        assert "browser stall waiting on Gemini" in msg
        assert "billing cooldown" not in msg.lower()
        assert "http api billing exhausted" not in msg.lower()
        assert len(api_hits) == 0

        # Case 2: Clear cooldown, trigger live 402 after web failure -> trips cooldown, does not mask original error
        pool_router.clear_http_api_billing_cooldown(cfg)
        with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
            web_relay, "relay_via_browser_harness", side_effect=web_relay.WebRelayError("HTTP 429 rate_limit from Gemini UI")
        ), mock.patch.object(pool_router, "build_model_cascade", return_value=cascade):
            with pytest.raises(bridge.BridgeError) as ei2:
                bridge.cmd_run(
                    bridge.build_parser().parse_args(
                        [
                            "run",
                            "--bridge-root",
                            str(env["bridge_root"]),
                            "--no-sync",
                            "--title",
                            "mask_test_2",
                            "Test prompt",
                        ]
                    )
                )
        msg2 = str(ei2.value)
        assert msg2.startswith("HTTP 429 rate_limit from Gemini UI")
        assert "HTTP API billing exhausted" not in msg2
        assert "prior_hops:" in msg2 and "402" in msg2
        assert len(api_hits) == 1
        avail_after, info_after = pool_router.check_http_api_available(cfg)
        assert avail_after is False
        assert str(info_after.get("reason", "")).startswith("billing_cooldown_402")

        # Case 3: Explicit --mode http-api still raises clear billing cooldown error
        with pytest.raises(bridge.BridgeError, match="HTTP API pool is in billing cooldown after HTTP 402"):
            bridge.cmd_run(
                bridge.build_parser().parse_args(
                    [
                        "run",
                        "--bridge-root",
                        str(env["bridge_root"]),
                        "--no-sync",
                        "--mode",
                        "http-api",
                        "--title",
                        "explicit_http_api",
                        "Test prompt",
                    ]
                )
            )
    finally:
        srv.shutdown()
        srv.server_close()


def test_part_b_harness_fallback_skips_cooled_down_http_api_and_trips_live_402(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    api_srv, api_url, api_hits = _start_mock_http_api_server(status_code=402)
    llm_srv, llm_url, _ = _start_mock_llm_server(chat_status=200)
    try:
        monkeypatch.setenv("AGY_GEMINI_API_KEY", "test-secret-key-hf")
        cfg = {
            "local_llm_auto": False,
            "local_llm_url": "http://127.0.0.1:9/v1/chat/completions",
            "api_pool_enabled": True,
            "api_pool_key_env": "AGY_GEMINI_API_KEY",
            "api_pool_base_url": api_url,
            "api_pool_billing_cooldown_seconds": 3600,
            "response_cache_ttl_s": 0,
        }
        env = _setup_isolated_env(tmp_path, monkeypatch, guard_cfg=cfg)
        pool_router.trip_http_api_billing_cooldown(cfg, api_key="test-secret-key-hf", detail="credits depleted", status_code=402)

        missing_port = tmp_path / "missing_active_port"
        with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
            web_relay, "relay_via_browser_harness", side_effect=web_relay.WebRelayError("browser-harness relay failed: daemon didn't come up")
        ):
            with pytest.raises(bridge.BridgeError) as ei:
                bridge.cmd_run(
                    bridge.build_parser().parse_args(
                        [
                            "run",
                            "--bridge-root",
                            str(env["bridge_root"]),
                            "--no-sync",
                            "--cdp-url",
                            "http://127.0.0.1:9",
                            "--devtools-active-port-file",
                            str(missing_port),
                            "--llm-url",
                            "http://127.0.0.1:9/v1/chat/completions",
                            "--title",
                            "hf_skip_402",
                            "Prompt",
                        ]
                    )
                )
        msg = str(ei.value)
        assert "daemon didn't come up" in msg
        assert "HTTP API pool is in billing cooldown" not in msg
        assert len(api_hits) == 0

        # Live 402 inside _harness_fallback trips cooldown and continues to local-llm
        pool_router.clear_http_api_billing_cooldown(cfg)
        cfg["local_llm_url"] = llm_url
        cfg["local_llm_auto"] = True
        env["guard_cfg"].write_text(json.dumps(cfg), encoding="utf-8")
        with mock.patch.object(web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
            web_relay, "relay_via_browser_harness", side_effect=web_relay.WebRelayError("browser-harness relay failed: daemon didn't come up")
        ):
            rc = bridge.main(
                [
                    "run",
                    "--bridge-root",
                    str(env["bridge_root"]),
                    "--no-sync",
                    "--model",
                    "4 Hydrogen",
                    "--cdp-url",
                    "http://127.0.0.1:9",
                    "--devtools-active-port-file",
                    str(missing_port),
                    "--llm-url",
                    llm_url,
                    "--title",
                    "hf_live_402",
                    "Prompt",
                ]
            )
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["mode"] == "local-llm"
        assert len(api_hits) == 1
        avail_after, _ = pool_router.check_http_api_available(cfg)
        assert avail_after is False
    finally:
        api_srv.shutdown()
        api_srv.server_close()
        llm_srv.shutdown()
        llm_srv.server_close()


def test_part_c_wall_clock_occupancy_lane_split_and_cache_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup_isolated_env(
        tmp_path,
        monkeypatch,
        guard_cfg={
            "gemini_account_indices": [0],
            "max_parallel_tabs": 6,
            "max_heavy_tabs": 4,
        },
    )
    now = datetime.now(timezone.utc).timestamp()
    d_local = datetime.fromtimestamp(now).astimezone().strftime("%Y-%m-%d")
    ts = _iso(now - 600)

    # Heavy web: 2000s (Neon/XHigh) + 2500s (Carbon/High) = 4500s (>3600s to test >100% uncapped 1-tab)
    # Fast web: 600s (4 Hydrogen/High)
    # Local 4B: 900s
    # Response-cache hit: 500s (must be excluded from web & local wall-clock occupancy)
    rows = [
        {
            "task_id": "t_heavy_neon",
            "event_type": "collect",
            "status": "ok",
            "ts_utc": ts,
            "date_local": d_local,
            "pool": "web-gemini",
            "channel": "browser-harness",
            "web_model": "4 Neon",
            "thinking_level": "XHigh",
            "raw_input_tokens_est": 5000,
            "condensed_result_tokens_est": 500,
            "latency_s": 2000.0,
            "synthetic": False,
        },
        {
            "task_id": "t_heavy_xhigh_hdr",
            "event_type": "collect",
            "status": "ok",
            "ts_utc": ts,
            "date_local": d_local,
            "pool": "web-gemini",
            "channel": "browser-harness",
            "web_model": "Pro",
            "thinking_level": "XHigh",
            "raw_input_tokens_est": 5000,
            "condensed_result_tokens_est": 500,
            "latency_s": 2500.0,
            "synthetic": False,
        },
        {
            "task_id": "t_fast_hydrogen",
            "event_type": "collect",
            "status": "ok",
            "ts_utc": ts,
            "date_local": d_local,
            "pool": "web-gemini",
            "channel": "browser-harness",
            "web_model": "4 Hydrogen",
            "thinking_level": "High",
            "raw_input_tokens_est": 4000,
            "condensed_result_tokens_est": 400,
            "latency_s": 600.0,
            "synthetic": False,
        },
        {
            "task_id": "t_local_4b",
            "event_type": "collect",
            "status": "ok",
            "ts_utc": ts,
            "date_local": d_local,
            "pool": "local-llm",
            "channel": "local-llm",
            "web_model": "Qwen3.5-4B",
            "raw_input_tokens_est": 1000,
            "condensed_result_tokens_est": 100,
            "local_llm_tokens_est": 1100,
            "latency_s": 900.0,
            "synthetic": False,
        },
        {
            "task_id": "t_cache_reuse",
            "event_type": "collect",
            "status": "ok",
            "ts_utc": ts,
            "date_local": d_local,
            "pool": "response-cache",
            "channel": "response-cache",
            "web_model": "4 Neon",
            "digest_cache_hit": True,
            "raw_input_tokens_est": 8000,
            "condensed_result_tokens_est": 800,
            "latency_s": 500.0,
            "synthetic": False,
        },
    ]
    (env["telemetry"] / "offload_events.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )

    rep = usage_report.build_usage_report(env["bridge_root"], hours=1, usage_json_path=tmp_path / "missing.json")
    pc = rep["pools_and_compression"]
    assert pc["web_gemini_latency_s"] == 5100.0
    assert pc["web_heavy_tasks"] == 2
    assert pc["web_heavy_latency_s"] == 4500.0
    assert pc["web_fast_tasks"] == 1
    assert pc["web_fast_latency_s"] == 600.0
    assert pc["local_llm_latency_s"] == 900.0

    ut = rep["utilization"]
    # Legacy keys preserved
    assert ut["web_gemini_tasks"] == 3
    assert ut["local4b_tasks"] == 1
    assert ut["web_pool_capacity_tasks"] == 100.0
    assert ut["web_pool_utilization_pct"] == 3.0
    assert ut["local4b_utilization_pct"] == pytest.approx(100.0 / 600.0, abs=0.002)

    # New honest wall-clock occupancy KPIs (not clamped > 100%)
    assert ut["window_seconds"] == 3600.0
    assert ut["web_total_slots"] == 6
    assert ut["web_heavy_slots"] == 4
    assert ut["web_fast_slots"] == 2
    assert ut["web_gemini_latency_s"] == 5100.0
    assert ut["local4b_latency_s"] == 900.0
    assert ut["web_wall_clock_occupancy_1tab_pct"] == pytest.approx(100.0 * 5100.0 / 3600.0, abs=0.001)
    assert ut["web_wall_clock_occupancy_1tab_pct"] > 100.0
    assert ut["web_wall_clock_occupancy_total_tabs_pct"] == pytest.approx(100.0 * 5100.0 / (3600.0 * 6), abs=0.001)
    assert ut["web_heavy_tasks"] == 2
    assert ut["web_heavy_latency_s"] == 4500.0
    assert ut["web_heavy_occupancy_pct"] == pytest.approx(100.0 * 4500.0 / (3600.0 * 4), abs=0.001)
    assert ut["web_fast_tasks"] == 1
    assert ut["web_fast_latency_s"] == 600.0
    assert ut["web_fast_occupancy_pct"] == pytest.approx(100.0 * 600.0 / (3600.0 * 2), abs=0.001)
    assert ut["local4b_wall_clock_occupancy_pct"] == 25.0

    rendered = usage_report.render_usage_terminal(rep)
    assert "Slot Load       :" in rendered
    assert "Wall-Clock Occ." in rendered
    assert "1-tab=" in rendered and "total-tabs=" in rendered
    assert "Heavy-Lane=" in rendered and "Fast-Lane=" in rendered
    assert "4x" not in rendered

    # Edge case: fast_slots == 0 (max_heavy_tabs == max_parallel_tabs) must return 0.0 safely
    env["guard_cfg"].write_text(
        json.dumps({"gemini_account_indices": [0], "max_parallel_tabs": 4, "max_heavy_tabs": 4}),
        encoding="utf-8",
    )
    for cache_dict in analytics._CACHES.values():
        cache_dict.clear()
    rep0 = usage_report.build_usage_report(env["bridge_root"], hours=1, usage_json_path=tmp_path / "missing.json")
    assert rep0["utilization"]["web_fast_slots"] == 0
    assert rep0["utilization"]["web_fast_occupancy_pct"] == 0.0

    # Omitted-key fallback in usage_report uses single-account defaults (4 total, 2 heavy, 2 fast)
    env["guard_cfg"].write_text(json.dumps({"gemini_account_indices": [0]}), encoding="utf-8")
    for cache_dict in analytics._CACHES.values():
        cache_dict.clear()
    rep_def = usage_report.build_usage_report(env["bridge_root"], hours=1, usage_json_path=tmp_path / "missing.json")
    assert rep_def["utilization"]["web_total_slots"] == 4
    assert rep_def["utilization"]["web_heavy_slots"] == 2
    assert rep_def["utilization"]["web_fast_slots"] == 2
