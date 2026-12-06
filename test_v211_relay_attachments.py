#!/usr/bin/env python3
"""Isolated unit tests for v2.11.0 smart inline attachments, multi-pool routing, failover, and Poteto CLI flags."""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bridge  # noqa: E402
import relay_daemon  # noqa: E402
import web_relay  # noqa: E402


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard_cfg: dict | None = None) -> Path:
    fake_home = tmp_path / "fake_home"
    cfg_dir = fake_home / ".config" / "agy-gemini-bridge"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    if guard_cfg is not None:
        (cfg_dir / "guard.json").write_text(json.dumps(guard_cfg), encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(tmp_path / "local_llm_health.json"))
    monkeypatch.setenv("AGY_BRIDGE_RELAY_SOCK", str(tmp_path / "relay.sock"))
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(tmp_path / "guard_cache"))
    monkeypatch.delenv("AGY_BRIDGE_LOCAL_LLM_AUTO", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_BROWSER_POLICY", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_NO_LAUNCH", raising=False)
    return fake_home


def _run_cli(argv: list[str]) -> dict:
    buf = io.StringIO()
    with mock.patch.object(sys, "stdout", buf):
        rc = bridge.main(argv)
    assert rc == 0, f"CLI failed ({rc}): {argv}"
    return json.loads(buf.getvalue())


def _run_cli_err(argv: list[str]) -> dict:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with mock.patch.object(sys, "stdout", out_buf), mock.patch.object(sys, "stderr", err_buf):
        rc = bridge.main(argv)
    assert rc != 0, f"Expected CLI failure for {argv}, got rc=0"
    return json.loads(err_buf.getvalue())


def test_default_inline_transport_bytes_48kib_and_bundle_plan_all_inline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    assert bridge.DEFAULT_INLINE_TRANSPORT_BYTES == 49152

    empty_plan = bridge.plan_bundle_attachments([], extra_text="hello")
    assert empty_plan.mode == "none"
    assert empty_plan.upload_files == []

    secret_tok = "sk-" + "InlineSecretRedacted1234567890"
    f1 = tmp_path / "alpha.py"
    f2 = tmp_path / "beta.md"
    f1.write_text(f"TOKEN = '{secret_tok}'\n" + ("x = 1\n" * 2000), encoding="utf-8")
    f2.write_text("# Notes\nSee /tmp/ignored/path\n" + ("line\n" * 1000), encoding="utf-8")

    plan = bridge.plan_bundle_attachments([f1, f2], extra_text="Review these files.")
    assert plan.mode == "all-inline"
    assert plan.upload_files == []
    assert len(plan.inline_files) == 2
    assert plan.bundled_files == []
    assert "[BEGIN INLINE ATTACHMENT: alpha.py]" in plan.inline_text
    assert "[BEGIN INLINE ATTACHMENT: beta.md]" in plan.inline_text
    assert secret_tok not in plan.inline_text
    assert "<REDACTED_HOST_PATH>" in plan.inline_text

    # Wire into cmd_run --transport auto with --attach: zero file uploads!
    root = tmp_path / "bridge_work"
    _run_cli(["init", "--bridge-root", str(root), "--no-sync"])
    harness_calls: list[dict] = []

    def fake_harness(**kwargs):
        harness_calls.append(kwargs)
        return {
            "result_md": f"# Result: {kwargs['task_id']}\n\nInline OK.\n",
            "selected_model": "4 Neon",
            "fallback_used": False,
            "latency_s": 0.2,
        }

    with mock.patch.object(bridge.web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
        bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness
    ):
        res = _run_cli([
            "run",
            "--bridge-root", str(root),
            "--no-sync",
            "--synthetic",
            "--mode", "browser-harness",
            "--attach", f"{f1},{f2}",
            "Inspect attached files",
        ])

    assert res["attachment_mode"] == "all-inline"
    assert res["transport"] == "inline"
    assert len(harness_calls) == 1
    assert harness_calls[0]["snapshot_path"] is None
    assert harness_calls[0]["extra_attachments"] == ()
    assert "[BEGIN INLINE ATTACHMENT: alpha.py]" in harness_calls[0]["task_text"]


def test_plan_bundle_attachments_hybrid_single_bundle_over_48kib(tmp_path: Path) -> None:
    cfg_json = tmp_path / "config.json"
    notes_md = tmp_path / "notes.md"
    big1 = tmp_path / "module_one.py"
    big2 = tmp_path / "module_two.py"

    cfg_json.write_text('{"name": "demo", "retries": 3}\n', encoding="utf-8")
    notes_md.write_text("# Design\nKey invariant\n", encoding="utf-8")
    big1.write_text("def a():\n    return 1\n" * 1600, encoding="utf-8")
    big2.write_text("def b():\n    return 2\n" * 1600, encoding="utf-8")

    bundle_dir = tmp_path / "bundles"
    plan = bridge.plan_bundle_attachments(
        [big1, cfg_json, big2, notes_md],
        extra_text="Audit large codebase.",
        bundle_dir=bundle_dir,
        task_id="t_hybrid_1",
    )
    assert plan.mode == "hybrid-single-bundle"
    assert cfg_json.resolve() in plan.inline_files
    assert notes_md.resolve() in plan.inline_files
    assert plan.inline_bytes <= 16384
    assert len(plan.upload_files) == 1
    bundle_file = plan.upload_files[0]
    assert bundle_file.is_file()
    bundle_txt = bundle_file.read_text(encoding="utf-8")
    assert "module_one.py" in bundle_txt
    assert "module_two.py" in bundle_txt
    assert "[BEGIN INLINE ATTACHMENT: config.json]" in plan.inline_text


def test_plan_bundle_attachments_exact_48kib_boundary(tmp_path: Path) -> None:
    wrapper_overhead = len(
        "[BEGIN INLINE ATTACHMENT: bound.txt]\n\n[END INLINE ATTACHMENT: bound.txt]".encode("utf-8")
    )
    bound_file = tmp_path / "bound.txt"

    bound_file.write_text("a" * (49151 - wrapper_overhead), encoding="utf-8")
    plan_under = bridge.plan_bundle_attachments([bound_file], extra_text="", task_id="t_b_under")
    assert plan_under.total_bytes == 49151
    assert plan_under.mode == "all-inline"
    assert plan_under.upload_files == []

    bound_file.write_text("a" * (49153 - wrapper_overhead), encoding="utf-8")
    plan_over = bridge.plan_bundle_attachments(
        [bound_file], extra_text="", bundle_dir=tmp_path / "bundles", task_id="t_b_over"
    )
    assert plan_over.mode == "hybrid-single-bundle"
    assert len(plan_over.upload_files) == 1


