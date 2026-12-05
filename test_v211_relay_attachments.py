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
