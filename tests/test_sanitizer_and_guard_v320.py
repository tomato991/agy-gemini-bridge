#!/usr/bin/env python3
"""Behavior-only unit tests for agy-gemini-bridge v3.2.0 sanitizer, auto-bundle, guard, and lint."""

from __future__ import annotations

import ast
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for _p in (str(REPO_ROOT), str(GUARD_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import agy_guard  # noqa: E402
import bridge  # noqa: E402
import bridge_lint  # noqa: E402
import sanitizer  # noqa: E402


class _FakeLocalLLMServer:
    """Minimal loopback OpenAI-compatible HTTP server for end-to-end auto-bundle hop tests."""

    def __init__(self, responses: List[str]) -> None:
        self.responses = list(responses)
        self.requests: List[Dict[str, Any]] = []
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                payload = json.loads(raw)
                parent.requests.append(payload)
                idx = min(len(parent.requests) - 1, len(parent.responses) - 1)
                reply = parent.responses[idx]
                body = json.dumps({"choices": [{"message": {"content": reply}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self._srv.server_port}/v1/chat/completions"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self) -> "_FakeLocalLLMServer":
        self._thread.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._srv.shutdown()
        self._srv.server_close()


def test_compact_tool_stdout_preserves_small_and_diffs_and_compacts_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Verify AGY_USE_RTK and subprocess usage inside compact_tool_stdout are completely gone
    san_src = (REPO_ROOT / "sanitizer.py").read_text(encoding="utf-8")
    assert "AGY_USE_RTK" not in san_src
    san_tree = ast.parse(san_src)
    compact_fn = next(
        node for node in san_tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "compact_tool_stdout"
    )
    for node in ast.walk(compact_fn):
        if isinstance(node, ast.Name) and node.id == "subprocess":
            raise AssertionError("compact_tool_stdout must be pure Python with zero subprocess calls")

    small = "ok line 1\nok line 2\n"
    assert sanitizer.compact_tool_stdout(small, max_bytes=8192) == small

    huge_diff = "diff --git a/a.py b/a.py\n" + ("+added line\n" * 1200)
    assert sanitizer.compact_tool_stdout(huge_diff, is_diff=True, max_bytes=1024) == huge_diff
    # Diff header auto-detection even when is_diff=False
    assert sanitizer.compact_tool_stdout(huge_diff, is_diff=False, max_bytes=1024) == huge_diff
    patch_diff = "--- a/file.py\n+++ b/file.py\n@@ -1,3 +1,4 @@\n" + ("+x = 1\n" * 500)
    assert sanitizer.compact_tool_stdout(patch_diff, is_diff=False, max_bytes=512) == patch_diff

    # Valid JSON and JSONL pass through byte-identically even when > max_bytes
    big_json = json.dumps({"items": [{"id": i, "msg": "payload"} for i in range(400)]})
    assert len(big_json.encode("utf-8")) > 1024
    assert sanitizer.compact_tool_stdout(big_json, max_bytes=1024) == big_json

    big_jsonl = "\n".join(json.dumps({"seq": i, "status": "ok"}) for i in range(200)) + "\n"
    assert len(big_jsonl.encode("utf-8")) > 1024
    assert sanitizer.compact_tool_stdout(big_jsonl, max_bytes=1024) == big_jsonl

    log_lines = ["HEAD_START command=pytest", "HEAD_ENV python=3.8"]
    for i in range(250):
        log_lines.append(f"INFO progress step {i}: running checks")
    log_lines.extend([
        "Traceback (most recent call last):",
        "AssertionError: expected 200 got 500",
        "AssertionError: expected 200 got 500",
        "ERROR: worker timeout on shard 3",
        "FAILED tests/test_api.py::test_health",
    ])
    for i in range(120):
        log_lines.append(f"INFO cleanup step {i}")
    log_lines.extend(["TAIL_SUMMARY 1 failed, 99 passed", "TAIL_EXIT_CODE 1"])
    raw_log = "\n".join(log_lines) + "\n"

    compacted = sanitizer.compact_tool_stdout(raw_log, max_bytes=2048)
    assert len(compacted.encode("utf-8")) <= 2048
    assert "HEAD_START" in compacted
    assert "TAIL_EXIT_CODE 1" in compacted
    assert "FAILED tests/test_api.py::test_health" in compacted
    assert "AssertionError: expected 200 got 500" in compacted
    assert compacted.count("AssertionError: expected 200 got 500") == 1
    assert "[compacted " in compacted

    # Setting AGY_USE_RTK=1 has zero effect; output remains pure-Python and deterministic
    monkeypatch.setenv("AGY_USE_RTK", "1")
    assert sanitizer.compact_tool_stdout(raw_log, max_bytes=2048) == compacted


def test_compact_tool_stdout_50kb_pytest_cargo_tsc_ansi_property() -> None:
    # 50KB+ pytest log with PASSED boilerplate + ANSI codes
    pytest_lines = ["=== pytest session starts ===", "platform linux -- Python 3.8"]
    for i in range(750):
        pytest_lines.append(f"\x1b[32mtests/test_unit_{i}.py::test_case_{i} PASSED [{(i % 99) + 1}%]\x1b[0m")
    pytest_lines.extend([
        "src/engine.py:142: in compute_step",
        "FAILED tests/test_engine.py::test_invariant",
        "    assert result == expected",
        "AssertionError: drift exceeded 0.20m",
        "    detail line after failure",
    ])
    for i in range(250):
        pytest_lines.append(f"tests/test_tail_{i}.py::test_ok PASSED")
    pytest_lines.append("=== 1 failed, 1000 passed in 4.20s ===")
    pytest_blob = "\n".join(pytest_lines) + "\n"
    assert len(pytest_blob.encode("utf-8")) >= 50_000
    pytest_out = sanitizer.compact_tool_stdout(pytest_blob, max_bytes=8192)
    assert len(pytest_out.encode("utf-8")) <= 8192
    assert len(pytest_out.encode("utf-8")) <= len(pytest_blob.encode("utf-8")) * 0.30
    assert "\x1b[" not in pytest_out
    for needle in (
        "FAILED tests/test_engine.py::test_invariant",
        "AssertionError: drift exceeded 0.20m",
        "src/engine.py:142: in compute_step",
        "=== 1 failed, 1000 passed in 4.20s ===",
    ):
        assert needle in pytest_out

    # 50KB+ cargo build log with Downloading/Compiling boilerplate + CR overwrites + error[E0308]
    cargo_lines = ["cargo build --workspace --release"]
    for i in range(850):
        cargo_lines.append(
            f"Downloading crate_{i} 10%\rDownloading crate_{i} 100%\n"
            f"\x1b[1;32m   Compiling\x1b[0m crate_mod_{i} v0.1.{i % 10} (/workspace/crates/mod_{i})"
        )
    cargo_lines.extend([
        "  --> crates/core/src/solver.rs:88:12",
        "error[E0308]: mismatched types",
        "   | expected `f64`, found `i32`",
        "   | note: return type mismatch",
    ])
    for i in range(200):
        cargo_lines.append(f"   Compiling tail_crate_{i} v0.2.0")
    cargo_lines.append("error: could not compile `core` (lib) due to 1 previous error")
    cargo_blob = "\n".join(cargo_lines) + "\n"
    assert len(cargo_blob.encode("utf-8")) >= 50_000
    cargo_out = sanitizer.compact_tool_stdout(cargo_blob, max_bytes=8192)
    assert len(cargo_out.encode("utf-8")) <= 8192
    assert len(cargo_out.encode("utf-8")) <= len(cargo_blob.encode("utf-8")) * 0.30
    assert "\r" not in cargo_out
    assert "\x1b[" not in cargo_out
    assert "error[E0308]: mismatched types" in cargo_out
    assert "expected `f64`, found `i32`" in cargo_out
    assert "error: could not compile `core`" in cargo_out

    # 50KB+ tsc log with progress dots + error TS2322
    tsc_lines = ["npx tsc --noEmit"]
    for i in range(1300):
        tsc_lines.append(f"Building project unit_{i} ..........\n....")
    tsc_lines.extend([
        "src/ui/panel.tsx:45:9 - error TS2322: Type 'number' is not assignable to type 'string'.",
        "45         label: count,",
        "           ~~~~~",
    ])
    tsc_lines.append("Found 1 error in src/ui/panel.tsx:45")
    tsc_blob = "\n".join(tsc_lines) + "\n"
    assert len(tsc_blob.encode("utf-8")) >= 50_000
    tsc_out = sanitizer.compact_tool_stdout(tsc_blob, max_bytes=8192)
    assert len(tsc_out.encode("utf-8")) <= 8192
    assert len(tsc_out.encode("utf-8")) <= len(tsc_blob.encode("utf-8")) * 0.30
    assert "error TS2322: Type 'number' is not assignable to type 'string'." in tsc_out
    assert "Found 1 error in src/ui/panel.tsx:45" in tsc_out


def test_bridge_extra_context_compacts_oversized_log_but_keeps_diff(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "bridge_work"
    assert bridge.main(["init", "--bridge-root", str(root), "--no-sync"]) == 0
    capsys.readouterr()

    log_file = tmp_path / "ci_run.log"
    log_body = (
        "START_CI_JOB\n"
        + ("INFO compiling unit\n" * 600)
        + "FAILED test_core::test_timeout\n"
        + ("INFO teardown\n" * 100)
        + "END_CI_JOB\n"
    )
    log_file.write_text(log_body, encoding="utf-8")

    rc = bridge.main([
        "pack",
        "--bridge-root", str(root),
        "--no-sync",
        "--synthetic",
        "--type", "blind-audit",
        "--title", "CI log audit",
        "--extra-context", str(log_file),
        "--instructions", "Diagnose failure.",
    ])
    assert rc == 0
    pack_out = json.loads(capsys.readouterr().out)
    extra_slot = (root / "06_GEM_SLOTS" / "05_CONTEXT_EXTRA.txt").read_text(encoding="utf-8")
    assert len(extra_slot.encode("utf-8")) <= 8192
    assert "START_CI_JOB" in extra_slot
    assert "FAILED test_core::test_timeout" in extra_slot
    assert "END_CI_JOB" in extra_slot
    assert pack_out["extra_context_bytes"] <= 8192


def test_extract_and_resolve_need_files_safe_policy_and_secrets(tmp_path: Path) -> None:
    md = (
        "Need more context before deciding.\n"
        'AGY_NEED_FILES: ["src/app.py", "src/util.py", "src/app.py"]\n'
    )
    assert bridge.extract_need_files_marker(md) == ["src/app.py", "src/util.py"]
    assert bridge.extract_need_files_marker("No markers here.") == []

    proj = tmp_path / "repo"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "app.py").write_text("def main():\n    return 1\n", encoding="utf-8")
    (proj / "src" / "util.py").write_text("def helper():\n    return 2\n", encoding="utf-8")
    (proj / ".env").write_text("API_KEY=secretvalue123456\n", encoding="utf-8")
    (proj / "bin.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x01")
    (proj / "blob.txt").write_bytes(b"abc\x00\xff\xfe")
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    symlink_p = proj / "src" / "link.py"
    symlink_p.symlink_to(outside)

    accepted, rejected = bridge.resolve_need_files_safe(
        ["src/app.py", "../outside.txt", "/etc/passwd", ".env", "bin.png", "blob.txt", "src/link.py"],
        proj,
    )
    assert [p.name for p in accepted] == ["app.py"]
    reasons = {r["path"]: r["reason"] for r in rejected}
    assert reasons["../outside.txt"] == "path_traversal_or_absolute"
    assert reasons["/etc/passwd"] == "path_traversal_or_absolute"
    assert ".env" in reasons
    assert reasons["bin.png"] == "binary_extension:.png"
    assert reasons["blob.txt"] == "binary_content"
    assert reasons["src/link.py"] == "symlink_blocked"

    # Size limit check
    (proj / "src" / "big.txt").write_text("X" * 2048, encoding="utf-8")
    acc_sz, rej_sz = bridge.resolve_need_files_safe(
        ["src/app.py", "src/big.txt"], proj, max_total_bytes=512
    )
    assert [p.name for p in acc_sz] == ["app.py"]
    assert rej_sz == [{"path": "src/big.txt", "reason": "size_limit_exceeded"}]

    # .agy-bridge-policy.toml airgap blocks all
    (proj / ".agy-bridge-policy.toml").write_text('tier = "airgap"\n', encoding="utf-8")
    acc_ag, rej_ag = bridge.resolve_need_files_safe(["src/app.py"], proj)
    assert acc_ag == []
    assert rej_ag == [{"path": "src/app.py", "reason": "policy_airgap_blocked"}]


def test_auto_file_bundle_opt_in_max_one_hop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = tmp_path / "proj"
    (proj / "src").mkdir(parents=True)
    (proj / "src" / "target.py").write_text("def calc():\n    return 42\n", encoding="utf-8")
    (proj / "src" / "second.py").write_text("def second():\n    return 99\n", encoding="utf-8")
    root = tmp_path / "bridge_work"

    # Disabled by default -> no follow-up hop
    monkeypatch.delenv("AGY_ENABLE_AUTO_FILE_BUNDLE", raising=False)
    with _FakeLocalLLMServer(['AGY_NEED_FILES: ["src/target.py"]']) as srv:
        rc = bridge.main([
            "run",
            "--bridge-root", str(root),
            "--no-sync",
            "--no-cache",
            "--synthetic",
            "--mode", "local-llm",
            "--llm-url", srv.url,
            "--project", str(proj),
            "--instructions", "Inspect calc.",
        ])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert len(srv.requests) == 1
        assert "auto_file_bundle_hop" not in out

    # Opt-in enabled -> max 1 follow-up hop even if 2nd response emits AGY_NEED_FILES again
    monkeypatch.setenv("AGY_ENABLE_AUTO_FILE_BUNDLE", "1")
    with _FakeLocalLLMServer([
        'Need file.\nAGY_NEED_FILES: ["src/target.py"]',
        'Final answer: 42.\nAGY_NEED_FILES: ["src/second.py"]',
    ]) as srv:
        rc2 = bridge.main([
            "run",
            "--bridge-root", str(root),
            "--no-sync",
            "--no-cache",
            "--synthetic",
            "--mode", "local-llm",
            "--llm-url", srv.url,
            "--project", str(proj),
            "--instructions", "Inspect calc with auto-bundle.",
        ])
        assert rc2 == 0
        out2 = json.loads(capsys.readouterr().out)
        assert len(srv.requests) == 2
        assert out2["auto_file_bundle_hop"] == 1
        assert out2["auto_bundled_files"] == ["src/target.py"]
        assert "def calc()" in srv.requests[1]["messages"][-1]["content"]
        assert "Final answer: 42." in out2["result_md"]


def test_agy_guard_visual_artifact_intent_drift_hint_and_lazy_regex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert agy_guard.GUARD_VERSION == "3.2.0"
    assert agy_guard.POLICY_VERSION == "3.2.0-autopilot"
    assert bridge.BRIDGE_VERSION == "3.2.0"
    assert "v3.2.0" in bridge.PROTOCOL_MD
    assert len(agy_guard.REMINDER_DRIFT_HINT) <= 180

    # Verify zero module-level eager re.compile calls in agy_guard.py
    guard_src = (GUARD_DIR / "agy_guard.py").read_text(encoding="utf-8")
    tree = ast.parse(guard_src)
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            func = node.value.func
            if isinstance(func, ast.Attribute) and func.attr == "compile":
                raise AssertionError("Eager module-level re.compile forbidden in agy_guard.py")

    # Visual artifact routing to design-canvas (English + CJK via escapes)
    assert agy_guard.detect_visual_artifact_intent("Draw an SVG architecture diagram of the relay") == "design-canvas"
    assert agy_guard.detect_visual_artifact_intent("Generate a system illustration for onboarding") == "design-canvas"
    assert agy_guard.detect_visual_artifact_intent("\u753b\u4e00\u5f20\u67b6\u6784\u56fe\u5c55\u793a\u6570\u636e\u6d41") == "design-canvas"
    assert agy_guard.detect_visual_artifact_intent("Do not draw a diagram") is None
    assert agy_guard.detect_visual_artifact_intent("Fix typo in diagram.svg") is None

    intent = agy_guard.classify_prompt_intent("Create an SVG architecture diagram of our MCP server", everyday=True)
    assert intent["would_nudge"] is True
    assert intent["task_type"] == "design-canvas"
    assert "design-canvas" in intent["rendered_nudge"]

    # Long session (>6 turns) emits compact REMINDER_DRIFT_HINT
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(tmp_path / "guard_cache"))
    for turn in range(1, 7):
        res = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {"conversation_id": "conv_drift_v320", "prompt": f"Check line {turn} status"},
        )
        msg = json.dumps(res)
        assert agy_guard.REMINDER_DRIFT_HINT not in msg, f"Unexpected drift hint on turn {turn}"

    res_7 = agy_guard.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversation_id": "conv_drift_v320", "prompt": "Check line 7 status"},
    )
    assert agy_guard.REMINDER_DRIFT_HINT in json.dumps(res_7)


def test_bridge_lint_v320_ssot_tool_cap_and_lockstep(tmp_path: Path) -> None:
    rep_live = bridge_lint.run_lint(REPO_ROOT, check_version_lockstep=False)
    assert rep_live["ok"] is True
    assert rep_live["summary"]["total_checks"] == 9
    by_name = {c["name"]: c for c in rep_live["checks"]}
    assert by_name["single_extract_js_ssot"]["ok"] is True
    assert by_name["mcp_tool_cap_yagni"]["ok"] is True
    assert by_name["mcp_tool_cap_yagni"]["details"]["tool_count"] <= 8
    assert by_name["public_repo_hygiene"]["details"]["cjk_hits"] == 0
    assert by_name["public_repo_hygiene"]["details"]["emoji_hits"] == 0
    assert by_name["public_repo_hygiene"]["details"]["host_hits"] == 0

    # Verify new lint checks catch violations in isolated fixture repos
    repo = tmp_path / "lint_repo"
    (repo / "plugins/agy-gemini-bridge/rules").mkdir(parents=True)
    (repo / "plugins/agy-gemini-bridge/skills/bridge").mkdir(parents=True)
    (repo / "plugins/agy-gemini-bridge/scripts").mkdir(parents=True)
    (repo / "skills/agy-gemini-bridge").mkdir(parents=True)
    (repo / "assets").mkdir(parents=True)

    (repo / "plugins/agy-gemini-bridge/rules/AGENTS.md").write_text("# Rules (v3.2.0)\n", encoding="utf-8")
    (repo / "skills/agy-gemini-bridge/SKILL.md").write_text("# Skill (v3.2.0)\n", encoding="utf-8")
    (repo / "plugins/agy-gemini-bridge/skills/bridge/SKILL.md").write_text("# /bridge (v3.2.0)\n", encoding="utf-8")
    (repo / "plugins/agy-gemini-bridge/scripts/mcp_shim.py").write_text("import json\n", encoding="utf-8")
    (repo / "plugins/agy-gemini-bridge/scripts/agy_guard.py").write_text('GUARD_VERSION = "3.2.0"\n', encoding="utf-8")
    (repo / "plugins/agy-gemini-bridge/scripts/mcp_server.py").write_text(
        'SERVER_VERSION = "3.2.0"\nTOOL_DEFINITIONS = [{"name": "run"}]\n', encoding="utf-8"
    )
    (repo / "plugins/agy-gemini-bridge/plugin.json").write_text(
        json.dumps({"name": "b", "displayName": "B", "version": "3.2.0", "description": "d", "logo": "a.svg", "suggestedPrompts": ["x"]}),
        encoding="utf-8",
    )
    (repo / "plugins/agy-gemini-bridge/mcp_config.json").write_text(
        json.dumps({"mcpServers": {"bridge": {"command": "python3", "args": ["s.py"]}}}), encoding="utf-8"
    )
    (repo / "plugins/agy-gemini-bridge/hooks.json").write_text(
        json.dumps({"agy-gemini-bridge-guard": {k: [{"type": "command", "command": "true"}] for k in ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop")}}),
        encoding="utf-8",
    )
    for mod, const in (
        ("bridge.py", "BRIDGE_VERSION"),
        ("autopilot.py", "AUTOPILOT_VERSION"),
        ("guard_ops.py", "GUARD_OPS_VERSION"),
        ("dx_ops.py", "DX_OPS_VERSION"),
        ("relay_daemon.py", "DAEMON_VERSION"),
    ):
        (repo / mod).write_text(f'{const} = "3.2.0"\n', encoding="utf-8")
    (repo / "web_relay.py").write_text('EXTRACT_RESPONSE_MARKDOWN_JS = "() => 1"\n', encoding="utf-8")
    (repo / "gemini_dom_js.py").write_text('COMPOSER_CONTROLS_JS = "() => 1"\n', encoding="utf-8")
    (repo / "pool_router.py").write_text("import json\n", encoding="utf-8")
    (repo / "patch_factory.py").write_text("def load_repo_policy(): return '.agy-bridge-policy.toml', 'airgap'\n", encoding="utf-8")
    (repo / "github_mcp.py").write_text("def gate(): return load_repo_policy() or '.agy-bridge-policy.toml' or 'airgap'\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text('[project]\nversion = "3.2.0"\n', encoding="utf-8")
    (repo / "README.md").write_text("release-v3.2.0\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text("## [3.2.0] - 2026-12-05\n", encoding="utf-8")
    for svg in ("architecture.svg", "parallel_streaming_flow.svg", "trigger_hybrid_guard.svg"):
        (repo / "assets" / svg).write_text("<svg><text>v3.2.0</text></svg>\n", encoding="utf-8")

    assert bridge_lint.run_lint(repo, check_version_lockstep=True)["ok"] is True

    # Violation 1: relay_daemon.py redefines EXTRACT_RESPONSE_MARKDOWN_JS
    bad_ssot = tmp_path / "bad_ssot"
    shutil.copytree(repo, bad_ssot)
    (bad_ssot / "relay_daemon.py").write_text(
        'DAEMON_VERSION = "3.2.0"\nEXTRACT_RESPONSE_MARKDOWN_JS = "dup"\n', encoding="utf-8"
    )
    rep_ssot = bridge_lint.run_lint(bad_ssot, check_version_lockstep=False)
    assert rep_ssot["ok"] is False
    assert any("single_extract_js_ssot" in f for f in rep_ssot["failures"])

    # Violation 2: >8 MCP tools or tool_lookup meta-tool bloat
    bad_cap = tmp_path / "bad_cap"
    shutil.copytree(repo, bad_cap)
    tools_9 = [{"name": f"t{i}"} for i in range(9)]
    (bad_cap / "plugins/agy-gemini-bridge/scripts/mcp_server.py").write_text(
        f'SERVER_VERSION = "3.2.0"\nTOOL_DEFINITIONS = {json.dumps(tools_9)}\n', encoding="utf-8"
    )
    rep_cap = bridge_lint.run_lint(bad_cap, check_version_lockstep=False)
    assert rep_cap["ok"] is False
    assert any("mcp_tool_cap_yagni" in f for f in rep_cap["failures"])

    bad_lookup = tmp_path / "bad_lookup"
    shutil.copytree(repo, bad_lookup)
    (bad_lookup / "plugins/agy-gemini-bridge/scripts/mcp_server.py").write_text(
        'SERVER_VERSION = "3.2.0"\nTOOL_DEFINITIONS = [{"name": "tool_lookup"}]\n', encoding="utf-8"
    )
    rep_lk = bridge_lint.run_lint(bad_lookup, check_version_lockstep=False)
    assert rep_lk["ok"] is False
    assert any("mcp_tool_cap_yagni" in f for f in rep_lk["failures"])

    # Violation 3: lockstep still at 3.1.0 fails 3.2.0 check
    bad_ver = tmp_path / "bad_ver"
    shutil.copytree(repo, bad_ver)
    (bad_ver / "pyproject.toml").write_text('[project]\nversion = "3.1.0"\n', encoding="utf-8")
    rep_v = bridge_lint.run_lint(bad_ver, check_version_lockstep=True)
    assert rep_v["ok"] is False
    assert any("version_lockstep" in f for f in rep_v["failures"])