def test_plan_bundle_attachments_binary_safety_and_security_exclusion(tmp_path: Path) -> None:
    txt_file = tmp_path / "readme.txt"
    txt_file.write_text("Clean text note.\n", encoding="utf-8")
    bin_file = tmp_path / "diagram.png"
    bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\xff\xfe\x00")

    plan = bridge.plan_bundle_attachments([txt_file, bin_file])
    assert plan.mode != "all-inline"
    assert bin_file.resolve() in plan.binary_files
    assert bin_file.resolve() in plan.upload_files
    assert bin_file.resolve() not in plan.inline_files
    assert "IHDR" not in plan.inline_text
    assert "[BEGIN INLINE ATTACHMENT: readme.txt]" in plan.inline_text

    env_file = tmp_path / ".env"
    env_file.write_text("SECRET_KEY=abc\n", encoding="utf-8")
    with pytest.raises(bridge.BridgeError, match="security exclusion"):
        bridge.plan_bundle_attachments([env_file])


def test_select_auto_mode_local_llm_fast_path_and_legacy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch)

    with mock.patch.object(bridge.web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
        bridge, "_is_local_llm_reachable", return_value=True
    ):
        # Legacy signature (local_llm_auto=None, cfg=None) preserves browser-harness priority
        m_legacy, r_legacy = bridge.select_auto_mode(prompt_chars=400)
        assert m_legacy == "browser-harness"
        assert r_legacy == "browser_harness_available"

        # Explicit local_llm_auto=True routes eligible short research BEFORE browser-harness
        m_fast, r_fast = bridge.select_auto_mode(prompt_chars=400, local_llm_auto=True)
        assert m_fast == "local-llm"
        assert r_fast == "local_llm_fast_path"

        # cfg={"local_llm_auto": True} also activates fast-path
        m_cfg, _ = bridge.select_auto_mode(prompt_chars=400, cfg={"local_llm_auto": True})
        assert m_cfg == "local-llm"

        # Attachments, heavy task_type, or explicit web model reject local-llm -> browser-harness
        m_att, _ = bridge.select_auto_mode(prompt_chars=400, has_attach=True, local_llm_auto=True)
        assert m_att == "browser-harness"

        m_arch, _ = bridge.select_auto_mode(
            prompt_chars=400, task_type="architecture", local_llm_auto=True
        )
        assert m_arch == "browser-harness"

        m_web, _ = bridge.select_auto_mode(prompt_chars=400, model="4 Neon", local_llm_auto=True)
        assert m_web == "browser-harness"

    # Unreachable :11435 falls back cleanly to browser-harness
    with mock.patch.object(bridge.web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
        bridge, "_is_local_llm_reachable", return_value=False
    ):
        m_down, _ = bridge.select_auto_mode(prompt_chars=400, local_llm_auto=True)
        assert m_down == "browser-harness"


def test_account_index_extraction_and_per_account_slot_locks(tmp_path: Path) -> None:
    assert web_relay._extract_account_index("https://gemini.google.com/u/0/app") == 0
    assert web_relay._extract_account_index("https://gemini.google.com/u/2/app/chat123") == 2
    assert web_relay._extract_account_index("https://gemini.google.com/app") is None
    assert web_relay._extract_account_index(None) is None

    broot = tmp_path / "bridge"
    legacy_paths = web_relay._resolve_browser_slot_paths(bridge_root=broot, max_slots=2)
    assert [p.name for p in legacy_paths] == ["slot_0.lock", "slot_1.lock"]

    acct_paths = web_relay._resolve_browser_slot_paths(bridge_root=broot, max_slots=2, account_index=1)
    assert [p.name for p in acct_paths] == ["acct_1_slot_0.lock", "acct_1_slot_1.lock"]

    worker_js = relay_daemon._build_warm_pool_worker_script(
        worker_sock_path="/tmp/test_worker.sock",
        task_space_name="test_space",
        pool_size=1,
        default_gemini_url="https://gemini.google.com/app",
        prewarm_on_start=False,
    )
    assert "accountPrefix(a.pathname) === accountPrefix(b.pathname)" in worker_js


