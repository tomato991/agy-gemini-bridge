#!/usr/bin/env python3
"""Tests for Gemini ecosystem upgrades: --preview receipt, tighten-only policy, doctor MCP handshake, selectors, and notices."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import _bridge_util
import bridge
import dx_ops
import gemini_dom_js
import relay_daemon
import web_relay

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_run_preview_zero_network_redacts_and_invalidates_on_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    proj = tmp_path / "demo_repo"
    proj.mkdir()
    src = proj / "app.py"
    src.write_text("TOKEN = 'ghp_" + ("a" * 36) + "'\ndef ok(): return 1\n", encoding="utf-8")
    env_file = proj / ".env"
    env_file.write_text("SECRET=123\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")

    # Ensure zero browser/relay dispatch is called
    with mock.patch.object(bridge, "_execute_fast_run_spec", side_effect=AssertionError("preview must not dispatch")):
        rc1 = bridge.main([
            "run", "--preview", "--project", str(proj),
            "--files", "app.py", ".env", "../outside.txt",
            "--model", "4 Hydrogen",
            "Audit app",
        ])
        assert rc1 == 0
        out1 = capsys.readouterr().out
        assert "Preview Receipt (READY_FOR_DISPATCH)" in out1

        res1 = bridge._build_run_preview_receipt(
            instructions="Audit app",
            project=str(proj),
            files=["app.py", ".env", "../outside.txt"],
            include_diff=False,
            mode="auto",
            model="4 Hydrogen",
            thinking="High",
            task_type="research",
        )
        assert res1["status"] == "PREVIEW"
        assert res1["network_io"] is False
        assert res1["browser_launched"] is False
        assert res1["redaction_count"] >= 1
        assert len(res1["included_files"]) == 1
        assert res1["included_files"][0]["path"] == "app.py"
        assert any(e["path"] == ".env" for e in res1["excluded_files"])
        assert any(e["reason"] == "outside_project_root" for e in res1["excluded_files"])
        assert res1["airgap_blocked"] is False

        # Mutating file content MUST invalidate preview_sha256
        src.write_text("def ok(): return 2\n", encoding="utf-8")
        res2 = bridge._build_run_preview_receipt(
            instructions="Audit app",
            project=str(proj),
            files=["app.py"],
            include_diff=False,
            mode="auto",
            model="4 Hydrogen",
            thinking="High",
            task_type="research",
        )
        assert res2["preview_sha256"] != res1["preview_sha256"]

        # Mutating target model MUST invalidate preview_sha256
        res3 = bridge._build_run_preview_receipt(
            instructions="Audit app",
            project=str(proj),
            files=["app.py"],
            include_diff=False,
            mode="auto",
            model="4 Neon",
            thinking="XHigh",
            task_type="research",
        )
        assert res3["preview_sha256"] != res2["preview_sha256"]

        # Adding repo airgap policy MUST flip airgap_blocked=True and invalidate hash
        (proj / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
        res4 = bridge._build_run_preview_receipt(
            instructions="Audit app",
            project=str(proj),
            files=["app.py"],
            include_diff=False,
            mode="auto",
            model="4 Neon",
            thinking="XHigh",
            task_type="research",
        )
        assert res4["airgap_blocked"] is True
        assert res4["verdict"] == "BLOCKED_AIRGAP"
        assert res4["preview_sha256"] != res3["preview_sha256"]
        assert "airgap" in res4["hint"].lower()


def test_session_policy_is_monotonic_tighten_only() -> None:
    # Cannot clear inherited airgap or loosen deny -> allow
    eff = _bridge_util.resolve_effective_session_policy(
        {"airgap": True, "readonly": True, "approval_mode": "deny"},
        {"airgap": False, "readonly": False, "approval_mode": "allow"},
    )
    assert eff["airgap"] is True
    assert eff["readonly"] is True
    assert eff["approval_mode"] == "deny"
    assert eff["tightened"] is False

    # Can tighten allow -> ask and airgap=False -> True
    eff2 = _bridge_util.resolve_effective_session_policy(
        {"airgap": False, "readonly": False, "approval_mode": "allow"},
        {"airgap": True, "approval_mode": "ask"},
    )
    assert eff2["airgap"] is True
    assert eff2["readonly"] is True
    assert eff2["approval_mode"] == "ask"
    assert eff2["tightened"] is True


def test_error_remediation_hints_static_and_secret_free() -> None:
    assert "gemini.google.com" in _bridge_util.get_error_remediation_hint("AUTH_ERROR")
    assert "airgap" in _bridge_util.get_error_remediation_hint("AIRGAP_BLOCKED").lower()
    assert _bridge_util.get_error_remediation_hint("UNKNOWN_CODE_XYZ") == ""


def test_doctor_mcp_stdio_handshake_pass_and_timeout_cleanup() -> None:
    res = dx_ops._check_mcp_stdio_handshake(REPO_ROOT, timeout=5.0, max_tools=8)
    assert res["status"] == "PASS", res
    assert 1 <= int(res["data"]["tool_count"]) <= 8

    # Verify timeout cleans up hung child cleanly
    class _HungProc:
        def __init__(self) -> None:
            self.killed = False
            self.returncode = None

        def communicate(self, input: Any = None, timeout: Any = None):
            if not self.killed:
                raise subprocess.TimeoutExpired(cmd="mcp_server.py", timeout=1.0)
            return ("", "")

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        def poll(self):
            return self.returncode

        def wait(self, timeout: Any = None) -> int:
            return -9

    hung = _HungProc()
    with mock.patch.object(dx_ops.subprocess, "Popen", return_value=hung):
        to_res = dx_ops._check_mcp_stdio_handshake(REPO_ROOT, timeout=1.0)
    assert to_res["status"] == "FAIL"
    assert to_res["data"]["timed_out"] is True
    assert hung.killed is True


def test_classify_browser_relay_state_all_explicit_states() -> None:
    assert dx_ops.classify_browser_relay_state(None)["state"] == "unknown"
    assert dx_ops.classify_browser_relay_state({})["state"] == "unknown"
    assert dx_ops.classify_browser_relay_state({"cdp_reachable": True})["state"] == "ready"
    assert dx_ops.classify_browser_relay_state({"cdp_reachable": False})["state"] == "tab_unavailable"
    assert dx_ops.classify_browser_relay_state({"cdp_reachable": True}, pending_jobs=2)["state"] == "reply_pending"
    assert dx_ops.classify_browser_relay_state({"cdp_reachable": True}, surface_snapshot={"auth_error": "redirect"})["state"] == "signed_out"
    assert dx_ops.classify_browser_relay_state({"cdp_reachable": True}, surface_snapshot={"active_surface": "task"})["state"] == "wrong_surface"


def test_geminidock_win_fallback_selectors_and_third_party_notices() -> None:
    assert 'mat-icon[fonticon="stop"]' in gemini_dom_js._SHARED_STOP_CORE_JS
    assert '"thinking-block"' in gemini_dom_js._AGY_DOM_EXTRAS_JS
    assert '"thinking-block"' in web_relay._JS_THINKING_CORE
    assert "\\u53d1\\u8d77\\u65b0\\u5bf9\\u8bdd" in web_relay._JS_SNIPPETS["click_new_chat"]
    assert any("\u53d1\u8d77\u65b0\u5bf9\u8bdd" in s for s in relay_daemon.NEW_CHAT_SELECTORS)

    notices = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "mingzi206-gh/GemBridge" in notices
    assert "v0.8.0" in notices
    assert "zj895168-SHEEP/geminidock-win" in notices
    assert "de497b7290ec9b16a88e24546809a3f2e0d5ee80" in notices
    assert "Permission is hereby granted, free of charge" in notices
