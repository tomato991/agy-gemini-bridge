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

    with mock.patch.object(bridge, "_execute_fast_run_spec", side_effect=AssertionError("preview must not dispatch")):
        rc1 = bridge.main([
            "run", "--preview", "--project", str(proj),
            "--files", "app.py", ".env", "../outside.txt",
            "--model", "4 Hydrogen",
            "Audit app",
        ])
        assert rc1 == 0
        out1 = capsys.readouterr().out
        assert "Informational Preview (PREVIEW_OK)" in out1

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
        assert res1["informational_only"] is True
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

        # Adding repo airgap policy MUST flip airgap_blocked=True and block non-loopback local-llm too
        (proj / ".agy-bridge-policy.toml").write_text("airgap = true\n", encoding="utf-8")
        res4 = bridge._build_run_preview_receipt(
            instructions="Audit app",
            project=str(proj),
            files=["app.py"],
            include_diff=False,
            mode="local-llm",
            llm_url="https://remote.example.com/v1/chat/completions",
            model="4 Neon",
            thinking="XHigh",
            task_type="research",
        )
        assert res4["airgap_blocked"] is True
        assert res4["verdict"] == "BLOCKED_AIRGAP"
        assert res4["preview_sha256"] != res3["preview_sha256"]

        # Loopback local-llm IS permitted under airgap=true
        res5 = bridge._build_run_preview_receipt(
            instructions="Audit app",
            project=str(proj),
            files=["app.py"],
            include_diff=False,
            mode="local-llm",
            llm_url="http://127.0.0.1:9999/v1/chat/completions",
            model="local",
            thinking="High",
            task_type="research",
        )
        assert res5["airgap_blocked"] is False

        # Invalid/corrupt policy file MUST fail closed (airgap=True)
        (proj / ".agy-bridge-policy.toml").write_text("airgap = maybe_invalid\n", encoding="utf-8")
        res6 = bridge._build_run_preview_receipt(
            instructions="Audit app",
            project=str(proj),
            files=["app.py"],
            include_diff=False,
            mode="auto",
            model="4 Neon",
            thinking="XHigh",
            task_type="research",
        )
        assert res6["airgap_blocked"] is True
        assert res6["policy_error"] == "invalid_airgap_value"


def test_run_preview_diff_excludes_sensitive_files(tmp_path: Path) -> None:
    proj = tmp_path / "git_repo"
    proj.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(proj), check=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(proj), check=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(proj), check=True)
    (proj / "app.py").write_text("x = 1\n", encoding="utf-8")
    (proj / ".env").write_text("SECRET=old\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py", ".env"], cwd=str(proj), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(proj), check=True)
    (proj / "app.py").write_text("x = 2\n", encoding="utf-8")
    (proj / ".env").write_text("SECRET=new_secret_value\n", encoding="utf-8")

    res = bridge._build_run_preview_receipt(
        instructions="Review diff",
        project=str(proj),
        files=None,
        include_diff=True,
        mode="auto",
        model="4 Hydrogen",
        thinking="High",
        task_type="research",
    )
    assert res["diff_bytes"] > 0
    assert any(e["path"] == ".env" and e["reason"].startswith("diff_") for e in res["excluded_files"])


def test_session_policy_is_monotonic_tighten_only() -> None:
    eff = _bridge_util.resolve_effective_session_policy(
        {"airgap": True, "readonly": True, "approval_mode": "deny"},
        {"airgap": False, "readonly": False, "approval_mode": "allow"},
    )
    assert eff["airgap"] is True
    assert eff["readonly"] is True
    assert eff["approval_mode"] == "deny"
    assert eff["tightened"] is False

    eff2 = _bridge_util.resolve_effective_session_policy(
        {"airgap": False, "readonly": False, "approval_mode": "allow"},
        {"airgap": True, "approval_mode": "ask"},
    )
    assert eff2["airgap"] is True
    assert eff2["readonly"] is False
    assert eff2["approval_mode"] == "ask"
    assert eff2["tightened"] is True

    with pytest.raises(ValueError):
        _bridge_util.resolve_effective_session_policy({"airgap": "false"})  # type: ignore[dict-item]


def test_error_remediation_hints_static_and_secret_free() -> None:
    assert "gemini.google.com" in _bridge_util.get_error_remediation_hint("AUTH_ERROR")
    airgap_hint = _bridge_util.get_error_remediation_hint("AIRGAP_BLOCKED").lower()
    assert "airgap" in airgap_hint and "remove airgap" not in airgap_hint
    assert _bridge_util.get_error_remediation_hint("UNKNOWN_CODE_XYZ") == ""