def test_multi_account_rate_limit_failover_and_model_cascade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(
        tmp_path,
        monkeypatch,
        guard_cfg={
            "mode": "hybrid",
            "gemini_account_indices": [0, 1],
            "model_cascade_enabled": True,
        },
    )
    root = tmp_path / "bridge_work"
    _run_cli(["init", "--bridge-root", str(root), "--no-sync"])

    lease_events: list[tuple[str, str]] = []
    outcomes: list[tuple[str, str]] = []

    def fake_acquire(_root, *, is_heavy=False, has_attachments=False, cfg=None, exclude_urls=()):
        del is_heavy, has_attachments, cfg
        for idx, url in ((0, "https://gemini.google.com/u/0/app"), (1, "https://gemini.google.com/u/1/app")):
            if url not in exclude_urls:
                lease_events.append(("acquire", url))
                return {"account_index": idx, "account_url": url, "lease_id": f"lease-{idx}"}
        return None

    def fake_release(_root, url, *, is_heavy=False):
        del is_heavy
        lease_events.append(("release", url))

    def fake_outcome(_root, url, *, outcome="ok", cooldown_s=None, cfg=None):
        del cooldown_s, cfg
        outcomes.append((url, outcome))
        return {"url": url, "outcome": outcome}

    fake_router = types.SimpleNamespace(
        resolve_account_urls=lambda cfg=None: [
            (0, "https://gemini.google.com/u/0/app"),
            (1, "https://gemini.google.com/u/1/app"),
        ],
        acquire_web_account_lease=fake_acquire,
        release_web_account_lease=fake_release,
        record_account_outcome=fake_outcome,
        check_http_api_available=lambda cfg=None: (False, {}),
        build_model_cascade=lambda m, t, **kw: [("web", m, t), ("web", "4 Carbon", t), ("web", "4 Hydrogen", t)],
        is_local_llm_eligible=lambda *a, **kw: (False, "disabled"),
        probe_local_llm_cached=lambda *a, **kw: (False, {}),
    )

    # 1) Account 0 hits 429 rate-limit -> records outcome, releases lease, rotates to Account 1
    seen_urls: list[str] = []

    def harness_rate_limit(**kwargs):
        seen_urls.append(kwargs["gemini_url"])
        if "/u/0/" in kwargs["gemini_url"]:
            raise web_relay.WebRelayError("HTTP 429 Too Many Requests")
        return {
            "result_md": f"# Result: {kwargs['task_id']}\n\nAccount 1 succeeded.\n",
            "selected_model": kwargs["model"],
            "fallback_used": False,
            "latency_s": 0.3,
            "account_index": 1,
        }

    with mock.patch.object(bridge, "pool_router", fake_router), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(bridge.web_relay, "relay_via_browser_harness", side_effect=harness_rate_limit):
        res1 = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "--model", "4 Neon", "Check failover",
        ])

    assert seen_urls == ["https://gemini.google.com/u/0/app", "https://gemini.google.com/u/1/app"]
    assert res1["cascade_hops"] == 1
    assert res1["account_index"] == 1
    assert res1["fallback_used"] is True
    assert ("https://gemini.google.com/u/0/app", "rate_limit") in outcomes
    assert ("https://gemini.google.com/u/1/app", "ok") in outcomes
    assert lease_events.count(("release", "https://gemini.google.com/u/0/app")) == 1
    assert lease_events.count(("release", "https://gemini.google.com/u/1/app")) == 1

    # 2) Timeout triggers model cascade from 4 Neon -> 4 Carbon
    seen_models: list[str] = []

    def harness_model_cascade(**kwargs):
        seen_models.append(kwargs["model"])
        if kwargs["model"] == "4 Neon":
            raise web_relay.WebRelayTimeoutError("Timed out", task_id=kwargs["task_id"])
        return {
            "result_md": f"# Result: {kwargs['task_id']}\n\nCarbon succeeded.\n",
            "selected_model": "4 Carbon",
            "fallback_used": False,
            "latency_s": 0.2,
            "account_index": 0,
        }

    with mock.patch.object(bridge, "pool_router", fake_router), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(bridge.web_relay, "relay_via_browser_harness", side_effect=harness_model_cascade):
        res2 = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "--model", "4 Neon", "Check model cascade",
        ])

    assert seen_models == ["4 Neon", "4 Carbon"]
    assert res2["selected_model"] == "4 Carbon"
    assert res2["cascade_hops"] == 1

    # 3) All accounts exhausted (both u/0 and u/1 raise 429) -> rate_limit recorded for both + clean BridgeError,
    # and automatic http-api fallback when enabled.
    exhausted_outcomes: list[tuple[str, str, str]] = []
    exhausted_releases: list[tuple[str, str | None]] = []

    def fake_acquire_v2(_root, *, is_heavy=False, has_attachments=False, cfg=None, exclude_urls=(), model=""):
        del is_heavy, has_attachments, cfg, model
        for idx, url in ((0, "https://gemini.google.com/u/0/app"), (1, "https://gemini.google.com/u/1/app")):
            if url not in exclude_urls:
                return {"account_index": idx, "account_url": url, "lease_id": f"lease-v2-{idx}"}
        return None

    def fake_release_v2(_root, url, *, is_heavy=False, lease_id=None):
        del is_heavy
        exhausted_releases.append((url, lease_id))

    def fake_outcome_v2(_root, url, *, outcome="ok", cooldown_s=None, cfg=None, model=""):
        del cooldown_s, cfg
        exhausted_outcomes.append((url, outcome, model))
        return {"url": url, "outcome": outcome, "model": model}

    def always_429(**kwargs):
        del kwargs
        raise web_relay.WebRelayError("HTTP 429 Too Many Requests")

    fake_router_closed = types.SimpleNamespace(
        resolve_account_urls=lambda cfg=None: [
            (0, "https://gemini.google.com/u/0/app"),
            (1, "https://gemini.google.com/u/1/app"),
        ],
        acquire_web_account_lease=fake_acquire_v2,
        release_web_account_lease=fake_release_v2,
        record_account_outcome=fake_outcome_v2,
        check_http_api_available=lambda cfg=None: (False, {}),
        build_model_cascade=lambda m, t, **kw: [("web", m, t), ("web", "4 Carbon", t)],
        is_local_llm_eligible=lambda *a, **kw: (False, "disabled"),
        probe_local_llm_cached=lambda *a, **kw: (False, {}),
    )
    with mock.patch.object(bridge, "pool_router", fake_router_closed), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(bridge.web_relay, "relay_via_browser_harness", side_effect=always_429):
        err_res = _run_cli_err([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "--model", "4 Neon", "All exhausted",
        ])
        assert err_res["status"] == "ERROR"
        assert "429" in err_res["error"]

    assert ("https://gemini.google.com/u/0/app", "rate_limit", "4 Neon") in exhausted_outcomes
    assert ("https://gemini.google.com/u/1/app", "rate_limit", "4 Neon") in exhausted_outcomes
    assert ("https://gemini.google.com/u/0/app", "lease-v2-0") in exhausted_releases
    assert ("https://gemini.google.com/u/1/app", "lease-v2-1") in exhausted_releases

    # With http-api enabled in auto mode, exhaustion falls back cleanly to http-api
    monkeypatch.setenv("AGY_GEMINI_API_KEY", "test-ephemeral-key-not-real")
    fake_router_api = types.SimpleNamespace(
        resolve_account_urls=fake_router_closed.resolve_account_urls,
        acquire_web_account_lease=fake_acquire_v2,
        release_web_account_lease=fake_release_v2,
        record_account_outcome=fake_outcome_v2,
        check_http_api_available=lambda cfg=None: (
            True,
            {"enabled": True, "has_key": True, "key_env": "AGY_GEMINI_API_KEY", "base_url": "https://api.example.invalid", "model": "gemini-2.5-pro"},
        ),
        relay_via_http_api=lambda prompt, **kw: "API fallback after 429.",
        build_model_cascade=lambda m, t, **kw: [("web", m, t), ("http-api", "gemini-2.5-pro", "High")],
        is_local_llm_eligible=lambda *a, **kw: (False, "disabled"),
        probe_local_llm_cached=lambda *a, **kw: (False, {}),
    )
    with mock.patch.object(bridge, "pool_router", fake_router_api), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(bridge.web_relay, "relay_via_browser_harness", side_effect=always_429):
        res_api_fb = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "auto", "--model", "4 Neon", "Exhausted fallback to API",
        ])
    assert res_api_fb["mode"] == "http-api"
    assert res_api_fb["fallback_used"] is True
    assert "API fallback after 429." in res_api_fb["result_md"]


