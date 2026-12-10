#!/usr/bin/env python3
"""Wave 9.8 offline fault-injection tests for exponential breaker backoff, tunnel pre-probe, and pre-spawn gate."""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import autopilot  # noqa: E402
import bridge  # noqa: E402
import web_relay  # noqa: E402


def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Tuple[Path, Path]:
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
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("all_proxy", raising=False)
    return broot, jdir


def _closed_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _MockConnectServer:
    """Minimal loopback TCP server capturing raw bytes and emitting a configurable CONNECT response."""

    def __init__(self, response_bytes: Optional[bytes] = None, *, hang_seconds: float = 0.0) -> None:
        self.response_bytes = response_bytes
        self.hang_seconds = hang_seconds
        self.received: List[bytes] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = int(self._sock.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> "_MockConnectServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(1.0)
                if self.hang_seconds > 0:
                    try:
                        data = conn.recv(1024)
                        if data:
                            self.received.append(data)
                    except OSError:
                        pass
                    self._stop.wait(self.hang_seconds)
                else:
                    try:
                        data = conn.recv(2048)
                        if data:
                            self.received.append(data)
                    except OSError:
                        pass
                    if self.response_bytes is not None:
                        conn.sendall(self.response_bytes)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass


def test_w98_exponential_backoff_progression_reset_and_concurrent_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot, _ = _isolated_env(tmp_path, monkeypatch)
    assert web_relay.DEFAULT_CHROME_NETWORK_BACKOFF_S == (150.0, 300.0, 600.0, 900.0)
    assert web_relay.CHROME_NETWORK_BACKOFF_RESET_WINDOW_S == 600.0

    # 1) Progression: 150 -> 300 -> 600 -> 900 -> 900 (capped)
    t = 1000.0
    expected_ttls = (150.0, 300.0, 600.0, 900.0, 900.0)
    expected_trips = (1, 2, 3, 4, 4)
    for idx, (exp_ttl, exp_trip) in enumerate(zip(expected_ttls, expected_trips), 1):
        res = web_relay.trip_web_circuit_breaker(
            broot,
            reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED",
            ttl_s=web_relay.DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
            detail=f"outage_{idx}",
            now=t,
        )
        assert res["open"] is True
        assert res["ttl_s"] == exp_ttl
        assert res["consecutive_network_trips"] == exp_trip
        assert res["expires_at_ts"] == pytest.approx(t + exp_ttl, abs=0.01)
        state = web_relay.read_web_circuit_breaker(broot, now=t + 1.0)
        assert state["open"] is True
        assert state["consecutive_network_trips"] == exp_trip
        t = res["expires_at_ts"] + 5.0

    # 2) reset_web_circuit_breaker resets consecutive_network_trips back to 0 -> next trip is 150s
    web_relay.reset_web_circuit_breaker(broot)
    after_reset = web_relay.read_web_circuit_breaker(broot, now=t)
    assert after_reset["open"] is False
    assert after_reset["consecutive_network_trips"] == 0

    re_tripped = web_relay.trip_web_circuit_breaker(
        broot,
        reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED",
        ttl_s=web_relay.DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
        now=t + 1.0,
    )
    assert re_tripped["ttl_s"] == 150.0
    assert re_tripped["consecutive_network_trips"] == 1

    # 3) Expiry past CHROME_NETWORK_BACKOFF_RESET_WINDOW_S (>600s) resets backoff back to 150s
    far_future = re_tripped["expires_at_ts"] + web_relay.CHROME_NETWORK_BACKOFF_RESET_WINDOW_S + 10.0
    after_window = web_relay.trip_web_circuit_breaker(
        broot,
        reason="chrome_network_error:ERR_PROXY_CONNECTION_FAILED",
        ttl_s=web_relay.DEFAULT_CHROME_NETWORK_BREAKER_TTL_S,
        now=far_future,
    )
    assert after_window["ttl_s"] == 150.0
    assert after_window["consecutive_network_trips"] == 1

    # 4) Custom ttl_s is respected without backoff override
    web_relay.clear_web_circuit_breaker(broot)
    custom = web_relay.trip_web_circuit_breaker(
        broot,
        reason="chrome_network_error:ERR_TIMED_OUT",
        ttl_s=45.0,
        now=5000.0,
    )
    assert custom["ttl_s"] == 45.0

    # 5) Concurrent workers under file lock preserve longer CAPTCHA TTL (300s) and tripped_at
    web_relay.clear_web_circuit_breaker(broot)
    t_conc = 6000.0
    barrier = threading.Barrier(6)
    errors: List[BaseException] = []

    def _worker(is_captcha: bool, idx: int) -> None:
        try:
            barrier.wait(timeout=3.0)
            if is_captcha:
                web_relay.trip_web_circuit_breaker(
                    broot,
                    reason="google_sorry_captcha",
                    ttl_s=300.0,
                    detail="captcha_master",
                    now=t_conc,
                )
            else:
                web_relay.trip_web_circuit_breaker(
                    broot,
                    reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED",
                    ttl_s=150.0,
                    detail=f"net_{idx}",
                    now=t_conc + 1.0,
                )
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i == 0, i)) for i in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=5.0)
    assert not errors
    final_brk = web_relay.read_web_circuit_breaker(broot, now=t_conc + 2.0)
    assert final_brk["open"] is True
    assert final_brk["reason"] == "google_sorry_captcha"
    assert final_brk["tripped_at"] == pytest.approx(t_conc, abs=0.01)
    assert final_brk["expires_at_ts"] == pytest.approx(t_conc + 300.0, abs=0.01)


