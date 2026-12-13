"""The real hook must leave native source and permissions to the caller."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import guard_ops

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "plugins/agy-gemini-bridge/scripts/agy_guard.py"


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    home, bridge, telemetry = (tmp_path / name for name in ("home", "bridge", "telemetry"))
    cfg = home / ".config/agy-gemini-bridge/guard.json"
    cfg.parent.mkdir(parents=True)
    bridge.mkdir()
    telemetry.mkdir()
    for key in list(os.environ):
        if key.startswith(("AGY_", "ANTIGRAVITY_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(bridge))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(telemetry))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "enforce")

    def events():
        funnel = telemetry / "guard_funnel.jsonl"
        return list(map(json.loads, funnel.read_text().splitlines())) if funnel.exists() else []

    # Avoid the explicit /tmp/pytest-* scratch-file whitelist in the real CLI.
    with tempfile.TemporaryDirectory(dir=ROOT, prefix=".read-contract-") as repo:
        yield Path(repo), cfg, bridge, events


def _hook(platform, event, payload):
    res = subprocess.run(
        [sys.executable, "-B", str(HOOK), "--platform", platform, "--event", event],
        input=json.dumps(payload), text=True, check=True, capture_output=True, timeout=5,
    )
    assert not res.stderr
    assert not (Path.home() / ".cache/agy-guard/guard_errors.log").exists()
    return json.loads(res.stdout)


def test_cli_defaults_and_legacy_profile_do_not_dispatch_or_substitute(sandbox):
    repo, cfg, _, events = sandbox
    status = guard_ops.guard_status()
    assert status["zero_step_read_guard"] is False
    assert status["wave10_holdout_pct"] == 0
    assert status["native_read_policy"] == "verbatim"
    target = repo / "module.py"
    source = "def exact_anchor(): return 'verbatim'\n" * 1200
    target.write_text(source)
    for legacy, intent in ((False, ""), (True, "edit"), (True, "explore")):
        cfg.write_text(json.dumps({"zero_step_read_guard": legacy, "warn_once_deny": True, "autopilot": False}))
        payload = {
            "conversationId": f"test-{intent}", "cwd": str(repo),
            "toolCall": {"id": "a", "name": "read_file", "args": {"Path": str(target), "intent": intent}},
        }
        before = _hook("agy", "PreToolUse", payload)
        assert before["decision"] == "allow"
        assert "overwrite" not in before and "reason" not in before
        assert "read_slices" in json.dumps(before)
        assert _hook("agy", "PostToolUse", {**payload, "toolResponse": {"output": source}}) == {}
    assert not any(e["event"] in {"deny", "bridge_result_consumed", "zero_step_read_overwritten"} for e in events())
    assert len([e for e in events() if e["event"] == "read_observed"]) == 3
    assert not any(e.get("source") == "pre_read_cold_web" for e in events())
    assert "exact_anchor" not in json.dumps(events())


def test_native_permissions_are_not_granted_and_m1_redirect_remains(sandbox):
    repo, cfg, _, _ = sandbox
    cfg.write_text(json.dumps({"zero_step_read_guard": True, "m1_readonly_redirect": True}))
    target = repo / "bundle.min.js"
    target.write_text("x" * 131072)
    req = {"session_id": "cc", "cwd": str(repo), "tool_name": "Read", "tool_input": {"file_path": str(target)}}
    before = _hook("claude", "PreToolUse", req)
    assert "quick_outline" in before["hookSpecificOutput"]["additionalContext"]
    assert "permissionDecision" not in before["hookSpecificOutput"]
    assert _hook("claude", "PostToolUse", {**req, "tool_response": {"isError": True}}) == {}
    assert _hook("claude", "PreToolUse", {**req, "tool_input": {"file_path": "../not-in-project.txt"}}) == {}
    m1 = {
        "conversationId": "parent", "cwd": str(repo),
        "toolCall": {"name": "swarm", "id": "m1",
                     "args": {"action": "add", "name": "planner-arch", "brief": "Analyze architecture of foo.py"}},
    }
    assert _hook("agy", "PreToolUse", m1)["decision"] == "deny"


def test_only_proven_archive_delivery_and_versioned_reads_are_credited(sandbox):
    repo, _, root, events = sandbox
    target = root / "03_ARCHIVE/t1/t1.result.md"
    target.parent.mkdir(parents=True)
    target.write_text("# Result: t1\nAn actual result.\n")
    ids = {"trace_id": "trace-1", "attempt_id": "attempt-1"}
    req = {
        "conversationId": "c", "cwd": str(repo), **ids,
        "toolCall": {"id": "archive", "name": "read_file", "args": {"Path": str(target)}},
    }
    assert _hook("agy", "PreToolUse", req) == {"decision": "allow"}
    for result in (
        {}, {"status": "failed", "output": "unavailable"}, {"isError": True, "output": "denied"},
        {"stderr": "not permitted"}, {"message": "not delivered"}, {"output": "Permission denied"},
        {"success": False, "text": "unavailable"}, {"status": "queued", "text": "waiting"},
    ):
        assert _hook("agy", "PostToolUse", {**req, "toolResponse": result}) == {}
    assert not any(e["event"] == "bridge_result_consumed" for e in events())
    for result in ({"file": {"content": target.read_text()}}, {"output": target.read_text()}):
        assert _hook("agy", "PostToolUse", {**req, "toolResponse": result}) == {}
        delivered = [e for e in events() if e["event"] == "bridge_result_consumed"]
        assert len(delivered) == 1
    for key, value in {**ids, "task_id": "t1", "read_range": "full", "source_kind": "archive_read"}.items():
        assert delivered[0][key] == value
    assert delivered[0]["artifact_content_sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()

    # Lazy agy-fast: one bounded slice, not a full reread of the module.
    path = repo / "demo.py"
    path.write_text("pass\n" * 200)
    lazy = {
        "conversationId": "c", "cwd": str(repo), **ids, "task_id": "t1",
        "toolCall": {"id": "slice", "name": "call_mcp_tool", "args": {
            "ToolName": "fast_read_slices",
            "Arguments": json.dumps({"slices": [{"path": str(path), "ranges": [[30, 39]]}]}),
        }},
        "toolResponse": {"output": "pass\n" * 10},
    }
    assert _hook("agy", "PostToolUse", lazy) == {}
    observed = [e for e in events() if e["event"] == "read_observed"]
    assert len(observed) == 1
    assert observed[0]["read_range"] == {"start_line": 30, "end_line": 39}
    assert observed[0]["total_lines"] == 200 and observed[0]["raw_bytes"] == 50
    assert observed[0]["file_hash"] == hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:12]
    assert observed[0]["artifact_content_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert all(observed[0][k] == val for k, val in ids.items())