def test_upload_stall_fast_fail_s(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_home(tmp_path, monkeypatch)
    assert web_relay.DEFAULT_UPLOAD_STALL_FAST_FAIL_S == 12.0
    assert web_relay.resolve_upload_stall_fast_fail_seconds() == 12.0
    assert web_relay.resolve_upload_stall_fast_fail_seconds(explicit=4.5) == 4.5

    f_up = tmp_path / "upload.txt"
    f_up.write_text("payload", encoding="utf-8")
    fake_page = mock.MagicMock()

    def fake_eval(js_src: str, arg=None):
        del arg
        if "candidatesSummary" in js_src:
            return {"found": True, "count": 1, "validCount": 1, "selectedAccept": ".txt", "selectedMultiple": False}
        if "matchedCount" in js_src:
            return {"count": 0, "matchedCount": 0, "visSpins": 1, "errorText": "", "authError": "", "urlPath": "/app"}
        return ""

    fake_page.evaluate.side_effect = fake_eval
    clock = {"t": 100.0}

    with mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock["t"]), mock.patch.object(
        web_relay.time, "sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + float(s))
    ):
        with pytest.raises(web_relay.WebRelayUploadError) as exc_info:
            web_relay._upload_playwright_attachments(
                fake_page,
                [{"upload_path": f_up, "display_name": "upload.txt"}],
                upload_timeout=60.0,
                upload_stall_fast_fail_s=1.0,
            )

    assert "upload_stall" in str(exc_info.value)
    assert clock["t"] - 100.0 < 5.0

    harness_script = web_relay._build_browser_harness_relay_script(
        task_id="t_stall",
        task_text="hi",
        upload_timeout=60.0,
        upload_stall_fast_fail_s=9.0,
    )
    assert "UPLOAD_STALL_FAST_FAIL_S = 9.0" in harness_script
    assert "upload_stall:" in harness_script


def test_presets_pools_cli_compact_reingest_and_http_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch, guard_cfg={"mode": "hybrid", "reingest_max_chars": 800})
    root = tmp_path / "bridge_work"
    _run_cli(["init", "--bridge-root", str(root), "--no-sync"])

    presets_res = _run_cli(["presets"])
    names = {p["name"] for p in presets_res["presets"]}
    assert {"wish-plan", "wish-audit", "wish-implement", "wish-debug", "wish-compress"} <= names

    with mock.patch.object(bridge, "_is_local_llm_reachable", return_value=False), mock.patch.object(
        bridge.web_relay, "get_browser_harness_status", return_value={"usable": False}
    ):
        if bridge.pool_router is not None and hasattr(bridge.pool_router, "probe_local_llm_cached"):
            with mock.patch.object(
                bridge.pool_router,
                "probe_local_llm_cached",
                return_value=(False, {"url": bridge.DEFAULT_LLM_URL, "healthy": False}),
            ):
                pools_res = _run_cli(["pools", "--bridge-root", str(root), "--no-sync"])
        else:
            pools_res = _run_cli(["pools", "--bridge-root", str(root), "--no-sync"])
    assert pools_res["command"] == "pools"
    assert pools_res["local_llm"]["healthy"] is False

    # Test --preset wish-audit, --compact, --account-url, and re-ingestion compaction vs --full-stdout
    long_body = ("# Heading One\n\n" + ("Detailed finding line.\n" * 400) + "\n## Summary\nFinal VERIFY line.\n")
    harness_calls: list[dict] = []

    def fake_harness(**kwargs):
        harness_calls.append(kwargs)
        return {
            "result_md": f"# Result: {kwargs['task_id']}\n\n{long_body}",
            "selected_model": "4 Neon",
            "fallback_used": False,
            "latency_s": 0.4,
            "account_index": 2,
        }

    with mock.patch.object(bridge.web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
        bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness
    ):
        res_comp = _run_cli([
            "run",
            "--bridge-root", str(root),
            "--no-sync",
            "--synthetic",
            "--mode", "browser-harness",
            "--preset", "wish-audit",
            "--compact",
            "--account-url", "https://gemini.google.com/u/2/app",
            "Audit module",
        ])

        res_full = _run_cli([
            "run",
            "--bridge-root", str(root),
            "--no-sync",
            "--synthetic",
            "--mode", "browser-harness",
            "--no-compact",
            "--full-stdout",
            "Audit module full",
        ])

    assert harness_calls[0]["gemini_url"] == "https://gemini.google.com/u/2/app"
    assert res_comp["account_index"] == 2
    assert res_comp["preset"] == "wish-audit"
    assert res_comp["compact"] is True
    assert res_comp["reingest_saved_chars"] > 0
    assert str(res_comp["outbox_path"]) in res_comp["result_md"]
    assert len(res_comp["result_md"]) < len(long_body)
    outbox_full = Path(res_comp["outbox_path"]).read_text(encoding="utf-8")
    assert "Detailed finding line." in outbox_full
    assert len(outbox_full) > len(res_comp["result_md"])

    assert res_full["reingest_saved_chars"] == 0
    assert len(res_full["result_md"]) > len(res_comp["result_md"])

    # --mode http-api
    monkeypatch.setenv("AGY_GEMINI_API_KEY", "test-ephemeral-key-not-real")
    _isolate_home(tmp_path, monkeypatch, guard_cfg={"api_pool_enabled": True, "api_pool_key_env": "AGY_GEMINI_API_KEY"})
    fake_api_router = types.SimpleNamespace(
        check_http_api_available=lambda cfg=None: (
            True,
            {"enabled": True, "has_key": True, "key_env": "AGY_GEMINI_API_KEY", "base_url": "https://api.example.invalid", "model": "gemini-2.5-pro"},
        ),
        relay_via_http_api=lambda prompt, **kw: "API reply ok.",
    )
    with mock.patch.object(bridge, "pool_router", fake_api_router):
        res_api = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "http-api", "Quick API check",
        ])
    assert res_api["mode"] == "http-api"
    assert "API reply ok." in res_api["result_md"]