def test_doctor_mcp_stdio_handshake_pass_and_negative_controls() -> None:
    res = dx_ops._check_mcp_stdio_handshake(REPO_ROOT, timeout=5.0, max_tools=8)
    assert res["status"] == "PASS", res
    assert 1 <= int(res["data"]["tool_count"]) <= 8

    # 1) Hung process -> timeout + kill
    class _FakeProc:
        def __init__(self, stdout: str = "", rc: int = 0, hang: bool = False) -> None:
            self.killed = False
            self.returncode = None if hang else rc
            self._stdout = stdout
            self._hang = hang

        def communicate(self, input: Any = None, timeout: Any = None):
            if self._hang and not self.killed:
                raise subprocess.TimeoutExpired(cmd="mcp_server.py", timeout=1.0)
            return (self._stdout, "")

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

        def poll(self):
            return self.returncode

        def wait(self, timeout: Any = None) -> int:
            return int(self.returncode or 0)

    hung = _FakeProc(hang=True)
    with mock.patch.object(dx_ops.subprocess, "Popen", return_value=hung):
        to_res = dx_ops._check_mcp_stdio_handshake(REPO_ROOT, timeout=1.0)
    assert to_res["status"] == "FAIL" and to_res["data"]["timed_out"] is True and hung.killed is True

    # 2) Nonzero exit code -> FAIL even with valid stdout
    init_ok = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "x"}}})
    tools_ok = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "run"}]}})
    with mock.patch.object(dx_ops.subprocess, "Popen", return_value=_FakeProc(stdout=f"{init_ok}\n{tools_ok}\n", rc=1)):
        nz_res = dx_ops._check_mcp_stdio_handshake(REPO_ROOT, timeout=2.0)
    assert nz_res["status"] == "FAIL"

    # 3) Oversized tool list (9 > hard cap 8) -> FAIL even if caller passes max_tools=99
    too_many = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": f"t{i}"} for i in range(9)]}})
    with mock.patch.object(dx_ops.subprocess, "Popen", return_value=_FakeProc(stdout=f"{init_ok}\n{too_many}\n", rc=0)):
        ov_res = dx_ops._check_mcp_stdio_handshake(REPO_ROOT, timeout=2.0, max_tools=99)
    assert ov_res["status"] == "FAIL"

    # 4) Malformed tool entry -> FAIL
    bad_tool = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": ["not_a_dict"]}})
    with mock.patch.object(dx_ops.subprocess, "Popen", return_value=_FakeProc(stdout=f"{init_ok}\n{bad_tool}\n", rc=0)):
        bt_res = dx_ops._check_mcp_stdio_handshake(REPO_ROOT, timeout=2.0)
    assert bt_res["status"] == "FAIL"


def test_classify_browser_relay_state_all_explicit_states() -> None:
    assert dx_ops.classify_browser_relay_state(None)["state"] == "unknown"
    assert dx_ops.classify_browser_relay_state({})["state"] == "unknown"
    # Transport-only observation without surface_snapshot stays unknown with transport_reachable=True
    tr_only = dx_ops.classify_browser_relay_state({"cdp_reachable": True})
    assert tr_only["state"] == "unknown" and tr_only["transport_reachable"] is True
    # Observed Chat surface + reachable transport -> ready
    ready = dx_ops.classify_browser_relay_state({"cdp_reachable": True}, surface_snapshot={"active_surface": "chat"})
    assert ready["state"] == "ready" and ready["transport_reachable"] is True
    assert dx_ops.classify_browser_relay_state({"cdp_reachable": False})["state"] == "tab_unavailable"
    assert dx_ops.classify_browser_relay_state({"cdp_reachable": True}, pending_jobs=2)["state"] == "reply_pending"
    assert dx_ops.classify_browser_relay_state({"cdp_reachable": True}, surface_snapshot={"auth_error": "redirect"})["state"] == "signed_out"
    assert dx_ops.classify_browser_relay_state({"cdp_reachable": True}, surface_snapshot={"active_surface": "task"})["state"] == "wrong_surface"


def test_geminidock_win_fallback_selectors_and_third_party_notices() -> None:
    assert 'mat-icon[fonticon="stop"]' in gemini_dom_js._SHARED_STOP_CORE_JS
    assert '"thinking-block"' in gemini_dom_js._AGY_DOM_EXTRAS_JS
    assert '"thinking-block"' in web_relay._JS_THINKING_CORE
    assert "\\u53d1\\u8d77\\u65b0\\u5bf9\\u8bdd" in web_relay._JS_SNIPPETS["click_new_chat"]

    notices = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "mingzi206-gh/GemBridge" in notices
    assert "v0.8.0" in notices
    assert "zj895168-SHEEP/geminidock-win" in notices
    assert "de497b7290ec9b16a88e24546809a3f2e0d5ee80" in notices
    assert "Permission is hereby granted, free of charge" in notices
