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
    assert pool_router.DEFAULT_LOCAL_SHORT_QA_MAX_CHARS == 2500
    assert pool_router.DEFAULT_LOCAL_HEALTH_TTL_S == 30.0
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

    ok_long_res, reason = pool_router.is_local_llm_eligible("x" * 2600, task_type="research")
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

    ok_arch_cfg, _ = pool_router.is_local_llm_eligible(
        "Design system", task_type="blind-audit", cfg={"allow_local_heavy_fallback": True}
    )
    assert ok_arch_cfg is True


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
    avail, info = pool_router.check_http_api_available({"api_pool_enabled": True})
    assert avail is False
    assert info["key_present"] is False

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
