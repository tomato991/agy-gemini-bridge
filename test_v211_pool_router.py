#!/usr/bin/env python3
"""Isolated unit tests for pool_router.py (agy-gemini-bridge v2.11.0)."""

from __future__ import annotations

import io
import json
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict

import pytest

import pool_router


def test_import_speed_and_no_eager_heavy_imports() -> None:
    cold_code = (
        "import sys, time; "
        "t0 = time.perf_counter(); "
        "import pool_router; "
        "dt_ms = (time.perf_counter() - t0) * 1000.0; "
        "assert 'web_relay' not in sys.modules, 'web_relay eagerly imported'; "
        "assert 'playwright' not in sys.modules, 'playwright eagerly imported'; "
        "assert 'urllib.request' not in sys.modules, 'urllib.request eagerly imported'; "
        "print(f'{dt_ms:.3f}')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", cold_code],
        cwd=str(Path(__file__).resolve().parent),
        capture_output=True,
        text=True,
        check=True,
    )
    assert float(proc.stdout.strip()) < 100.0

    warm_code = (
        "import json, os, re, sys, time; "
        "from dataclasses import dataclass; from pathlib import Path; from typing import Any; "
        "t0 = time.perf_counter(); "
        "import pool_router; "
        "dt_ms = (time.perf_counter() - t0) * 1000.0; "
        "assert 'web_relay' not in sys.modules; "
        "assert 'playwright' not in sys.modules; "
        "assert 'urllib.request' not in sys.modules; "
        "print(f'{dt_ms:.3f}')"
    )
    samples = []
    for _ in range(5):
        proc2 = subprocess.run(
            [sys.executable, "-c", warm_code],
            cwd=str(Path(__file__).resolve().parent),
            capture_output=True,
            text=True,
            check=True,
        )
        samples.append(float(proc2.stdout.strip()))
    assert min(samples) < 5.0
    assert statistics.median(samples) < 5.0


def test_constants_and_dataclasses() -> None:
    assert pool_router.DEFAULT_LOCAL_LLM_URL == "http://127.0.0.1:11435/v1/chat/completions"
    assert pool_router.DEFAULT_LOCAL_LLM_MODEL == "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M"
    assert pool_router.DEFAULT_LOCAL_LLM_MAX_CHARS == 6000
    assert pool_router.DEFAULT_LOCAL_SHORT_QA_MAX_CHARS == 3500
    assert pool_router.DEFAULT_LOCAL_HEALTH_TTL_S == 180.0
    assert pool_router.DEFAULT_GEMINI_URL == "https://gemini.google.com/app"
    assert pool_router.DEFAULT_INLINE_PAYLOAD_MAX_BYTES == 49152
    assert pool_router.DEFAULT_REINGEST_MAX_CHARS == 6000
    assert pool_router.DEFAULT_ACCOUNT_COOLDOWN_S == 900
    assert pool_router.DEFAULT_AUTH_QUARANTINE_S == 3600
    assert pool_router.DEFAULT_UPLOAD_DEGRADED_S == 300
    assert set(pool_router.LOCAL_FAST_TASK_TYPES) == {
        "everyday",
        "summarize",
        "translate",
        "commit-msg",
        "boilerplate",
        "read-digest",
        "wish-compress",
    }

    target = pool_router.RouteTarget(
        pool="web-gemini",
        channel="auto",
        model="4 Hydrogen",
        thinking="High",
        account_url="https://gemini.google.com/u/0/app",
        account_index=0,
        timeout_s=180,
        inline_max_bytes=49152,
    )
    plan = pool_router.ExecutionPlan(
        primary=target,
        fallbacks=(),
        attachment_mode="none",
        reingest_max_chars=6000,
        reason="test",
    )
    assert plan.primary.pool == "web-gemini"
    assert plan.attachment_mode == "none"


def test_probe_local_llm_cached_warm_zero_sockets_and_stale_live_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_file = tmp_path / "local_llm_health.json"
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache_file))

    calls = []

    class _FakeResp:
        status = 200

        def __init__(self, body: str) -> None:
            self._body = body.encode("utf-8")

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    class _FakeOpener:
        def open(self, req: urllib.request.Request, timeout: float = 0.15) -> _FakeResp:
            calls.append((req.full_url, timeout))
            return _FakeResp(json.dumps({"data": [{"id": pool_router.DEFAULT_LOCAL_LLM_MODEL}]}))

    monkeypatch.setattr(pool_router, "_loopback_opener", lambda: _FakeOpener())

    # Stale with allow_live_probe=False -> zero sockets
    healthy, info = pool_router.probe_local_llm_cached(allow_live_probe=False)
    assert healthy is False
    assert info["cached"] is False
    assert calls == []

    # Stale with allow_live_probe=True -> probes /v1/models and writes cache
    healthy, info = pool_router.probe_local_llm_cached(ttl_s=30.0, allow_live_probe=True, probe_timeout_s=0.12)
    assert healthy is True
    assert info["cached"] is False
    assert calls == [("http://127.0.0.1:11435/v1/models", 0.12)]
    assert pool_router.DEFAULT_LOCAL_LLM_MODEL in info["models"]
    assert cache_file.is_file()

    # Warm hit -> zero sockets even when opener would explode
    def _explode() -> Any:
        raise AssertionError("Should not open socket on warm cache")

    monkeypatch.setattr(pool_router, "_loopback_opener", _explode)
    healthy2, info2 = pool_router.probe_local_llm_cached(ttl_s=30.0, allow_live_probe=True)
    assert healthy2 is True
    assert info2["cached"] is True

    # mark_local_llm_unhealthy overrides cache immediately
    pool_router.mark_local_llm_unhealthy(reason="connection_refused", ttl_s=30.0)
    healthy3, info3 = pool_router.probe_local_llm_cached(ttl_s=30.0, allow_live_probe=True)
    assert healthy3 is False
    assert info3["cached"] is True
    assert info3["reason"] == "connection_refused"


