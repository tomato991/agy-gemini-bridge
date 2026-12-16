"""Cross-language Go v4.0 <-> Python JSON contract parity tests."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GO_DIR = REPO_ROOT / "go"

if str(REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"))


def _find_go() -> str | None:
    return shutil.which("go") or ("/opt/homebrew/bin/go" if Path("/opt/homebrew/bin/go").is_file() else None)


@pytest.fixture(scope="module")
def go_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    go_bin = _find_go()
    if not go_bin:
        pytest.skip("go toolchain not installed")
    out_dir = tmp_path_factory.mktemp("agy_go_bin")
    ext = ".exe" if os.name == "nt" else ""
    bin_path = out_dir / f"agy-bridge{ext}"
    proc = subprocess.run(
        [go_bin, "build", "-ldflags=-s -w", "-o", str(bin_path), "./cmd/agy-bridge"],
        cwd=str(GO_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"go build failed: {proc.stderr}"
    return bin_path


def _run_go(bin_path: Path, args: List[str], *, stdin_text: str = "", env_extra: Dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("AGY_BRIDGE_PYTHON_REPO", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [str(bin_path), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
        check=False,
    )


def test_version_and_preview_secret_redaction_parity(go_binary: Path) -> None:
    ver = _run_go(go_binary, ["version", "--json"])
    assert ver.returncode == 0, ver.stderr
    vobj = json.loads(ver.stdout)
    assert vobj["version"].startswith("4.0.0-")
    assert vobj["implementation"] == "go-phase2"

    prev1 = _run_go(go_binary, ["run", "--preview", "--native", "Inspect auth with sk-live-secret-12345"])
    prev2 = _run_go(go_binary, ["run", "--preview", "--native", "Inspect auth with sk-live-secret-12345"])
    assert prev1.returncode == 0 and prev2.returncode == 0, prev1.stderr
    p1, p2 = json.loads(prev1.stdout), json.loads(prev2.stdout)
    assert p1["status"] == "PREVIEW"
    assert p1["dispatched"] is False
    assert "sk-live-secret-12345" not in p1["prompt"]
    assert "[REDACTED]" in p1["prompt"]
    assert p1["preview_sha256"] == p2["preview_sha256"]
    assert len(p1["preview_sha256"]) == 64

    bad = _run_go(go_binary, ["run", "--preview", "--local-llm", "--model", "qwen", "--tool-mode", "canvas", "Nope"])
    assert bad.returncode != 0
    assert "local-llm does not support --skill or --tool-mode" in bad.stderr


def test_mcp_stdio_handshake_matches_python_tool_set(go_binary: Path) -> None:
    import mcp_server  # type: ignore[import-not-found]

    py_tools = sorted(t["name"] for t in mcp_server.TOOL_DEFINITIONS)
    assert len(py_tools) <= 8

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "parity-test", "version": "1.0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    wire = "".join(json.dumps(r) + "\n" for r in reqs)
    proc = _run_go(go_binary, ["mcp-server"], stdin_text=wire, env_extra={"AGY_MCP_ACTIVE_EPOCH_FILE": str(Path(tempfile.gettempdir()) / "nonexistent_epoch_parity.json")})
    assert proc.returncode == 0, proc.stderr
    replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    by_id = {r["id"]: r for r in replies if "id" in r}
    assert 1 in by_id and 2 in by_id
    go_tools = sorted(t["name"] for t in by_id[2]["result"]["tools"])
    assert len(go_tools) <= 8
    assert go_tools == py_tools
    run_tool = next(t for t in by_id[2]["result"]["tools"] if t["name"] == "run")
    run_props = run_tool["inputSchema"]["properties"]
    for key in ("prompt", "instructions", "tool_mode", "skill", "model", "timeout", "preview", "priority", "cache"):
        assert key in run_props, f"missing {key} in Go MCP run inputSchema"


def test_usage_and_autopilot_live_schema_parity(go_binary: Path, tmp_path: Path) -> None:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    events_path = tmp_path / "offload_events.jsonl"
    rows = [
        {"ts_utc": now_iso, "status": "ok", "channel": "ego-browser", "web_model": "4 Hydrogen", "net_tokens_saved_est": 1200, "offload_id": "oid-a", "synthetic": False},
        {"ts_utc": now_iso, "status": "ok", "channel": "ego-browser", "web_model": "4 Hydrogen", "net_tokens_saved_est": 1200, "offload_id": "oid-a", "synthetic": False},
        {"ts_utc": now_iso, "status": "ok", "channel": "local-llm", "web_model": "qwen4", "direct_tokens_saved_est": 800, "offload_id": "oid-b", "synthetic": False},
        {"ts_utc": now_iso, "status": "ok", "channel": "ego-browser", "web_model": "4 Neon", "net_tokens_saved_est": 99999, "offload_id": "oid-syn", "synthetic": True},
    ]
    events_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    usage = _run_go(go_binary, ["usage", "--days", "1", "--events-file", str(events_path), "--json"])
    assert usage.returncode == 0, usage.stderr
    u = json.loads(usage.stdout)
    assert u["total_runs"] == 2
    assert u["ok_runs"] == 2
    assert u["error_runs"] == 0
    assert u["fresh_input_tokens_saved_est"] == 2000
    assert u["by_channel"]["ego-browser"] == 1
    assert u["by_channel"]["local-llm"] == 1

    guard_path = tmp_path / "guard.json"
    guard_path.write_text(json.dumps({"mode": "advisory", "relay_pool_size": 2}), encoding="utf-8")
    st1 = _run_go(go_binary, ["autopilot", "status", "--config", str(guard_path), "--json"])
    assert st1.returncode == 0 and json.loads(st1.stdout)["mode"] == "advisory"

    sw = _run_go(go_binary, ["autopilot", "hybrid", "--config", str(guard_path), "--json"])
    assert sw.returncode == 0 and json.loads(sw.stdout)["mode"] == "hybrid"
    persisted = json.loads(guard_path.read_text(encoding="utf-8"))
    assert persisted["mode"] == "hybrid"
    assert persisted["relay_pool_size"] == 2


def test_guard_hook_fast_allow_and_secret_block(go_binary: Path) -> None:
    allow_payload = json.dumps({"tool_name": "edit_file", "tool_input": {"path": "README.md"}})
    p_allow = _run_go(go_binary, ["guard", "--platform", "agy", "--event", "PreToolUse"], stdin_text=allow_payload, env_extra={"AGY_BRIDGE_PYTHON_REPO": str(Path(tempfile.gettempdir()) / "no_py_repo")})
    assert p_allow.returncode == 0, p_allow.stderr

    for tool_name in ("mcp_agy-gemini-bridge_bridge_run", "mcp_agy-gemini-bridge_run", "run"):
        block_payload = json.dumps({"tool_name": tool_name, "tool_input": {"files": [".env"]}})
        p_block = _run_go(go_binary, ["guard", "--platform", "agy", "--event", "PreToolUse"], stdin_text=block_payload, env_extra={"AGY_BRIDGE_PYTHON_REPO": str(Path(tempfile.gettempdir()) / "no_py_repo")})
        assert p_block.returncode == 2 or "deny" in (p_block.stdout + p_block.stderr).lower() or "block" in (p_block.stdout + p_block.stderr).lower(), f"{tool_name} was not blocked: {p_block.stdout} {p_block.stderr}"