def test_wait_response_event_driven_post_loop_requires_not_has_spinner() -> None:
    ego_js = web_relay._build_ego_browser_relay_script(
        task_id="t_spin",
        task_text="hi",
        attachments=(),
        assets_out_dir="",
        gemini_url="https://gemini.google.com/app",
        candidates=["4 Neon"],
        thinking="High",
        timeout=30,
    )
    daemon_js = relay_daemon._build_warm_pool_worker_script(
        worker_sock_path="/tmp/test_worker.sock",
        task_space_name="test_space",
        pool_size=1,
        default_gemini_url="https://gemini.google.com/app",
        prewarm_on_start=False,
    )
    pat = re.compile(
        r"if\s*\(\s*s\s*&&\s*p\.count\s*>\s*0\s*&&\s*p\.hasHeader\s*&&\s*!p\.stopActive\s*&&\s*!p\.hasSpinner\s*&&\s*quietMs\s*>=\s*3000\s*\)"
    )
    assert pat.search(ego_js), "web_relay waitResponseEventDriven post-loop check must require !p.stopActive && !p.hasSpinner"
    assert pat.search(daemon_js), "relay_daemon waitResponseEventDriven post-loop check must require !p.stopActive && !p.hasSpinner"


def test_browser_harness_daemon_failover_cdp_http_api_local_llm_and_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch, guard_cfg={"mode": "hybrid", "local_llm_auto": True})
    root = tmp_path / "bridge_work"
    _run_cli(["init", "--bridge-root", str(root), "--no-sync"])

    # 1) daemon startup failure -> automatic direct CDP failover
    cdp_calls: list[dict] = []

    def fake_cdp_relay(**kwargs):
        cdp_calls.append(kwargs)
        return f"# Result: {kwargs['task_id']}\n\nRecovered via CDP.\n", {
            "selected_model": kwargs.get("model", "4 Neon"),
            "latency_s": 0.15,
            "fallback_used": False,
        }

    with mock.patch.object(bridge, "pool_router", None), mock.patch.object(
        bridge, "_is_local_llm_reachable", return_value=False
    ), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(
        bridge.web_relay,
        "relay_via_browser_harness",
        side_effect=web_relay.WebRelayError("browser-harness: daemon default didn't come up"),
    ), mock.patch.object(bridge, "_playwright_available", return_value=True), mock.patch.object(
        bridge, "_probe_cdp_reachable", return_value=True
    ), mock.patch.object(bridge, "_relay_via_cdp", side_effect=fake_cdp_relay):
        res_cdp = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "auto", "Test daemon failover to cdp",
        ])

    assert len(cdp_calls) == 1
    assert res_cdp["mode"] == "cdp"
    assert res_cdp["channel"] == "cdp"
    assert res_cdp["channel_failover_from"] == "browser-harness"
    assert res_cdp["fallback_used"] is True
    assert "Recovered via CDP." in res_cdp["result_md"]

    # 2) Runtime.evaluate timed out waiting for the daemon + CDP unavailable -> http-api failover
    monkeypatch.setenv("AGY_GEMINI_API_KEY", "test-ephemeral-key-not-real")
    _isolate_home(
        tmp_path,
        monkeypatch,
        guard_cfg={"api_pool_enabled": True, "api_pool_key_env": "AGY_GEMINI_API_KEY"},
    )
    fake_api_router = types.SimpleNamespace(
        check_http_api_available=lambda cfg=None: (
            True,
            {"enabled": True, "has_key": True, "key_env": "AGY_GEMINI_API_KEY", "base_url": "https://api.example.invalid", "model": "gemini-2.5-pro"},
        ),
        relay_via_http_api=lambda prompt, **kw: "Recovered via HTTP API.",
        build_model_cascade=lambda m, t, **kw: [("web-gemini", m, t)],
        is_local_llm_eligible=lambda *a, **kw: (False, "disabled"),
        probe_local_llm_cached=lambda *a, **kw: (False, {}),
    )
    with mock.patch.object(bridge, "pool_router", fake_api_router), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(
        bridge.web_relay,
        "relay_via_browser_harness",
        side_effect=web_relay.WebRelayTimeoutError(
            "Runtime.evaluate timed out waiting for the daemon", task_id="t_daemon_to"
        ),
    ), mock.patch.object(bridge, "_playwright_available", return_value=False):
        res_api = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "Test daemon failover to http-api",
        ])

    assert res_api["mode"] == "http-api"
    assert res_api["channel"] == "http-api"
    assert res_api["channel_failover_from"] == "browser-harness"
    assert "Recovered via HTTP API." in res_api["result_md"]

    # 3) CDP fails + http-api disabled + no attachments -> local-llm failover
    _isolate_home(tmp_path, monkeypatch, guard_cfg={"mode": "hybrid", "local_llm_auto": True, "api_pool_enabled": False})
    with mock.patch.object(bridge, "pool_router", None), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(
        bridge.web_relay,
        "relay_via_browser_harness",
        side_effect=web_relay.WebRelayError("connection refused on daemon socket"),
    ), mock.patch.object(bridge, "_playwright_available", return_value=True), mock.patch.object(
        bridge, "_probe_cdp_reachable", return_value=True
    ), mock.patch.object(
        bridge, "_relay_via_cdp", side_effect=bridge.BridgeError("cdp connect failed")
    ), mock.patch.object(
        bridge, "_is_local_llm_reachable", return_value=True
    ), mock.patch.object(
        bridge, "_relay_via_local_llm", return_value="# Result: local\n\nRecovered via local-llm.\n"
    ):
        res_loc = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "Short local fallback question",
        ])

    assert res_loc["mode"] == "local-llm"
    assert res_loc["channel"] == "local-llm"
    assert res_loc["channel_failover_from"] == "browser-harness"
    assert "Recovered via local-llm." in res_loc["result_md"]

    # 4) Fail-closed when all fallback channels fail or are unavailable
    with mock.patch.object(bridge, "pool_router", None), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(
        bridge.web_relay,
        "relay_via_browser_harness",
        side_effect=web_relay.WebRelayError("browser-harness relay failed: socket closed"),
    ), mock.patch.object(bridge, "_playwright_available", return_value=True), mock.patch.object(
        bridge, "_probe_cdp_reachable", return_value=True
    ), mock.patch.object(
        bridge, "_relay_via_cdp", side_effect=bridge.BridgeError("cdp target crashed")
    ), mock.patch.object(bridge, "_is_local_llm_reachable", return_value=False):
        err_closed = _run_cli_err([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "Fail closed check",
        ])
        assert err_closed["status"] == "ERROR"
        assert "socket closed" in err_closed["error"]
        assert "cdp target crashed" in err_closed["error"]