def test_w98_successful_web_relay_resets_breaker_only_when_file_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot, _ = _isolated_env(tmp_path, monkeypatch)
    brk_path = broot / "00_STATE" / "web_circuit_breaker.json"
    assert not brk_path.exists()

    fake_bin = tmp_path / "fake-harness"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_HARNESS", str(fake_bin))

    ok_cp = subprocess.CompletedProcess(
        [str(fake_bin)],
        0,
        stdout="AGY_RELAY_RESULT_JSON:" + json.dumps({"ok": True, "result_md": "Healthy response", "selected_model": "4 Neon"}) + "\n",
        stderr="",
    )
    # 1) No breaker file -> healthy relay does NOT create one
    with mock.patch.object(web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}), mock.patch.object(
        web_relay.subprocess, "run", return_value=ok_cp
    ):
        res1 = web_relay.relay_via_browser_harness("t_w98_nofile", "Hi", bridge_root=broot, pace_seconds=0.0)
    assert res1["result_md"] == "Healthy response"
    assert not brk_path.exists()

    # 2) Expired breaker with consecutive_network_trips=2 -> healthy relay resets back to 0
    t0 = time.time() - 500.0
    r1 = web_relay.trip_web_circuit_breaker(broot, reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED", ttl_s=150.0, now=t0)
    r2 = web_relay.trip_web_circuit_breaker(broot, reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED", ttl_s=150.0, now=r1["expires_at_ts"] + 2.0)
    assert r2["consecutive_network_trips"] == 2
    # Ensure it is expired right now
    assert web_relay.read_web_circuit_breaker(broot)["open"] is False

    with mock.patch.object(web_relay, "audit_chrome_proxy_split_brain", return_value={"split_brain": False}), mock.patch.object(
        web_relay.subprocess, "run", return_value=ok_cp
    ):
        web_relay.relay_via_browser_harness("t_w98_reset", "Hi", bridge_root=broot, pace_seconds=0.0)
    after = web_relay.read_web_circuit_breaker(broot)
    assert after["open"] is False
    assert after["consecutive_network_trips"] == 0


def test_w98_probe_gemini_proxy_reachability_http_connect_and_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolated_env(tmp_path, monkeypatch)

    # 1) 200 Connection established -> ok=True, verifies raw HTTP CONNECT (never GET/POST)
    with _MockConnectServer(b"HTTP/1.1 200 Connection established\r\n\r\n") as srv_ok:
        res_ok = web_relay.probe_gemini_proxy_reachability(
            timeout_s=2.0,
            proxy_url=f"http://user:secret@127.0.0.1:{srv_ok.port}",
        )
        assert res_ok["ok"] is True
        assert res_ok["reason"] == "ok"
        assert res_ok["elapsed_ms"] >= 0.0
        assert "secret" not in res_ok["proxy"]
        assert f"127.0.0.1:{srv_ok.port}" in res_ok["proxy"]
        assert len(srv_ok.received) == 1
        req_txt = srv_ok.received[0].decode("ascii", errors="replace")
        assert req_txt.startswith("CONNECT gemini.google.com:443 HTTP/1.1\r\n")
        assert "Host: gemini.google.com:443\r\n" in req_txt
        assert "GET " not in req_txt and "POST " not in req_txt

    # 2) 502 Bad Gateway -> ok=False, reason=tunnel_connect_failed:...
    with _MockConnectServer(b"HTTP/1.1 502 Bad Gateway\r\n\r\n") as srv_502:
        monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{srv_502.port}")
        res_502 = web_relay.probe_gemini_proxy_reachability(timeout_s=2.0)
        assert res_502["ok"] is False
        assert res_502["reason"] == "tunnel_connect_failed:HTTP/1.1 502 Bad Gateway"

    # 3) Closed port -> ok=False, reason=proxy_connect_refused
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    closed_p = _closed_loopback_port()
    res_refused = web_relay.probe_gemini_proxy_reachability(
        timeout_s=1.0,
        proxy_url=f"http://127.0.0.1:{closed_p}",
    )
    assert res_refused["ok"] is False
    assert res_refused["reason"] == "proxy_connect_refused"

    # 4) Hung proxy -> ok=False, reason=tunnel_timeout
    with _MockConnectServer(response_bytes=None, hang_seconds=2.0) as srv_hang:
        res_to = web_relay.probe_gemini_proxy_reachability(
            timeout_s=0.2,
            proxy_url=f"http://127.0.0.1:{srv_hang.port}",
        )
        assert res_to["ok"] is False
        assert res_to["reason"] == "tunnel_timeout"

    # 5) SOCKS5 proxy checks TCP connect cleanly
    with _MockConnectServer(None) as srv_socks:
        res_socks = web_relay.probe_gemini_proxy_reachability(
            timeout_s=1.0,
            proxy_url=f"socks5h://127.0.0.1:{srv_socks.port}",
        )
        assert res_socks["ok"] is True
        assert res_socks["reason"] == "ok"


def test_w98_spawn_background_job_pre_spawn_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot, jdir = _isolated_env(tmp_path, monkeypatch)

    # 1) Open breaker + speculative sources -> skipped with ZERO job.json created & ZERO Popen
    web_relay.trip_web_circuit_breaker(
        broot,
        reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED",
        ttl_s=150.0,
    )
    for spec_src in (
        "m2_hook",
        "swarm_sidecar_digest",
        "swarm_sidecar_audit",
        "hot_file_predigest",
        "pre_read_cold_web",
    ):
        with mock.patch("subprocess.Popen") as spy_popen, mock.patch.object(
            autopilot, "read_local_llm_health_cached", return_value=(False, {"healthy": False})
        ):
            res = autopilot.spawn_background_job(
                prompt="Speculative prompt",
                source=spec_src,
                bridge_root=str(broot),
                dedup_window_s=0,
            )
            assert spy_popen.call_count == 0
        assert res["dispatched"] is False
        assert res["skipped"] is True
        assert res["skip_reason"] == "web_circuit_open"
        assert "ERR_TUNNEL_CONNECTION_FAILED" in res["reason"]
        assert res["remaining_s"] > 0.0
        assert list(jdir.glob("*.json")) == []

    # 2) Expired chrome_network_error + failed probe -> re-trips backoff (300s!) and skips with ZERO job.json
    web_relay.clear_web_circuit_breaker(broot)
    expired_at = time.time() - 10.0
    web_relay.trip_web_circuit_breaker(
        broot,
        reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED",
        ttl_s=150.0,
        now=expired_at - 150.0,
    )
    assert web_relay.read_web_circuit_breaker(broot)["expired"] is True

    with mock.patch.object(
        web_relay,
        "probe_gemini_proxy_reachability",
        return_value={"ok": False, "reason": "tunnel_connect_failed:HTTP/1.1 502 Bad Gateway", "elapsed_ms": 5.0, "proxy": "http://127.0.0.1:7897"},
    ) as spy_probe, mock.patch("subprocess.Popen") as spy_popen:
        res_probe_fail = autopilot.spawn_background_job(
            prompt="Speculative pre-digest",
            source="m2_hook",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
        assert spy_probe.call_count == 1
        assert spy_popen.call_count == 0
    assert res_probe_fail["dispatched"] is False
    assert res_probe_fail["skipped"] is True
    assert res_probe_fail["skip_reason"] == "web_tunnel_probe_failed"
    assert list(jdir.glob("*.json")) == []
    re_brk = web_relay.read_web_circuit_breaker(broot)
    assert re_brk["open"] is True
    assert re_brk["consecutive_network_trips"] == 2
    assert re_brk["ttl_s"] == 300.0

    # 3) Eligible <=6K prompt when breaker is open and local LLM healthy routes directly to local-llm
    fake_proc = mock.MagicMock(pid=998001)
    fake_proc.poll.return_value = 0
    with mock.patch("subprocess.Popen", return_value=fake_proc), mock.patch.object(
        autopilot, "read_local_llm_health_cached", return_value=(True, {"healthy": True})
    ):
        res_loc = autopilot.spawn_background_job(
            prompt="Short <=6K question",
            source="m2_hook",
            model="4 Neon",
            thinking="XHigh",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    assert res_loc["dispatched"] is True
    assert res_loc["mode"] == "local-llm"
    assert res_loc["pool"] == "local-llm"
    assert res_loc["thinking"] == "Low"
    assert res_loc["failover_reason"] == "web_circuit_breaker"
    job_rec = autopilot.get_job(res_loc["job_id"])
    assert job_rec is not None
    assert job_rec["mode"] == "local-llm"
    assert job_rec["failover_reason"] == "web_circuit_breaker"

    # 4) Expired chrome_network_error + healthy probe resets breaker and dispatches normally
    web_relay.clear_web_circuit_breaker(broot)
    expired_at2 = time.time() - 5.0
    web_relay.trip_web_circuit_breaker(
        broot,
        reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED",
        ttl_s=150.0,
        now=expired_at2 - 150.0,
    )
    with mock.patch.object(
        web_relay,
        "probe_gemini_proxy_reachability",
        return_value={"ok": True, "reason": "ok", "elapsed_ms": 2.0, "proxy": "http://127.0.0.1:7897"},
    ), mock.patch("subprocess.Popen", return_value=fake_proc):
        res_recovered = autopilot.spawn_background_job(
            prompt="Speculative after recovery",
            source="swarm_sidecar_digest",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    assert res_recovered["dispatched"] is True
    assert web_relay.read_web_circuit_breaker(broot)["consecutive_network_trips"] == 0

    # 5) local_llm_auto=False disables local failover eligibility even for <=6K prompts
    assert autopilot._is_local_failover_eligible({"prompt": "Short", "files": [], "diff": False}, {"local_llm_auto": False, "local_llm_max_chars": 6000}) is False

    # 6) Slow half-open probe returning ok=True does NOT reset a breaker freshly tripped while probe was in-flight
    web_relay.clear_web_circuit_breaker(broot)
    exp_t = time.time() - 5.0
    web_relay.trip_web_circuit_breaker(broot, reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED", ttl_s=150.0, now=exp_t - 150.0)

    def _slow_probe_with_concurrent_trip(*_args: Any, **_kwargs: Any) -> Dict[str, Any]:
        web_relay.trip_web_circuit_breaker(broot, reason="google_sorry_captcha", ttl_s=300.0)
        return {"ok": True, "reason": "ok", "elapsed_ms": 5.0, "proxy": "http://127.0.0.1:7897"}

    with mock.patch.object(web_relay, "probe_gemini_proxy_reachability", side_effect=_slow_probe_with_concurrent_trip), mock.patch(
        "subprocess.Popen", return_value=fake_proc
    ):
        autopilot.spawn_background_job(
            prompt="Speculative during concurrent trip",
            source="m2_hook",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    conc_brk = web_relay.read_web_circuit_breaker(broot)
    assert conc_brk["open"] is True
    assert conc_brk["reason"] == "google_sorry_captcha"


def test_w98_blind_audit_fixes_wrapped_exc_expired_mock_and_non_web_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot, _ = _isolated_env(tmp_path, monkeypatch)

    # 1) _is_circuit_open_error walks __cause__ / __context__ checking _CHROME_NETWORK_ERR_TOKENS
    class _BridgeError(RuntimeError):
        pass

    try:
        try:
            raise RuntimeError("navigation failed at chrome-error://chromewebdata/")
        except RuntimeError as inner:
            raise _BridgeError("outer wrapper without token") from inner
    except _BridgeError as wrapped:
        assert autopilot._is_circuit_open_error(wrapped) is True

    try:
        try:
            raise RuntimeError("totally unrelated error")
        except RuntimeError as inner_ok:
            raise _BridgeError("outer unrelated") from inner_ok
    except _BridgeError as wrapped_ok:
        assert autopilot._is_circuit_open_error(wrapped_ok) is False

    # 2) check_web_circuit_breaker defensively invalidates expired mocked dict
    stale_mock = {
        "open": True,
        "reason": "chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED",
        "expires_at_ts": time.time() - 30.0,
        "remaining_s": 25.0,
    }
    with mock.patch.object(web_relay, "check_web_circuit_breaker", return_value=stale_mock):
        checked = autopilot.check_web_circuit_breaker(broot)
    assert checked["open"] is False
    assert checked["remaining_s"] == 0.0
    assert checked["expired"] is True

    # 3) _execute_worker_job excludes http-api and bundle from Web circuit failover
    fake_proc = mock.MagicMock(pid=998002)
    fake_proc.poll.return_value = 0
    for non_web_mode in ("http-api", "bundle"):
        with mock.patch("subprocess.Popen", return_value=fake_proc):
            disp = autopilot.spawn_background_job(
                prompt="Short prompt",
                mode=non_web_mode,
                bridge_root=str(broot),
                dedup_window_s=0,
            )
        assert disp["dispatched"] is True
        seen_modes: List[str] = []

        def _cmd_fail(ns: argparse.Namespace) -> Dict[str, Any]:
            seen_modes.append(str(ns.mode))
            raise RuntimeError("upstream returned chrome-error://chromewebdata/ text")

        with mock.patch.object(autopilot, "read_local_llm_health_cached", return_value=(True, {"healthy": True})), mock.patch.object(
            bridge, "cmd_run", side_effect=_cmd_fail
        ):
            rc = autopilot._run_background_worker(disp["job_id"])
        assert rc != 0
        assert seen_modes == [non_web_mode]
        jrec = autopilot.get_job(disp["job_id"])
        assert jrec is not None
        assert jrec["status"] == "error"
        assert "failover_reason" not in jrec

    # 4) Web job failing with WebRelayCircuitOpenError without failover has NO failover_reason set
    web_relay.trip_web_circuit_breaker(
        broot,
        reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED",
        ttl_s=150.0,
    )
    with mock.patch("subprocess.Popen", return_value=fake_proc):
        disp_nofo = autopilot.spawn_background_job(
            prompt="Z" * 6500,
            source="mcp_background",
            bridge_root=str(broot),
            dedup_window_s=0,
        )
    with mock.patch.object(autopilot, "read_local_llm_health_cached", return_value=(False, {"healthy": False})):
        rc_nofo = autopilot._run_background_worker(disp_nofo["job_id"])
    assert rc_nofo != 0
    jrec_nofo = autopilot.get_job(disp_nofo["job_id"])
    assert jrec_nofo is not None
    assert jrec_nofo["status"] == "error"
    assert "failover_reason" not in jrec_nofo
