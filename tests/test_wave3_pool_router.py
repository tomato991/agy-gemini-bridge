#!/usr/bin/env python3
"""Behavior tests for Wave 3 pool_router fast-slot routing, context guards, and 402 pre-check."""

from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

import pytest

import pool_router


def _write_warm_local_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, healthy: bool = True) -> None:
    hfile = tmp_path / "local_llm_health.json"
    now = time.time()
    hfile.write_text(
        json.dumps(
            {
                "healthy": healthy,
                "llm_url": pool_router.DEFAULT_LOCAL_LLM_URL,
                "checked_at": now,
                "expires_at": now + 120.0,
                "ttl_s": 180.0,
                "reason": "ok" if healthy else "down",
                "models": [pool_router.DEFAULT_LOCAL_LLM_MODEL] if healthy else [],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(hfile))


def test_small_file_cap_stays_8192_and_oversize_routes_to_hydrogen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert pool_router.DEFAULT_LOCAL_SMALL_FILE_MAX_BYTES == 8192
    _write_warm_local_health(tmp_path, monkeypatch, healthy=True)

    small_f = tmp_path / "small.py"
    small_f.write_text("a = 1\n" * 100, encoding="utf-8")
    big_f = tmp_path / "over_8k.py"
    big_f.write_text("x" * 8193, encoding="utf-8")

    cfg = {"default_everyday_model": "4 Neon", "default_everyday_thinking": "XHigh"}
    plan_small = pool_router.select_execution_plan(
        prompt="Digest file",
        task_type="digest",
        files=[str(small_f)],
        cfg=cfg,
        allow_live_probe=False,
    )
    assert plan_small.primary.pool == "local-llm"
    assert plan_small.primary.timeout_s == 30

    plan_big = pool_router.select_execution_plan(
        prompt="Digest file",
        task_type="digest",
        files=[str(big_f)],
        cfg=cfg,
        allow_live_probe=False,
    )
    assert plan_big.primary.pool == "web-gemini"
    assert plan_big.primary.model == "4 Hydrogen"
    assert plan_big.primary.thinking == "High"
    assert plan_big.primary.timeout_s == 240


def test_fast_web_task_types_and_log_compress_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert pool_router._FAST_WEB_TASK_TYPES == frozenset({"digest", "read-digest", "log-compress"})
    _write_warm_local_health(tmp_path, monkeypatch, healthy=True)

    ok_inline, r_inline = pool_router.is_local_llm_eligible(
        "FAIL tests/test_a.py\nAssertionError: 1 != 2\n",
        task_type="log-compress",
    )
    assert ok_inline is True
    assert r_inline == "local_fast_task:log-compress"

    small_log = tmp_path / "run.log"
    small_log.write_text("line1\nline2\n", encoding="utf-8")
    ok_file, r_file = pool_router.is_local_llm_eligible(
        "Compress log",
        task_type="log-compress",
        files=[str(small_log)],
    )
    assert ok_file is True
    assert r_file == "local_small_file:log-compress"

    plan_inline = pool_router.select_execution_plan(
        prompt="Short log output",
        task_type="log-compress",
        allow_live_probe=False,
    )
    assert plan_inline.primary.pool == "local-llm"
    assert plan_inline.primary.timeout_s == 30

    # Oversized log-compress rejects local-llm and routes to fast Web 4 Hydrogen / High (240s)
    plan_over = pool_router.select_execution_plan(
        prompt="ERR " * 1400,
        task_type="log-compress",
        cfg={"default_everyday_model": "4 Neon", "default_everyday_thinking": "XHigh"},
        allow_live_probe=False,
    )
    assert plan_over.primary.pool == "web-gemini"
    assert plan_over.primary.model == "4 Hydrogen"
    assert plan_over.primary.thinking == "High"
    assert plan_over.primary.timeout_s == 240


def test_is_local_llm_context_overflow_detection() -> None:
    for phrase in (
        "exceed_context_size_error",
        "context_length_exceeded",
        "This model's maximum context length is 4096 tokens",
        "request exceeds available context size",
        "input exceeds n_ctx=4096",
    ):
        assert pool_router.is_local_llm_context_overflow(400, phrase.upper()) is True
        assert pool_router.is_local_llm_context_overflow(None, phrase) is True

    assert pool_router.is_local_llm_context_overflow(500, "exceed_context_size_error") is False
    assert pool_router.is_local_llm_context_overflow(402, "context_length_exceeded") is False
    assert pool_router.is_local_llm_context_overflow(400, "invalid api key") is False
    assert pool_router.is_local_llm_context_overflow(400, "") is False
    assert pool_router.is_local_llm_context_overflow("bad_code", "n_ctx") is False


def test_preflight_input_token_guard_rejects_dense_cjk_and_oversize_prompts() -> None:
    # 2000 CJK chars (6000 UTF-8 bytes) stays under 3500/6000 char caps but exceeds 1800 est tokens
    dense_cjk = "\u4e2d" * 2000
    ok_cjk, r_cjk = pool_router.is_local_llm_eligible(dense_cjk, task_type="summarize")
    assert ok_cjk is False
    assert r_cjk == "prompt_tokens_exceed_local_ctx"

    # 5200 ASCII chars -> int(5200 * 0.35) = 1820 > 1800
    ok_ascii_over, r_ascii = pool_router.is_local_llm_eligible("a" * 5200, task_type="summarize")
    assert ok_ascii_over is False
    assert r_ascii == "prompt_tokens_exceed_local_ctx"

    # 4500 ASCII chars -> int(4500 * 0.35) = 1575 <= 1800 -> stays eligible
    ok_4500, _ = pool_router.is_local_llm_eligible("a" * 4500, task_type="log-compress")
    assert ok_4500 is True

    # Configurable local_llm_max_input_tokens override
    ok_cfg_rej, r_cfg = pool_router.is_local_llm_eligible(
        "a" * 400,
        task_type="summarize",
        cfg={"local_llm_max_input_tokens": 100},
    )
    assert ok_cfg_rej is False
    assert r_cfg == "prompt_tokens_exceed_local_ctx"


def test_relay_via_http_api_checks_billing_cooldown_before_opening_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_file = tmp_path / "billing.json"
    monkeypatch.setenv("AGY_BRIDGE_HTTP_API_STATE", str(state_file))
    cfg = {"api_pool_billing_state_path": str(state_file)}
    key_alpha = "sk-alpha-1234567890"
    key_beta = "sk-beta-0987654321"

    body_402 = json.dumps({"error": {"code": 402, "message": "Prepayment credits are depleted."}}).encode("utf-8")

    def _raise_402(req: urllib.request.Request, timeout: float = 120.0) -> Any:
        raise urllib.error.HTTPError(
            req.full_url,
            402,
            "Payment Required",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(body_402),
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise_402)
    with pytest.raises(pool_router.HttpApiBillingError):
        pool_router.relay_via_http_api(
            "hello",
            base_url="https://example.invalid/v1beta",
            api_key=key_alpha,
            model="gemini-2.5-pro",
            cfg=cfg,
        )

    def _forbid_socket(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("urlopen must not be called while billing cooldown is active")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_socket)
    with pytest.raises(pool_router.HttpApiBillingError) as exc_cd:
        pool_router.relay_via_http_api(
            "hello again",
            base_url="https://example.invalid/v1beta",
            api_key=key_alpha,
            model="gemini-2.5-pro",
            cfg=cfg,
        )
    assert "HTTP API billing cooldown active" in str(exc_cd.value)
    assert "remaining)" in str(exc_cd.value)

    # A different API key clears the stale cooldown and reaches urlopen normally
    class _OkResp:
        def read(self) -> bytes:
            return json.dumps({"candidates": [{"content": {"parts": [{"text": "ok-beta"}]}}]}).encode("utf-8")

        def __enter__(self) -> "_OkResp":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    calls: List[str] = []

    def _ok_urlopen(req: urllib.request.Request, timeout: float = 120.0) -> _OkResp:
        calls.append(req.full_url)
        return _OkResp()

    monkeypatch.setattr(urllib.request, "urlopen", _ok_urlopen)
    out = pool_router.relay_via_http_api(
        "hello beta",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key=key_beta,
        model="gemini-2.5-pro",
        cfg=cfg,
    )
    assert out == "ok-beta"
    assert len(calls) == 1


def test_build_model_cascade_prepends_hydrogen_for_local_llm_and_dedups() -> None:
    casc = pool_router.build_model_cascade(
        "local-llm",
        "Low",
        task_type="summarize",
        local_healthy=True,
        cfg={"default_everyday_model": "4 Neon", "default_everyday_thinking": "XHigh"},
    )
    assert casc[0][0] == "local-llm"
    assert casc[1] == ("web-gemini", "4 Hydrogen", "High")
    assert casc[2] == ("web-gemini", "4 Neon", "XHigh")

    casc_dedup = pool_router.build_model_cascade(
        "local-llm",
        "Low",
        task_type="summarize",
        local_healthy=True,
        cfg={"default_everyday_model": "4 Hydrogen", "default_everyday_thinking": "High"},
    )
    hydrogen_hops = [h for h in casc_dedup if h[0] == "web-gemini" and h[1].lower() == "4 hydrogen"]
    assert len(hydrogen_hops) == 1

    casc_api = pool_router.build_model_cascade(
        "gemini-2.5-pro",
        "High",
        primary_pool="http-api",
        api_available=True,
        cfg={},
    )
    assert casc_api[0][0] == "http-api"
    assert casc_api[1] == ("web-gemini", "4 Neon", "XHigh")


def test_select_execution_plan_fast_web_defaults_and_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_warm_local_health(tmp_path, monkeypatch, healthy=False)
    monkeypatch.setenv("AGY_GEMINI_API_KEY", "sk-test-123")
    cfg = {
        "local_llm_auto": False,
        "api_pool_enabled": False,
        "default_everyday_model": "4 Neon",
        "default_everyday_thinking": "XHigh",
    }

    for tt in ("digest", "read-digest", "log-compress"):
        plan_fast = pool_router.select_execution_plan(
            prompt="Analyze payload",
            task_type=tt,
            cfg=cfg,
            allow_live_probe=False,
        )
        assert plan_fast.primary.pool == "web-gemini"
        assert plan_fast.primary.model == "4 Hydrogen"
        assert plan_fast.primary.thinking == "High"
        assert plan_fast.primary.timeout_s == 240

    # Explicit model overrides fast default; Neon/XHigh retains 420s timeout
    plan_explicit_neon = pool_router.select_execution_plan(
        prompt="Analyze payload",
        task_type="digest",
        model="4 Neon",
        cfg=cfg,
        allow_live_probe=False,
    )
    assert (plan_explicit_neon.primary.model, plan_explicit_neon.primary.thinking) == ("4 Neon", "XHigh")
    assert plan_explicit_neon.primary.timeout_s == 420

    # Explicit 4 Hydrogen on research gets 240s; 4 Hydrogen + XHigh preserves 420s
    plan_hydro_res = pool_router.select_execution_plan(
        prompt="Explain DNS",
        task_type="research",
        model="4 Hydrogen",
        cfg=cfg,
        allow_live_probe=False,
    )
    assert (plan_hydro_res.primary.model, plan_hydro_res.primary.thinking, plan_hydro_res.primary.timeout_s) == (
        "4 Hydrogen",
        "High",
        240,
    )

    plan_hydro_xh = pool_router.select_execution_plan(
        prompt="Explain DNS",
        task_type="research",
        model="4 Hydrogen",
        thinking="XHigh",
        cfg=cfg,
        allow_live_probe=False,
    )
    assert plan_hydro_xh.primary.timeout_s == 420

    # Pro on digest gets 240s; Pro on research stays 180s
    plan_pro_dig = pool_router.select_execution_plan(
        prompt="Digest",
        task_type="digest",
        model="Pro",
        thinking="High",
        cfg=cfg,
        allow_live_probe=False,
    )
    assert plan_pro_dig.primary.timeout_s == 240

    plan_pro_res = pool_router.select_execution_plan(
        prompt="Explain DNS",
        task_type="research",
        model="Pro",
        thinking="High",
        cfg=cfg,
        allow_live_probe=False,
    )
    assert plan_pro_res.primary.timeout_s == 180

    # http-api preserves 120s and everyday research keeps 4 Neon / XHigh (420s)
    plan_api = pool_router.select_execution_plan(
        prompt="Explain DNS",
        task_type="research",
        mode="http-api",
        cfg={**cfg, "api_pool_enabled": True},
        allow_live_probe=False,
    )
    assert plan_api.primary.pool == "http-api"
    assert plan_api.primary.timeout_s == 120

    plan_res = pool_router.select_execution_plan(
        prompt="Explain DNS",
        task_type="research",
        cfg=cfg,
        allow_live_probe=False,
    )
    assert (plan_res.primary.model, plan_res.primary.thinking, plan_res.primary.timeout_s) == (
        "4 Neon",
        "XHigh",
        420,
    )