def test_response_cache_hit_and_no_cache_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch, guard_cfg={"response_cache_ttl_s": 900})
    root = tmp_path / "bridge_work"
    _run_cli(["init", "--bridge-root", str(root), "--no-sync"])

    cache_store: dict[str, dict] = {}
    harness_calls: list[dict] = []

    def fake_compute_key(prompt, *, files_digest="", task_type="research", model_tier="", preset=""):
        return f"key:{task_type}:{model_tier}:{preset}:{files_digest}:{prompt}"

    def fake_lookup(_root, key, *, ttl_s=900.0):
        del _root, ttl_s
        return cache_store.get(key)

    def fake_store(_root, key, *, result_md, meta=None, ttl_s=900.0, max_entries=64):
        del _root, ttl_s, max_entries
        cache_store[key] = {"result_md": result_md, "meta": dict(meta or {})}
        return tmp_path / "cache_entry.json"

    fake_cache_router = types.SimpleNamespace(
        compute_response_cache_key=fake_compute_key,
        lookup_response_cache=fake_lookup,
        store_response_cache=fake_store,
        resolve_account_urls=lambda cfg=None: [(None, bridge.DEFAULT_GEMINI_APP_URL)],
        check_http_api_available=lambda cfg=None: (False, {}),
        build_model_cascade=lambda m, t, **kw: [("web-gemini", m, t)],
        is_local_llm_eligible=lambda *a, **kw: (False, "disabled"),
        probe_local_llm_cached=lambda *a, **kw: (False, {}),
    )

    def fake_harness(**kwargs):
        harness_calls.append(kwargs)
        return {
            "result_md": f"# Result: {kwargs['task_id']}\n\nLive answer #{len(harness_calls)}.\n",
            "selected_model": "4 Neon",
            "fallback_used": False,
            "latency_s": 0.25,
        }

    with mock.patch.object(bridge, "pool_router", fake_cache_router), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness):
        res1 = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "Explain cache invariance",
        ])
        assert res1["response_cache_hit"] is False
        assert len(harness_calls) == 1

        # Second identical run hits response-cache with 0 harness calls and elapsed_ms == 0
        res2 = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "Explain   cache   invariance",
        ])
        assert res2["channel"] == "response-cache"
        assert res2["mode"] == "response-cache"
        assert res2["response_cache_hit"] is True
        assert res2["elapsed_ms"] == 0
        assert len(harness_calls) == 1
        outbox_cached = Path(res2["outbox_path"]).read_text(encoding="utf-8")
        archive_cached = Path(res2["result_path"]).read_text(encoding="utf-8")
        assert "Live answer #1." in outbox_cached
        assert archive_cached == outbox_cached

        # --no-cache bypasses cache and invokes live harness again
        res3 = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "--no-cache", "Explain cache invariance",
        ])
        assert res3["response_cache_hit"] is False
        assert len(harness_calls) == 2
        assert "Live answer #2." in res3["result_md"]

    # Also verify `relay --no-cache` parser flag and cmd_relay browser-harness->cdp failover
    pack_res = _run_cli([
        "pack", "--bridge-root", str(root), "--no-sync", "--synthetic",
        "--type", "research", "--title", "Relay failover",
        "--instructions", "Verify relay daemon failover",
    ])
    tid = pack_res["taskId"]
    with mock.patch.object(bridge, "pool_router", None), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(
        bridge.web_relay,
        "relay_via_browser_harness",
        side_effect=web_relay.WebRelayError("browser-harness: daemon default didn't come up"),
    ), mock.patch.object(bridge, "_playwright_available", return_value=True), mock.patch.object(
        bridge, "_probe_cdp_reachable", return_value=True
    ), mock.patch.object(
        bridge,
        "_relay_via_cdp",
        return_value=(f"# Result: {tid}\n\nRelay CDP ok.\n", {"selected_model": "4 Neon", "latency_s": 0.1}),
    ):
        relay_res = _run_cli([
            "relay", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--task-id", tid, "--mode", "browser-harness", "--no-cache",
        ])
    assert relay_res["mode"] == "cdp"
    assert relay_res["channel_failover_from"] == "browser-harness"