def test_probe_local_llm_cached_uses_cache_dir_when_env_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", raising=False)
    cache_dir = tmp_path / "custom_cache"
    pool_router.mark_local_llm_unhealthy(reason="manual", ttl_s=30.0, cache_dir=cache_dir)
    assert (cache_dir / "local_llm_health.json").is_file()
    healthy, info = pool_router.probe_local_llm_cached(allow_live_probe=False, cache_dir=cache_dir)
    assert healthy is False
    assert info["cached"] is True


def test_is_local_llm_eligible() -> None:
    ok, _ = pool_router.is_local_llm_eligible("Summarize this note", task_type="summarize")
    assert ok is True

    ok_short, _ = pool_router.is_local_llm_eligible("What is HTTP 429?", task_type="research")
    assert ok_short is True

    ok_long_res, reason = pool_router.is_local_llm_eligible("x" * 3600, task_type="research")
    assert ok_long_res is False
    assert "short_qa" in reason

    ok_max, _ = pool_router.is_local_llm_eligible("x" * 6001, task_type="summarize")
    assert ok_max is False

    ok_files, _ = pool_router.is_local_llm_eligible("hello", task_type="summarize", files=["a.py"])
    assert ok_files is False

    ok_diff, _ = pool_router.is_local_llm_eligible("hello", task_type="summarize", diff=True)
    assert ok_diff is False

    ok_disabled, _ = pool_router.is_local_llm_eligible(
        "hello", task_type="summarize", cfg={"local_llm_auto": False}
    )
    assert ok_disabled is False

    for web_model in ("4 Neon", "4 Hydrogen", "4 Carbon", "Pro", "Thinking", "Fast"):
        ok_web, _ = pool_router.is_local_llm_eligible(
            "hello", task_type="summarize", explicit_model=web_model
        )
        assert ok_web is False

    ok_arch, _ = pool_router.is_local_llm_eligible("Design system", task_type="architecture")
    assert ok_arch is False

    ok_arch_explicit, _ = pool_router.is_local_llm_eligible(
        "Design system", task_type="architecture", explicit_model="local-llm"
    )
    assert ok_arch_explicit is True

    ok_arch_cfg, reason_arch_cfg = pool_router.is_local_llm_eligible(
        "Design system", task_type="blind-audit", cfg={"allow_local_heavy_fallback": True}
    )
    assert ok_arch_cfg is False
    assert "heavy_task_rejected" in reason_arch_cfg

    for non_local in ("gpt-4o", "claude-3-7-sonnet", "o3", "gemini-2.5-pro"):
        ok_nl, reason_nl = pool_router.is_local_llm_eligible(
            "hello", task_type="summarize", explicit_model=non_local
        )
        assert ok_nl is False
        assert reason_nl == f"explicit_non_local_model:{non_local}"

    ok_att, reason_att = pool_router.is_local_llm_eligible(
        "hello", task_type="summarize", total_attachment_bytes=64
    )
    assert ok_att is False
    assert reason_att == "has_attachments"


def test_resolve_account_urls() -> None:
    assert pool_router.resolve_account_urls(None) == [(None, pool_router.DEFAULT_GEMINI_URL)]

    resolved = pool_router.resolve_account_urls(
        {
            "gemini_account_urls": [
                "https://gemini.google.com/u/2/app/",
                "https://gemini.google.com/u/0/app",
                "https://gemini.google.com/u/2/app",
            ],
            "gemini_account_indices": [0, 1, 2],
        }
    )
    assert resolved == [
        (2, "https://gemini.google.com/u/2/app"),
        (0, "https://gemini.google.com/u/0/app"),
        (1, "https://gemini.google.com/u/1/app"),
    ]