def test_single_account_run_resets_consecutive_errors_and_cdp_failover_resets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    _isolate_home(tmp_path, monkeypatch, guard_cfg={"mode": "hybrid"})
    root = tmp_path / "bridge_work"
    _run_cli(["init", "--bridge-root", str(root), "--no-sync"])

    state_path = root / "00_STATE" / "account_pool_state.json"
    state_path.write_text(
        json.dumps(
            {
                "version": 1,
                "updated_at": time.time(),
                "accounts": {
                    bridge.DEFAULT_GEMINI_APP_URL: {
                        "account_index": None,
                        "account_url": bridge.DEFAULT_GEMINI_APP_URL,
                        "active_leases": 0,
                        "active_heavy_leases": 0,
                        "total_leases": 0,
                        "consecutive_errors": 24,
                        "cooldown_until_ts": time.time() + 900.0,
                        "auth_quarantine_until_ts": 0.0,
                        "upload_degraded_until_ts": 0.0,
                        "last_outcome": "timeout",
                        "last_outcome_ts": time.time(),
                        "leases": {},
                        "model_cooldowns": {},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    def fake_harness(**kwargs):
        return {
            "result_md": f"# Result: {kwargs['task_id']}\n\nSingle-account ok.\n",
            "selected_model": "4 Carbon",
            "fallback_used": False,
            "latency_s": 0.2,
        }

    with mock.patch.object(bridge.web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
        bridge.web_relay, "relay_via_browser_harness", side_effect=fake_harness
    ):
        res = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "--model", "4 Carbon", "Single account recovery",
        ])
    assert res["selected_model"] == "4 Carbon"
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    acct = persisted["accounts"][bridge.DEFAULT_GEMINI_APP_URL]
    assert acct["consecutive_errors"] == 0
    assert acct["cooldown_until_ts"] == 0.0
    assert acct["last_outcome"] == "ok"
    assert acct["total_successes"] == 1
    assert acct["total_leases"] >= 1

    # Now re-dirty errors and verify CDP daemon-failover path also resets consecutive_errors
    acct["consecutive_errors"] = 5
    acct["cooldown_until_ts"] = time.time() + 600.0
    state_path.write_text(json.dumps(persisted), encoding="utf-8")

    fake_pw_pkg = types.SimpleNamespace(sync_api=types.SimpleNamespace(sync_playwright=mock.MagicMock()))
    with mock.patch.dict(
        sys.modules, {"playwright": fake_pw_pkg, "playwright.sync_api": fake_pw_pkg.sync_api}
    ), mock.patch.object(bridge.web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
        bridge.web_relay,
        "relay_via_browser_harness",
        side_effect=web_relay.WebRelayError("browser-harness: daemon default didn't come up"),
    ), mock.patch.object(
        bridge.web_relay,
        "discover_cdp_endpoint",
        return_value={"reachable": True, "browser_ws_url": "ws://127.0.0.1:9222/devtools/browser/test"},
    ), mock.patch.object(
        bridge.web_relay,
        "relay_via_web_gemini",
        return_value={"result_md": "# Result: cdp_ok\n\nRecovered.\n", "selected_model": "4 Carbon", "latency_s": 0.1},
    ):
        res_cdp = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "--model", "4 Carbon", "CDP failover recovery",
        ])
    assert res_cdp["channel"] == "cdp"
    persisted2 = json.loads(state_path.read_text(encoding="utf-8"))
    acct2 = persisted2["accounts"][bridge.DEFAULT_GEMINI_APP_URL]
    assert acct2["consecutive_errors"] == 0
    assert acct2["cooldown_until_ts"] == 0.0
    assert acct2["last_outcome"] == "ok"


def test_cmd_run_upload_error_inline_fallback_skip_budget_and_lease_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(
        tmp_path,
        monkeypatch,
        guard_cfg={"mode": "hybrid", "inline_payload_max_bytes": 49152, "model_cascade_enabled": True},
    )
    root = tmp_path / "bridge_work"
    _run_cli(["init", "--bridge-root", str(root), "--no-sync"])

    # A) Oversized (> 49152B) single attachment hits BridgeUploadError:
    # - does not cascade to 4 Hydrogen on same single account
    # - reports inline_fallback_skipped(142803B > 49152B)
    # - clears task lease from gemini -> idle
    huge_file = tmp_path / "huge.ts"
    huge_file.write_text("x" * 142803, encoding="utf-8")
    single_calls: list[dict] = []

    def fail_mount(**kwargs):
        single_calls.append(kwargs)
        raise web_relay.WebRelayUploadError(
            "Could not mount compatible non-image Gemini file upload input (candidates=0, menu_clicked=True)."
        )

    with mock.patch.object(bridge.web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
        bridge.web_relay, "relay_via_browser_harness", side_effect=fail_mount
    ):
        err_huge = _run_cli_err([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "--model", "4 Carbon",
            "--attach", str(huge_file), "Audit huge ts",
        ])
    assert len(single_calls) == 1
    assert "inline_fallback_skipped(" in err_huge["error"]
    assert "> 49152B)" in err_huge["error"]
    lease_files = list((root / "00_STATE" / "LEASES").glob("*.json"))
    assert lease_files
    for lf in lease_files:
        lease_data = json.loads(lf.read_text(encoding="utf-8"))
        assert lease_data["holder"] == "idle"
        assert "error:" in lease_data["note"]

    # B) Multi-account retry on "Could not mount compatible" classifies as upload_stall and rotates account
    _isolate_home(
        tmp_path,
        monkeypatch,
        guard_cfg={
            "mode": "hybrid",
            "gemini_account_indices": [0, 1],
            "inline_payload_max_bytes": 49152,
            "model_cascade_enabled": True,
        },
    )
    seen_urls: list[str] = []

    def multi_mount(**kwargs):
        seen_urls.append(kwargs["gemini_url"])
        if "/u/0/" in kwargs["gemini_url"]:
            raise web_relay.WebRelayUploadError(
                "Could not mount compatible non-image Gemini file upload input (candidates=0, menu_clicked=True)."
            )
        return {
            "result_md": f"# Result: {kwargs['task_id']}\n\nAcct 1 mounted ok.\n",
            "selected_model": kwargs["model"],
            "fallback_used": False,
            "latency_s": 0.2,
        }

    with mock.patch.object(bridge.web_relay, "is_browser_harness_available", return_value=True), mock.patch.object(
        bridge.web_relay, "relay_via_browser_harness", side_effect=multi_mount
    ):
        res_multi = _run_cli([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "--model", "4 Carbon",
            "--attach", str(huge_file), "Multi account mount",
        ])
    assert seen_urls == ["https://gemini.google.com/u/0/app", "https://gemini.google.com/u/1/app"]
    assert res_multi["cascade_hops"] == 1

    # C) Cascade wall-clock budget cap prevents starting Hop 1 after Hop 0 burns full timeout
    _isolate_home(tmp_path, monkeypatch, guard_cfg={"mode": "hybrid", "model_cascade_enabled": True})
    clock = {"t": 1000.0}
    timeout_calls: list[dict] = []

    def slow_timeout(**kwargs):
        timeout_calls.append(kwargs)
        clock["t"] += 360.0
        raise web_relay.WebRelayTimeoutError("Timed out after 360s", task_id=kwargs["task_id"])

    with mock.patch.object(bridge.time, "monotonic", side_effect=lambda: clock["t"]), mock.patch.object(
        bridge.web_relay, "is_browser_harness_available", return_value=True
    ), mock.patch.object(bridge.web_relay, "relay_via_browser_harness", side_effect=slow_timeout):
        err_to = _run_cli_err([
            "run", "--bridge-root", str(root), "--no-sync", "--synthetic",
            "--mode", "browser-harness", "--model", "4 Carbon", "--timeout", "360",
            "Budget capped timeout",
        ])
    assert len(timeout_calls) == 1
    assert "Timed out after 360s" in err_to["error"]


def test_c1_playwright_dropzone_paste_fallback_and_strict_gates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_home(tmp_path, monkeypatch)
    monkeypatch.setenv("AGY_ENABLE_DROPZONE_UPLOAD", "1")
    f_small = tmp_path / "notes.txt"
    f_small.write_text("hello dropzone upload", encoding="utf-8")

    # 1) Dropzone succeeds when PROBE_UPLOAD_STATE_JS reports chip count 0 -> 1 with visSpins=0
    calls1: list[str] = []
    probe_seq1 = iter([
        {"count": 0, "matchedCount": 0, "visSpins": 0, "errorText": "", "authError": ""},
        {"count": 1, "matchedCount": 1, "visSpins": 0, "errorText": "", "authError": ""},
    ])

    def eval_drop_ok(js_src: str, arg=None):
        del arg
        if "candidatesSummary" in js_src:
            return {"found": False, "count": 0}
        if ").appendChunk(" in js_src:
            calls1.append("appendChunk")
            return {"ok": True, "chunks": 1}
        if ").dispatchDrop(" in js_src:
            calls1.append("dispatchDrop")
            return {"ok": True, "stage": "dropzone"}
        if ").dispatchPaste(" in js_src:
            calls1.append("dispatchPaste")
            return {"ok": True, "stage": "paste"}
        if ").clearCache(" in js_src:
            calls1.append("clearCache")
            return True
        if "matchedCount" in js_src:
            return next(probe_seq1, {"count": 1, "matchedCount": 1, "visSpins": 0, "errorText": "", "authError": ""})
        return False

    fake_page1 = mock.MagicMock()
    fake_page1.expect_file_chooser = None
    fake_page1.evaluate.side_effect = eval_drop_ok
    clock1 = {"t": 100.0}
    with mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock1["t"]), mock.patch.object(
        web_relay.time, "sleep", side_effect=lambda s: clock1.__setitem__("t", clock1["t"] + float(s))
    ):
        web_relay._upload_playwright_attachments(
            fake_page1,
            [{"upload_path": f_small, "display_name": "notes.txt"}],
            upload_timeout=10.0,
        )
    assert "appendChunk" in calls1 and "dispatchDrop" in calls1 and "clearCache" in calls1
    assert "dispatchPaste" not in calls1

    # 2) Dropzone doesn't mount chip -> falls back to Paste -> settles -> clearCache runs
    calls2: list[str] = []
    clock2 = {"t": 200.0}

    def eval_paste_ok(js_src: str, arg=None):
        del arg
        if "candidatesSummary" in js_src:
            return {"found": False, "count": 0}
        if ").appendChunk(" in js_src:
            calls2.append("appendChunk")
            return {"ok": True, "chunks": 1}
        if ").dispatchDrop(" in js_src:
            calls2.append("dispatchDrop")
            return {"ok": True, "stage": "dropzone"}
        if ").dispatchPaste(" in js_src:
            calls2.append("dispatchPaste")
            return {"ok": True, "stage": "paste"}
        if ").clearCache(" in js_src:
            calls2.append("clearCache")
            return True
        if "matchedCount" in js_src:
            if "dispatchPaste" in calls2:
                return {"count": 1, "matchedCount": 1, "visSpins": 0, "errorText": "", "authError": ""}
            return {"count": 0, "matchedCount": 0, "visSpins": 0, "errorText": "", "authError": ""}
        return False

    fake_page2 = mock.MagicMock()
    fake_page2.expect_file_chooser = None
    fake_page2.evaluate.side_effect = eval_paste_ok
    with mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock2["t"]), mock.patch.object(
        web_relay.time, "sleep", side_effect=lambda s: clock2.__setitem__("t", clock2["t"] + float(s))
    ):
        web_relay._upload_playwright_attachments(
            fake_page2,
            [{"upload_path": f_small, "display_name": "notes.txt"}],
            upload_timeout=10.0,
        )
    assert calls2 == ["appendChunk", "dispatchDrop", "dispatchPaste", "clearCache"]

    # 3) Anti-X4 strict gate: dispatchDrop/dispatchPaste return ok=True, but chip never mounts -> WebRelayUploadError
    calls3: list[str] = []
    clock3 = {"t": 300.0}

    def eval_no_chip(js_src: str, arg=None):
        del arg
        if "candidatesSummary" in js_src:
            return {"found": False, "count": 0}
        if ").appendChunk(" in js_src:
            calls3.append("appendChunk")
            return {"ok": True}
        if ").dispatchDrop(" in js_src:
            calls3.append("dispatchDrop")
            return {"ok": True}
        if ").dispatchPaste(" in js_src:
            calls3.append("dispatchPaste")
            return {"ok": True}
        if ").clearCache(" in js_src:
            calls3.append("clearCache")
            return True
        if "matchedCount" in js_src:
            return {"count": 0, "matchedCount": 0, "visSpins": 0, "errorText": "", "authError": ""}
        return False

    fake_page3 = mock.MagicMock()
    fake_page3.expect_file_chooser = None
    fake_page3.evaluate.side_effect = eval_no_chip
    with mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock3["t"]), mock.patch.object(
        web_relay.time, "sleep", side_effect=lambda s: clock3.__setitem__("t", clock3["t"] + float(s))
    ):
        with pytest.raises(web_relay.WebRelayUploadError):
            web_relay._upload_playwright_attachments(
                fake_page3,
                [{"upload_path": f_small, "display_name": "notes.txt"}],
                upload_timeout=10.0,
            )
    assert "clearCache" in calls3

    # 4) Oversize (> 4 MiB) file skips dropzone+paste without appendChunk
    f_big = tmp_path / "big.bin"
    f_big.write_bytes(b"x" * (web_relay.DROPZONE_MAX_BYTES + 1))
    calls4: list[str] = []
    fake_page4 = mock.MagicMock()
    fake_page4.expect_file_chooser = None
    fake_page4.evaluate.side_effect = lambda js_src, arg=None: (
        calls4.append("appendChunk") if ").appendChunk(" in js_src else ({"found": False, "count": 0} if "candidatesSummary" in js_src else False)
    )
    clock4 = {"t": 400.0}
    with mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock4["t"]), mock.patch.object(
        web_relay.time, "sleep", side_effect=lambda s: clock4.__setitem__("t", clock4["t"] + float(s))
    ):
        with pytest.raises(web_relay.WebRelayUploadError) as exc_big:
            web_relay._upload_playwright_attachments(
                fake_page4,
                [{"upload_path": f_big, "display_name": "big.bin"}],
                upload_timeout=10.0,
            )
    assert "oversize" in str(exc_big.value)
    assert calls4 == []

    # 5) Kill-switch AGY_ENABLE_DROPZONE_UPLOAD=0 skips dropzone+paste
    monkeypatch.setenv("AGY_ENABLE_DROPZONE_UPLOAD", "0")
    calls5: list[str] = []
    fake_page5 = mock.MagicMock()
    fake_page5.expect_file_chooser = None
    fake_page5.evaluate.side_effect = lambda js_src, arg=None: (
        calls5.append("appendChunk") if ").appendChunk(" in js_src else ({"found": False, "count": 0} if "candidatesSummary" in js_src else False)
    )
    clock5 = {"t": 500.0}
    with mock.patch.object(web_relay.time, "monotonic", side_effect=lambda: clock5["t"]), mock.patch.object(
        web_relay.time, "sleep", side_effect=lambda s: clock5.__setitem__("t", clock5["t"] + float(s))
    ):
        with pytest.raises(web_relay.WebRelayUploadError) as exc_ks:
            web_relay._upload_playwright_attachments(
                fake_page5,
                [{"upload_path": f_small, "display_name": "notes.txt"}],
                upload_timeout=10.0,
            )
    assert "disabled" in str(exc_ks.value)
    assert calls5 == []