def test_account_lease_lifecycle_and_outcomes(tmp_path: Path) -> None:
    bus = tmp_path / "bus"
    cfg = {"gemini_account_indices": [0, 1, 2], "account_rate_limit_cooldown_s": 900}

    l0 = pool_router.acquire_web_account_lease(bus, is_heavy=True, cfg=cfg)
    assert l0 is not None and l0["account_index"] == 0
    l1 = pool_router.acquire_web_account_lease(bus, is_heavy=False, cfg=cfg)
    assert l1 is not None and l1["account_index"] == 1
    l2 = pool_router.acquire_web_account_lease(
        bus, exclude_urls=[l0["account_url"], l1["account_url"]], cfg=cfg
    )
    assert l2 is not None and l2["account_index"] == 2

    pool_router.release_web_account_lease(bus, l0["account_url"], is_heavy=True)
    pool_router.release_web_account_lease(bus, l1["account_url"], is_heavy=False)
    pool_router.release_web_account_lease(bus, l2["account_url"], is_heavy=False)

    # Rate limit acct 0, auth quarantine acct 1 -> only acct 2 healthy
    pool_router.record_account_outcome(bus, l0["account_url"], outcome="rate_limit", cfg=cfg)
    pool_router.record_account_outcome(bus, l1["account_url"], outcome="auth_missing", cfg=cfg)

    status = pool_router.get_account_pool_status(bus, cfg=cfg)
    assert status["total_accounts"] == 3
    assert status["healthy_accounts"] == 1
    assert status["active_leases"] == 0

    l_next = pool_router.acquire_web_account_lease(bus, cfg=cfg)
    assert l_next is not None and l_next["account_index"] == 2
    pool_router.release_web_account_lease(bus, l_next["account_url"])

    # Timeout cooldown requires >= 2 consecutive timeouts
    t1 = pool_router.record_account_outcome(bus, l2["account_url"], outcome="timeout", cfg=cfg)
    assert t1["consecutive_errors"] == 1
    assert t1["cooldown_until_ts"] == 0.0
    t2 = pool_router.record_account_outcome(bus, l2["account_url"], outcome="timeout", cfg=cfg)
    assert t2["consecutive_errors"] == 2
    assert t2["cooldown_until_ts"] > time.time()

    # "ok" recovers account
    rec = pool_router.record_account_outcome(bus, l0["account_url"], outcome="ok", cfg=cfg)
    assert rec["consecutive_errors"] == 0
    assert rec["cooldown_until_ts"] == 0.0


def test_upload_degraded_fallback_behavior(tmp_path: Path) -> None:
    bus = tmp_path / "bus_upload"
    cfg = {"gemini_account_indices": [0, 1]}
    u0 = "https://gemini.google.com/u/0/app"
    u1 = "https://gemini.google.com/u/1/app"

    pool_router.record_account_outcome(bus, u0, outcome="upload_stall", cfg=cfg)
    # With attachments, prefers non-degraded acct 1
    lease = pool_router.acquire_web_account_lease(bus, has_attachments=True, cfg=cfg)
    assert lease is not None and lease["account_url"] == u1
    pool_router.release_web_account_lease(bus, u1)

    # Mark acct 1 degraded too -> still falls back to lowest-load non-quarantined acct
    pool_router.record_account_outcome(bus, u1, outcome="upload_stall", cfg=cfg)
    lease_fb = pool_router.acquire_web_account_lease(bus, has_attachments=True, cfg=cfg)
    assert lease_fb is not None and lease_fb["account_url"] in (u0, u1)


def test_check_http_api_and_relay_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGY_GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    avail, info = pool_router.check_http_api_available({"api_pool_enabled": True})
    assert avail is False
    assert info["key_present"] is False
    assert info["base_url"] == "https://generativelanguage.googleapis.com/v1beta"

    secret_val = "sk-test-super-secret-value-98765"
    monkeypatch.setenv("AGY_GEMINI_API_KEY", secret_val)
    avail_off, _ = pool_router.check_http_api_available({"api_pool_enabled": False})
    assert avail_off is False

    avail_on, info_on = pool_router.check_http_api_available({"api_pool_enabled": True})
    assert avail_on is True
    assert secret_val not in json.dumps(info_on)

    captured: Dict[str, Any] = {}

    class _FakeHttpResp:
        def __init__(self, payload: Dict[str, Any]) -> None:
            self._raw = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def __enter__(self) -> "_FakeHttpResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 120.0) -> _FakeHttpResp:
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        captured["body"] = json.loads(req.data.decode("utf-8"))
        if "generativelanguage.googleapis.com" in req.full_url:
            return _FakeHttpResp({"candidates": [{"content": {"parts": [{"text": "gemini-ok"}]}}]})
        return _FakeHttpResp({"choices": [{"message": {"content": "openai-ok"}}]})

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    out_gem = pool_router.relay_via_http_api(
        "ping",
        base_url="https://generativelanguage.googleapis.com",
        api_key=secret_val,
        model="gemini-2.5-pro",
    )
    assert out_gem == "gemini-ok"
    assert "contents" in captured["body"]
    assert captured["url"].endswith("/v1beta/models/gemini-2.5-pro:generateContent")

    out_oai = pool_router.relay_via_http_api(
        "ping",
        base_url="https://api.example.invalid/v1",
        api_key=secret_val,
        model="gpt-4o-mini",
    )
    assert out_oai == "openai-ok"
    assert captured["url"] == "https://api.example.invalid/v1/chat/completions"

    def _failing_urlopen(req: urllib.request.Request, timeout: float = 120.0) -> Any:
        raise urllib.error.HTTPError(
            req.full_url,
            401,
            f"bad key {secret_val}",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(f"invalid api_key={secret_val}".encode("utf-8")),
        )

    monkeypatch.setattr(urllib.request, "urlopen", _failing_urlopen)
    with pytest.raises(RuntimeError) as exc_info:
        pool_router.relay_via_http_api(
            "ping",
            base_url="https://api.example.invalid",
            api_key=secret_val,
            model="test-model",
        )
    assert secret_val not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)


def test_build_model_cascade_and_select_execution_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_file = tmp_path / "health.json"
    cache_file.write_text(
        json.dumps(
            {
                "healthy": True,
                "llm_url": pool_router.DEFAULT_LOCAL_LLM_URL,
                "checked_at": time.time(),
                "expires_at": time.time() + 60.0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache_file))

    # Everyday short prompt routes to local-llm using warm cache (no live sockets)
    plan_local = pool_router.select_execution_plan(
        prompt="Explain Python GIL in 3 bullets.",
        task_type="research",
        allow_live_probe=False,
    )
    assert plan_local.primary.pool == "local-llm"
    assert plan_local.attachment_mode == "none"
    assert any(fb.pool == "web-gemini" for fb in plan_local.fallbacks)

    # Heavy architecture task skips local-llm by default and uses multi-account web-gemini
    bus = tmp_path / "bus_plan"
    cfg = {"gemini_account_indices": [0, 1], "inline_payload_max_bytes": 49152}
    plan_heavy = pool_router.select_execution_plan(
        prompt="Audit module boundaries",
        task_type="architecture",
        files=["a.py", "b.py"],
        total_attachment_bytes=20000,
        bridge_root=bus,
        cfg=cfg,
        allow_live_probe=False,
    )
    assert plan_heavy.primary.pool == "web-gemini"
    assert plan_heavy.primary.model == "4 Neon"
    assert plan_heavy.primary.thinking == "XHigh"
    assert plan_heavy.primary.account_index == 0
    assert plan_heavy.attachment_mode == "all-inline"
    assert all(fb.pool != "local-llm" for fb in plan_heavy.fallbacks)
    assert any(fb.account_index == 1 for fb in plan_heavy.fallbacks)

    # >48 KiB attachments switch to hybrid-single-bundle
    plan_big = pool_router.select_execution_plan(
        prompt="Review bundle",
        task_type="blind-audit",
        files=["big.py"],
        total_attachment_bytes=60000,
        cfg=cfg,
        allow_live_probe=False,
    )
    assert plan_big.attachment_mode == "hybrid-single-bundle"

    # Cascade disabled returns single item
    single = pool_router.build_model_cascade(
        "4 Hydrogen", "High", cfg={"model_cascade_enabled": False}
    )
    assert single == [("web-gemini", "4 Hydrogen", "High")]


def test_blind_audit_p0_p1_routing_and_cascade_fixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_file = tmp_path / "health.json"
    cache_file.write_text(
        json.dumps(
            {
                "healthy": True,
                "llm_url": pool_router.DEFAULT_LOCAL_LLM_URL,
                "checked_at": time.time(),
                "expires_at": time.time() + 60.0,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache_file))
    monkeypatch.setenv("AGY_GEMINI_API_KEY", "sk-test-api-key-12345")

    # P0-1: web-gemini fallback targets never inherit channel="local-llm" or "http-api"
    # Pin the generic channel; Darwin's ego-browser preference has separate profile tests.
    plan_mode_local = pool_router.select_execution_plan(
        prompt="Summarize",
        task_type="summarize",
        mode="local-llm",
        platform_name="linux",
        allow_live_probe=False,
    )
    assert plan_mode_local.primary.channel == "local-llm"
    web_fbs_local = [fb for fb in plan_mode_local.fallbacks if fb.pool == "web-gemini"]
    assert web_fbs_local and all(fb.channel == "auto" for fb in web_fbs_local)

    plan_mode_api = pool_router.select_execution_plan(
        prompt="Summarize",
        task_type="summarize",
        mode="http-api",
        cfg={"api_pool_enabled": True, "api_pool_model": "gpt-4o"},
        platform_name="linux",
        allow_live_probe=False,
    )
    assert plan_mode_api.primary.channel == "http-api"
    web_fbs_api = [fb for fb in plan_mode_api.fallbacks if fb.pool == "web-gemini"]
    assert web_fbs_api and all(fb.channel == "auto" for fb in web_fbs_api)
    # P1-4: OpenAI-compatible primary_pool="http-api" never duplicates http-api in fallbacks
    assert all(fb.pool != "http-api" for fb in plan_mode_api.fallbacks)

    # P1-4: explicit gemini-* REST model routes to http-api in auto mode when api_available
    plan_gem_rest = pool_router.select_execution_plan(
        prompt="Explain Python GIL.",
        model="gemini-2.5-pro",
        mode="auto",
        cfg={"api_pool_enabled": True, "prefer_http_api": False},
        allow_live_probe=False,
    )
    assert plan_gem_rest.primary.pool == "http-api"
    assert plan_gem_rest.primary.channel == "http-api"
    assert plan_gem_rest.primary.model == "gemini-2.5-pro"

    # P1-1: allow_local_heavy_fallback never makes local-llm primary for heavy tasks, only fallback
    plan_heavy_fb = pool_router.select_execution_plan(
        prompt="Audit system architecture",
        task_type="blind-audit",
        cfg={"allow_local_heavy_fallback": True},
        allow_live_probe=False,
    )
    assert plan_heavy_fb.primary.pool == "web-gemini"
    assert any(fb.pool == "local-llm" for fb in plan_heavy_fb.fallbacks)

    # P1-2: total_attachment_bytes > 0 with files=[] and diff=False never routes to local-llm
    plan_bytes_only = pool_router.select_execution_plan(
        prompt="Summarize attached diff",
        task_type="summarize",
        files=None,
        diff=False,
        total_attachment_bytes=512,
        cfg={"allow_local_heavy_fallback": True},
        allow_live_probe=False,
    )
    assert plan_bytes_only.primary.pool != "local-llm"
    assert plan_bytes_only.attachment_mode == "all-inline"
    assert all(fb.pool != "local-llm" for fb in plan_bytes_only.fallbacks)


def test_lease_reaping_lease_id_release_and_per_model_cooldowns(tmp_path: Path) -> None:
    bus = tmp_path / "bus_reap"
    cfg = {"gemini_account_indices": [0, 1], "account_lease_ttl_s": 1800.0}
    u0 = "https://gemini.google.com/u/0/app"
    u1 = "https://gemini.google.com/u/1/app"

    # P1-5: dead PID and expired leases are reaped on acquire
    state_dir = bus / "00_STATE"
    state_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
    dead_proc.wait()
    dead_pid = dead_proc.pid
    (state_dir / "account_pool_state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "updated_at": now,
                "accounts": {
                    u0: {
                        "account_index": 0,
                        "account_url": u0,
                        "active_leases": 2,
                        "active_heavy_leases": 1,
                        "total_leases": 0,
                        "consecutive_errors": 0,
                        "cooldown_until_ts": 0.0,
                        "auth_quarantine_until_ts": 0.0,
                        "upload_degraded_until_ts": 0.0,
                        "leases": {
                            "dead_pid_lease": {"pid": dead_pid, "ts": now, "heavy": True},
                            "expired_lease": {"pid": 1, "ts": now - 4000.0, "heavy": False},
                        },
                        "model_cooldowns": {},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    l_a = pool_router.acquire_web_account_lease(bus, is_heavy=False, cfg=cfg)
    assert l_a is not None and l_a["account_url"] == u0
    state_after = json.loads((state_dir / "account_pool_state.json").read_text(encoding="utf-8"))
    assert set(state_after["accounts"][u0]["leases"].keys()) == {l_a["lease_id"]}
    assert state_after["accounts"][u0]["active_leases"] == 1
    assert state_after["accounts"][u0]["active_heavy_leases"] == 0

    # Release with fallback_* synthetic ID does not touch real active lease
    pool_router.release_web_account_lease(bus, u0, lease_id="fallback_deadbeef")
    st1 = pool_router.get_account_pool_status(bus, cfg=cfg)
    assert st1["active_leases"] == 1

    # Releasing exact lease_id twice only removes it once and leaves other worker leases intact
    l_b = pool_router.acquire_web_account_lease(bus, is_heavy=True, exclude_urls=[u1], cfg=cfg)
    assert l_b is not None and l_b["account_url"] == u0
    pool_router.release_web_account_lease(bus, u0, lease_id=l_a["lease_id"])
    pool_router.release_web_account_lease(bus, u0, lease_id=l_a["lease_id"])
    st2 = pool_router.get_account_pool_status(bus, cfg=cfg)
    assert st2["active_leases"] == 1
    assert st2["active_heavy_leases"] == 1
    pool_router.release_web_account_lease(bus, u0, lease_id=l_b["lease_id"])

    # Upgrade C: per-(account, model) cooldown keeps other models on u0 live
    pool_router.record_account_outcome(bus, u0, outcome="rate_limit", model="4 Neon", cooldown_s=600, cfg=cfg)
    l_neon = pool_router.acquire_web_account_lease(bus, model="4 Neon", cfg=cfg)
    assert l_neon is not None and l_neon["account_url"] == u1
    pool_router.release_web_account_lease(bus, u1, lease_id=l_neon["lease_id"])
    assert pool_router.acquire_web_account_lease(bus, model="4 Neon", exclude_urls=[u1], cfg=cfg) is None

    l_hydro = pool_router.acquire_web_account_lease(bus, model="4 Hydrogen", exclude_urls=[u1], cfg=cfg)
    assert l_hydro is not None and l_hydro["account_url"] == u0
    pool_router.release_web_account_lease(bus, u0, lease_id=l_hydro["lease_id"])


def test_health_probe_lock_prevents_stale_clobber_and_http_api_scrub_and_env_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # P1-6: fresher mark_local_llm_unhealthy is never clobbered by in-flight probe
    cache_file = tmp_path / "health_race.json"
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache_file))

    class _FakeResp:
        status = 200

        def read(self) -> bytes:
            return json.dumps({"data": [{"id": pool_router.DEFAULT_LOCAL_LLM_MODEL}]}).encode("utf-8")

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    class _RacingOpener:
        def open(self, req: urllib.request.Request, timeout: float = 0.5) -> _FakeResp:
            time.sleep(0.01)
            pool_router.mark_local_llm_unhealthy(reason="concurrent_failure", ttl_s=30.0)
            return _FakeResp()

    monkeypatch.setattr(pool_router, "_loopback_opener", lambda: _RacingOpener())
    healthy, info = pool_router.probe_local_llm_cached(allow_live_probe=True)
    assert healthy is False
    assert info["reason"] == "concurrent_failure"
    assert (tmp_path / ".local_llm_health.lock").exists()
    disk_data = json.loads(cache_file.read_text(encoding="utf-8"))
    assert disk_data["healthy"] is False
    assert disk_data["reason"] == "concurrent_failure"

    # P1-7 + Upgrade A: env fallback chain + URL credential scrubbing + full-body redaction before [:300]
    monkeypatch.delenv("AGY_GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    secret = "sk-fallback-gemini-key-xyz987654321"
    monkeypatch.setenv("GEMINI_API_KEY", secret)

    avail, api_info = pool_router.check_http_api_available(
        {
            "api_pool_enabled": True,
            "api_pool_base_url": "https://user:pass@proxy.example.invalid/v1?key=leak1&api_key=leak2&token=leak3",
        }
    )
    assert avail is True
    assert api_info["key_env"] == "GEMINI_API_KEY"
    assert api_info["base_url"] == "https://proxy.example.invalid/v1"
    assert secret not in json.dumps(api_info)

    # Error redaction runs BEFORE [:300] slice so secret spanning offset 290..325 is never partially leaked
    long_err_body = ("A" * 290) + secret + " trailing"
    prefix_fragment = secret[:10]

    def _long_fail(req: urllib.request.Request, timeout: float = 120.0) -> Any:
        raise urllib.error.HTTPError(
            req.full_url,
            500,
            "err",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(long_err_body.encode("utf-8")),
        )

    monkeypatch.setattr(urllib.request, "urlopen", _long_fail)
    with pytest.raises(RuntimeError) as exc_info:
        pool_router.relay_via_http_api(
            "ping",
            base_url="https://u:p@proxy.example.invalid/v1?token=secret_tok",
            api_key=secret,
            model="gpt-4o",
        )
    msg = str(exc_info.value)
    assert secret not in msg
    assert prefix_fragment not in msg
    assert "secret_tok" not in msg
    assert "u:p@" not in msg


def test_cross_session_response_ttl_cache(tmp_path: Path) -> None:
    bus = tmp_path / "bus_cache"
    k1 = pool_router.compute_response_cache_key(
        "Explain flock", files_digest="abc", task_type="research", model_tier="local", preset="wish-compress"
    )
    assert len(k1) == 64
    assert pool_router.lookup_response_cache(bus, k1) is None

    # Empty or error results are skipped
    assert pool_router.store_response_cache(bus, k1, result_md="   ") is None
    assert pool_router.store_response_cache(bus, k1, result_md="Error: bad", meta={"status": "ERROR"}) is None

    saved = pool_router.store_response_cache(
        bus, k1, result_md="# Answer\n\nflock is advisory.", meta={"status": "OK", "channel": "local-llm"}, ttl_s=60.0
    )
    assert saved is not None and saved.is_file()
    hit = pool_router.lookup_response_cache(bus, k1, ttl_s=60.0)
    assert hit is not None
    assert hit["cache_hit"] is True
    assert "flock is advisory" in hit["result_md"]

    # Expired TTL returns None and removes file
    expired = pool_router.lookup_response_cache(bus, k1, ttl_s=0.0)
    assert expired is None

    # max_entries pruning keeps newest entries
    keys = []
    for idx in range(5):
        ki = pool_router.compute_response_cache_key(f"prompt-{idx}")
        keys.append(ki)
        pool_router.store_response_cache(bus, ki, result_md=f"ok-{idx}", ttl_s=60.0, max_entries=3)
        time.sleep(0.005)
    cache_files = list((bus / "00_STATE" / "response_cache").glob("*.json"))
    assert len(cache_files) == 3
    assert pool_router.lookup_response_cache(bus, keys[0], ttl_s=60.0) is None
    assert pool_router.lookup_response_cache(bus, keys[-1], ttl_s=60.0) is not None


def test_single_account_timeout_cooldown_cleared_on_ok_with_model(tmp_path: Path) -> None:
    bus = tmp_path / "bus_single_reset"
    cfg: Dict[str, Any] = {}
    url = pool_router.DEFAULT_GEMINI_URL

    t1 = pool_router.record_account_outcome(bus, url, outcome="timeout", model="4 Carbon", cfg=cfg)
    assert t1["consecutive_errors"] == 1
    assert t1["cooldown_until_ts"] == 0.0
    assert t1["total_errors"] == 1
    assert t1["total_leases"] == 1

    t2 = pool_router.record_account_outcome(bus, url, outcome="timeout", model="4 Carbon", cfg=cfg)
    assert t2["consecutive_errors"] == 2
    assert t2["cooldown_until_ts"] > time.time()
    assert t2["total_errors"] == 2
    assert t2["total_leases"] == 2

    rec = pool_router.record_account_outcome(bus, url, outcome="ok", model="4 Carbon", cfg=cfg)
    assert rec["consecutive_errors"] == 0
    assert rec["cooldown_until_ts"] == 0.0
    assert rec["total_successes"] == 1
    assert rec["total_errors"] == 2
    assert rec["total_leases"] == 3

    status = pool_router.get_account_pool_status(bus, cfg=cfg)
    row = status["accounts"][0]
    assert row["status"] == "healthy"
    assert row["cooldown_remaining_s"] == 0.0
    assert row["consecutive_errors"] == 0
    assert row["total_successes"] == 1
    assert row["total_errors"] == 2
    assert row["total_leases"] == 3

    # Multi-account explicit leased=True must not double-count total_leases
    lease = pool_router.acquire_web_account_lease(bus, cfg=cfg)
    assert lease is not None
    rec2 = pool_router.record_account_outcome(
        bus, lease["account_url"], outcome="ok", model="4 Carbon", cfg=cfg, leased=True
    )
    pool_router.release_web_account_lease(bus, lease["account_url"], lease_id=lease["lease_id"])
    assert rec2["total_leases"] == 4
    assert rec2["total_successes"] == 2


def test_zero_byte_crash_tear_recovery_and_stat_cache_ino_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    bus = tmp_path / "bus_crash_tear"
    state_dir = bus / "00_STATE"
    state_dir.mkdir(parents=True, exist_ok=True)
    pool_file = state_dir / "account_pool_state.json"
    pool_file.write_bytes(b"")

    health_file = tmp_path / "local_llm_health.json"
    health_file.write_bytes(b"")
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(health_file))

    billing_file = tmp_path / "http_api_billing_state.json"
    billing_file.write_bytes(b"")
    monkeypatch.setenv("AGY_BRIDGE_HTTP_API_STATE", str(billing_file))

    cfg = {"gemini_account_indices": [0, 1]}
    status = pool_router.get_account_pool_status(bus, cfg=cfg)
    assert status["total_accounts"] == 2
    assert status["healthy_accounts"] == 2
    assert status["active_leases"] == 0

    lease = pool_router.acquire_web_account_lease(bus, cfg=cfg)
    assert lease is not None and lease["account_index"] == 0
    pool_router.release_web_account_lease(bus, lease["account_url"], lease_id=lease["lease_id"])

    healthy, _ = pool_router.probe_local_llm_cached(allow_live_probe=False)
    assert healthy is False
    assert pool_router.get_http_api_billing_cooldown(cfg) == (False, 0.0, 0.0)

    # Anti-ABA st_ino invalidation: identical st_mtime_ns and st_size, different st_ino
    now = time.time()
    p_true = json.dumps(
        {
            "healthy": True,
            "llm_url": pool_router.DEFAULT_LOCAL_LLM_URL,
            "checked_at": int(now),
            "expires_at": int(now) + 120,
        }
    )
    p_false = json.dumps(
        {
            "healthy": False,
            "llm_url": pool_router.DEFAULT_LOCAL_LLM_URL,
            "checked_at": int(now),
            "expires_at": int(now) + 120,
        }
    )
    if len(p_false) < len(p_true):
        p_false = p_false + (" " * (len(p_true) - len(p_false)))
    elif len(p_true) < len(p_false):
        p_true = p_true + (" " * (len(p_false) - len(p_true)))
    assert len(p_true.encode("utf-8")) == len(p_false.encode("utf-8"))

    health_file.write_text(p_true, encoding="utf-8")
    st0 = os.stat(health_file)
    plan1 = pool_router.select_execution_plan(
        prompt="Explain GIL briefly.", task_type="research", bridge_root=bus, cfg=cfg, allow_live_probe=False
    )
    assert plan1.primary.pool == "local-llm"

    tmp_health = tmp_path / "local_llm_health.json.aba_tmp"
    tmp_health.write_text(p_false, encoding="utf-8")
    os.utime(tmp_health, ns=(st0.st_atime_ns, st0.st_mtime_ns))
    os.replace(tmp_health, health_file)
    st1 = os.stat(health_file)
    assert st1.st_ino != st0.st_ino
    assert st1.st_mtime_ns == st0.st_mtime_ns
    assert st1.st_size == st0.st_size

    plan2 = pool_router.select_execution_plan(
        prompt="Explain GIL briefly.", task_type="research", bridge_root=bus, cfg=cfg, allow_live_probe=False
    )
    assert plan2.primary.pool == "web-gemini"

    # Anti-ABA st_ino invalidation for account_pool_state.json
    u0 = "https://gemini.google.com/u/0/app"
    base_state = json.dumps({"version": 1, "accounts": {u0: {"cooldown_until_ts": 0000000000.0}}})
    cool_state = json.dumps({"version": 1, "accounts": {u0: {"cooldown_until_ts": float(int(now) + 900)}}})
    if len(base_state) < len(cool_state):
        base_state = base_state + (" " * (len(cool_state) - len(base_state)))
    elif len(cool_state) < len(base_state):
        cool_state = cool_state + (" " * (len(base_state) - len(cool_state)))
    assert len(base_state) == len(cool_state)

    pool_file.write_text(base_state, encoding="utf-8")
    ps0 = os.stat(pool_file)
    plan_a0 = pool_router.select_execution_plan(
        prompt="Audit module boundaries", task_type="architecture", bridge_root=bus, cfg=cfg, allow_live_probe=False
    )
    assert plan_a0.primary.account_index == 0

    tmp_pool = state_dir / "account_pool_state.json.aba_tmp"
    tmp_pool.write_text(cool_state, encoding="utf-8")
    os.utime(tmp_pool, ns=(ps0.st_atime_ns, ps0.st_mtime_ns))
    os.replace(tmp_pool, pool_file)
    ps1 = os.stat(pool_file)
    assert ps1.st_ino != ps0.st_ino
    assert ps1.st_mtime_ns == ps0.st_mtime_ns
    assert ps1.st_size == ps0.st_size

    plan_a1 = pool_router.select_execution_plan(
        prompt="Audit module boundaries", task_type="architecture", bridge_root=bus, cfg=cfg, allow_live_probe=False
    )
    assert plan_a1.primary.account_index == 1


def test_default_neon_xhigh_and_no_carbon_in_cascades() -> None:
    assert "4 Carbon" not in [m for m, _ in pool_router._CASCADE_WEB]
    assert pool_router._CASCADE_WEB == (
        ("4 Neon", "XHigh"),
        ("4 Hydrogen", "High"),
        ("Pro", "High"),
        ("Thinking", "High"),
        ("Fast", "Low"),
    )
    for tk in ("heavy", "execution", "everyday"):
        assert pool_router._TIER_DEF[tk] == ("4 Neon", "XHigh")

    for task_type in ("research", "content-draft", "design-canvas", "data-analysis", "architecture", "blind-audit"):
        plan = pool_router.select_execution_plan(
            prompt="Analyze system boundaries and failure modes.",
            task_type=task_type,
            cfg={"local_llm_auto": False},
            allow_live_probe=False,
        )
        assert (plan.primary.model, plan.primary.thinking) == ("4 Neon", "XHigh")
        assert all(fb.model != "4 Carbon" for fb in plan.fallbacks)

    plan_hydro = pool_router.select_execution_plan(
        prompt="Explain TCP",
        task_type="research",
        model="4 Hydrogen",
        cfg={},
        allow_live_probe=False,
    )
    assert (plan_hydro.primary.model, plan_hydro.primary.thinking) == ("4 Hydrogen", "High")

    for primary_pool in ("web-gemini", "local-llm", "http-api"):
        for primary_model in ("4 Neon", "4 Hydrogen", "Pro", "local", "gemini-2.5-pro"):
            casc = pool_router.build_model_cascade(
                primary_model,
                None,
                primary_pool=primary_pool,
                local_healthy=True,
                api_available=True,
                cfg={},
            )
            assert all(m != "4 Carbon" for _, m, _ in casc), (primary_pool, primary_model, casc)


def test_neon_xhigh_blocks_local_4b_cascade_and_sets_420s_timeout() -> None:
    casc_neon_res = pool_router.build_model_cascade(
        "4 Neon",
        "XHigh",
        task_type="research",
        local_healthy=True,
        cfg={"allow_local_heavy_fallback": False},
    )
    assert all(p != "local-llm" for p, _, _ in casc_neon_res), casc_neon_res

    casc_xhigh_res = pool_router.build_model_cascade(
        "4 Hydrogen",
        "XHigh",
        task_type="research",
        local_healthy=True,
        cfg={"allow_local_heavy_fallback": False},
    )
    assert all(p != "local-llm" for p, _, _ in casc_xhigh_res), casc_xhigh_res

    casc_allowed = pool_router.build_model_cascade(
        "4 Neon",
        "XHigh",
        task_type="research",
        local_healthy=True,
        cfg={"allow_local_heavy_fallback": True},
    )
    assert any(p == "local-llm" for p, _, _ in casc_allowed), casc_allowed

    assert pool_router._tgt("web-gemini", "auto", "4 Neon", "XHigh", "research", 49152).timeout_s == 420
    assert pool_router._tgt("web-gemini", "auto", "4 Hydrogen", "XHigh", "research", 49152).timeout_s == 420
    assert pool_router._tgt("web-gemini", "auto", "4 Hydrogen", "High", "research", 49152).timeout_s == 240
    assert pool_router._tgt("web-gemini", "auto", "Pro", "High", "research", 49152).timeout_s == 180
    assert pool_router._tgt("web-gemini", "auto", "4 Hydrogen", "High", "blind-audit", 49152).timeout_s == 240
