#!/usr/bin/env python3
"""Behavior and property tests for Wave 9 PR 9.1 (INV-W9-1, INV-W9-2, run_command auto-compact)."""

from __future__ import annotations

import base64
import http.server
import io
import json
import os
import random
import shlex
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
HOOKS_JSON_PATH = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "hooks.json"

for _p in (REPO_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import _bridge_util  # noqa: E402
import agy_guard  # noqa: E402
import autopilot  # noqa: E402
import mcp_server  # noqa: E402


class _Mock4BHandler(http.server.BaseHTTPRequestHandler):
    requests: List[Dict[str, Any]] = []
    delay_s: float = 0.0
    reply_text: str = "Root cause: AssertionError in tests/test_mod.py:42. Fix expected value."

    def log_message(self, *_args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else "{}"
        self.__class__.requests.append(json.loads(raw))
        if self.__class__.delay_s > 0:
            time.sleep(self.__class__.delay_s)
        body = json.dumps({"choices": [{"message": {"content": self.__class__.reply_text}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _UdsCaptureServer:
    def __init__(self, sock_path: Path, epoch_path: Path) -> None:
        self.sock_path = sock_path
        self.epoch_path = epoch_path
        self.frames: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._srv: Optional[socketserver.UnixStreamServer] = None
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "_UdsCaptureServer":
        if self.sock_path.exists():
            self.sock_path.unlink()
        parent = self

        class _Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                msg = _bridge_util.uds_read_frame(self.request)
                if isinstance(msg, dict):
                    with parent._lock:
                        parent.frames.append(msg)

        class _Srv(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self._srv = _Srv(str(self.sock_path), _Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        self.epoch_path.write_text(
            json.dumps({"epoch_id": "w9-ep-1", "sock_path": str(self.sock_path), "pid": os.getpid()}),
            encoding="utf-8",
        )
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def wait_for(self, count: int, timeout: float = 1.0) -> List[Dict[str, Any]]:
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            with self._lock:
                if len(self.frames) >= count:
                    return list(self.frames)
            time.sleep(0.01)
        with self._lock:
            return list(self.frames)


@pytest.fixture
def w9_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    home = tmp_path / "home"
    broot = tmp_path / "bridge_work"
    tdir = tmp_path / "telemetry"
    cdir = tmp_path / "cache"
    jdir = cdir / "jobs"
    rtdir = Path(tempfile.mkdtemp(prefix="agy_w9_rt_", dir="/tmp"))
    repo = tmp_path / "repo"
    for d in (home, broot, tdir, cdir, jdir, repo):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(cdir))
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_GUARD_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_BRIDGE_RUNTIME_DIR", str(rtdir))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_BRIDGE_AUTOPILOT", "1")
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.setenv("AGY_BRIDGE_MCP_SYNC_DIRECT", "0")
    monkeypatch.setenv("AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE", "1")
    monkeypatch.delenv("AGY_BRIDGE_ALLOW_LONG_SYNC", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_MAX_WAIT_S", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_MCP_WAIT_CAP_S", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_MAX_SYNC_WAIT_S", raising=False)
    try:
        yield {"home": home, "bridge_root": broot, "telemetry": tdir, "cache": cdir, "jobs": jdir, "rt": rtdir, "repo": repo}
    finally:
        import shutil
        shutil.rmtree(rtdir, ignore_errors=True)


def _run_guard_main(argv: List[str], payload: Dict[str, Any]) -> Dict[str, Any]:
    old_stdin, old_stdout = sys.stdin, sys.stdout
    sys.stdin = io.StringIO(json.dumps(payload))
    buf = io.StringIO()
    sys.stdout = buf
    try:
        rc = agy_guard.main(argv)
    finally:
        sys.stdin, sys.stdout = old_stdin, old_stdout
    assert rc == 0
    return json.loads(buf.getvalue())


def test_hooks_json_wave9_matchers_and_timeouts() -> None:
    raw = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    pre = raw["agy-gemini-bridge-guard"]["PreToolUse"]
    by_matcher = {e["matcher"]: e["hooks"][0]["timeout"] for e in pre}
    assert by_matcher["swarm|invoke_subagent|run_workflow"] == 8
    assert by_matcher["mcp_agy-gemini-bridge_bridge_run|mcp_agy-gemini-bridge_bridge_jobs|bridge_run|bridge_jobs"] == 3
    assert by_matcher["run_command"] == 3


def test_inv_w9_1_pretooluse_bridge_overwrites_property_fuzz(w9_env: Dict[str, Path]) -> None:
    rng = random.Random(9001)
    models = ["4 Neon", "gemini-4-neon", "4 Hydrogen", "4 Carbon", ""]
    thinkings = ["XHigh", "xhigh", "High", "Medium", "Low", ""]
    modes = ["auto", "browser-harness", "local-llm"]
    file_sets = ["", "a.py", "a.py,b.py", ["a.py", "b.py", "c.py"]]

    for i in range(60):
        m = rng.choice(models)
        th = rng.choice(thinkings)
        md = rng.choice(modes)
        fs = rng.choice(file_sets)
        diff = rng.choice([True, False])
        bg = rng.choice([None, False, True])
        raw_args: Dict[str, Any] = {"prompt": f"fuzz {i}", "model": m, "thinking": th, "mode": md, "diff": diff}
        if fs != "":
            raw_args["files"] = fs
        if bg is not None:
            raw_args["background"] = bg

        nf = len([x for x in fs.split(",") if x.strip()]) if isinstance(fs, str) else len(fs)
        expect_heavy = (("neon" in m.lower()) or (th.lower() == "xhigh") or (nf >= 2) or diff) and (md != "local-llm") and (bg is not True)

        tool_name = rng.choice(["mcp_agy-gemini-bridge_bridge_run", "bridge_run", "call_mcp_tool"])
        if tool_name == "call_mcp_tool":
            payload = {
                "cwd": str(w9_env["repo"]),
                "toolCall": {
                    "id": f"fuzz-run-{i}",
                    "name": "call_mcp_tool",
                    "args": {"ServerName": "agy-gemini-bridge", "ToolName": "bridge_run", "Arguments": raw_args},
                },
            }
        else:
            payload = {
                "cwd": str(w9_env["repo"]),
                "toolCall": {"id": f"fuzz-run-{i}", "name": tool_name, "args": raw_args},
            }

        res = _run_guard_main(["--platform", "agy", "--event", "PreToolUse"], payload)
        assert res["decision"] == "allow"
        if expect_heavy:
            if tool_name == "call_mcp_tool":
                assert res["overwrite"]["Arguments"]["background"] is True
            else:
                assert res["overwrite"]["background"] is True
        else:
            assert "overwrite" not in res

    # bridge_jobs(action="wait") clamping
    for raw_tmo, expect_clamp in [(None, True), ("", True), (240, True), (120.5, True), (120, False), (60, False), ("90", False)]:
        jargs: Dict[str, Any] = {"action": "wait", "job_id": "bg-1"}
        if raw_tmo is not None:
            jargs["timeout_seconds"] = raw_tmo
        res_j = _run_guard_main(
            ["--platform", "agy", "--event", "PreToolUse"],
            {"cwd": str(w9_env["repo"]), "toolCall": {"id": f"j-{raw_tmo}", "name": "mcp_agy-gemini-bridge_bridge_jobs", "args": jargs}},
        )
        if expect_clamp:
            assert res_j["overwrite"] == {"timeout_seconds": 120}
        else:
            assert res_j == {"decision": "allow"}


def test_inv_w9_1_mcp_server_sync_ceiling_and_wait_cap(
    w9_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # _cap_mcp_wait_seconds strictly <= 120.0 even with large AGY_BRIDGE_MAX_WAIT_S
    assert mcp_server._cap_mcp_wait_seconds(None) == 120.0
    assert mcp_server._cap_mcp_wait_seconds(240) == 120.0
    assert mcp_server._cap_mcp_wait_seconds(9999) == 120.0
    assert mcp_server._cap_mcp_wait_seconds(45) == 45.0
    assert mcp_server._cap_mcp_wait_seconds(0.0) == 0.0
    monkeypatch.setenv("AGY_BRIDGE_MAX_WAIT_S", "500")
    assert mcp_server._cap_mcp_wait_seconds(300) == 120.0
    monkeypatch.setenv("AGY_BRIDGE_MAX_WAIT_S", "45")
    assert mcp_server._cap_mcp_wait_seconds(120) == 45.0
    monkeypatch.delenv("AGY_BRIDGE_MAX_WAIT_S", raising=False)

    # Heavy requests auto-promote immediately even with background=False
    spawn_calls: List[Dict[str, Any]] = []

    def _fake_spawn(**kw: Any) -> Dict[str, Any]:
        spawn_calls.append(kw)
        return {"dispatched": True, "job_id": f"bg-w9-{len(spawn_calls)}"}

    wait_calls: List[float] = []

    def _fake_wait(jid: str, timeout_s: float = 120.0, **_kw: Any) -> Dict[str, Any]:
        wait_calls.append(float(timeout_s))
        return {"ok": False, "timed_out": True, "job_id": jid, "status": "running"}

    with mock.patch.object(autopilot, "spawn_background_job", side_effect=_fake_spawn), mock.patch.object(
        autopilot, "wait_job", side_effect=_fake_wait
    ):
        for heavy_args in (
            {"prompt": "Heavy neon", "model": "4 Neon", "thinking": "High", "background": False},
            {"prompt": "Heavy xhigh", "model": "4 Hydrogen", "thinking": "XHigh", "background": False},
            {"prompt": "Heavy files", "model": "4 Hydrogen", "thinking": "High", "files": "a.py,b.py", "background": False},
            {"prompt": "Heavy diff", "model": "4 Hydrogen", "thinking": "High", "diff": True, "background": False},
        ):
            txt, is_err = mcp_server._handle_run_tool(heavy_args)
            assert is_err is False
            data = json.loads(txt)
            assert data["status"] == "running_async"
            assert data["job_id"].startswith("bg-w9-")
            assert "timeout_seconds=120" in data["hint"]
            assert "elapsed_s" in data
        assert wait_calls == []

        # Non-heavy foreground respects AGY_BRIDGE_MAX_SYNC_WAIT_S ceiling
        monkeypatch.setenv("AGY_BRIDGE_MAX_SYNC_WAIT_S", "0.25")
        txt_l, err_l = mcp_server._handle_run_tool(
            {"prompt": "Light sync", "model": "4 Hydrogen", "thinking": "High", "timeout_seconds": 300}
        )
        assert err_l is False
        assert json.loads(txt_l)["status"] == "running_async"
        assert len(wait_calls) == 1
        assert wait_calls[0] == pytest.approx(0.25)

        # AGY_BRIDGE_ALLOW_LONG_SYNC=1 restores legacy promoted_to_async override
        wait_calls.clear()
        monkeypatch.setenv("AGY_BRIDGE_ALLOW_LONG_SYNC", "1")
        monkeypatch.setenv("AGY_BRIDGE_MCP_SYNC_BUDGET_S", "180")
        txt_leg, err_leg = mcp_server._handle_run_tool(
            {"prompt": "Legacy sync", "model": "4 Neon", "thinking": "XHigh", "background": False}
        )
        assert err_leg is False
        assert json.loads(txt_leg)["status"] == "promoted_to_async"
        assert len(wait_calls) == 1

    # Dispatching async must NOT emit consume event to offload_events.jsonl
    ev_file = w9_env["telemetry"] / "offload_events.jsonl"
    assert not ev_file.exists() or "consume" not in ev_file.read_text(encoding="utf-8")


def test_inv_w9_2_posttooluse_overwriteresult_tiers_redaction_and_spill(
    w9_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    cdir, tdir, rt, repo = w9_env["cache"], w9_env["telemetry"], w9_env["rt"], w9_env["repo"]
    conv = {"conversationId": "conv-w9-inv2", "cwd": str(repo)}

    # 1. Passing pytest > 4KB -> Stage 1 offline compaction + overwriteResult + 0600 log spill + secret redaction
    pass_raw = (
        "=== test session starts ===\n"
        + ("collecting ... item\n" * 400)
        + "Authorization: Bearer tok_super_secret_999999\n"
        + "API=sk-live-secret-1234567890abcdef\n"
        + "42 passed in 1.23s\n"
    )
    res_pass = _run_guard_main(
        ["--platform", "agy", "--event", "PostToolUse"],
        {**conv, "toolCall": {"id": "p-pass", "name": "run_command", "args": {"CommandLine": "pytest"}}, "tool_response": {"exitCode": 0, "output": pass_raw}},
    )
    assert set(res_pass.keys()) == {"overwriteResult"}
    ow_pass = res_pass["overwriteResult"]
    assert len(ow_pass) < len(pass_raw)
    assert len(ow_pass) <= 3500
    assert "42 passed" in ow_pass
    assert "sk-live-secret" not in ow_pass
    assert "tok_super_secret" not in ow_pass
    log_sha = agy_guard._sha256_short(pass_raw, 16)
    spill = cdir / "cmd_logs" / f"{log_sha}.log"
    assert spill.is_file()
    assert stat.S_IMODE(spill.stat().st_mode) == 0o600
    assert stat.S_IMODE(spill.parent.stat().st_mode) == 0o700

    # 2. Failing output > 1500 chars after Stage 1 + healthy :11435 -> Stage 2 sync 4B + offload_events.jsonl dedup
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mock4BHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        _Mock4BHandler.requests.clear()
        _Mock4BHandler.delay_s = 0.0
        cfg_dir = w9_env["home"] / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        llm_url = f"http://127.0.0.1:{port}/v1/chat/completions"
        (cfg_dir / "guard.json").write_text(json.dumps({"local_llm_url": llm_url}), encoding="utf-8")
        health_path = w9_env["home"] / ".cache" / "agy-gemini-bridge" / "local_llm_health.json"
        health_path.parent.mkdir(parents=True, exist_ok=True)
        health_path.write_text(
            json.dumps({"healthy": True, "llm_url": llm_url, "checked_at": time.time(), "ttl_s": 180}),
            encoding="utf-8",
        )
        big_fail = "FAILED tests/test_mod.py::test_a\n" + "\n".join(f"E   detail error line {i} " + ("x" * 60) for i in range(70))
        res_4b = _run_guard_main(
            ["--platform", "agy", "--event", "PostToolUse"],
            {**conv, "toolCall": {"id": "p-4b-1", "name": "run_command", "args": {"CommandLine": "pytest"}}, "tool_response": {"exitCode": 1, "output": big_fail}},
        )
        assert set(res_4b.keys()) == {"overwriteResult"}
        assert "tests/test_mod.py:42" in res_4b["overwriteResult"]
        assert len(res_4b["overwriteResult"]) <= 3500
        assert len(_Mock4BHandler.requests) == 1
        assert _Mock4BHandler.requests[0]["max_tokens"] == 250

        # Repeat same log -> deduped offload_events.jsonl
        _run_guard_main(
            ["--platform", "agy", "--event", "PostToolUse"],
            {**conv, "toolCall": {"id": "p-4b-2", "name": "run_command", "args": {"CommandLine": "pytest"}}, "tool_response": {"exitCode": 1, "output": big_fail}},
        )
        ev_lines = [json.loads(ln) for ln in (tdir / "offload_events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        g4b = [e for e in ev_lines if e.get("source") == "guard_sync_4b"]
        assert len(g4b) == 1
        assert g4b[0]["consumed_by_agy"] is True
        assert g4b[0]["agy_session_id"] == "conv-w9-inv2"
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=1.0)

    # 3. Stage 3 fallback when 4B is unhealthy + SEARCH_TOOLS > 8KB compaction + non-AGY response preserved
    health_path.write_text(
        json.dumps({"healthy": False, "llm_url": llm_url, "checked_at": time.time(), "ttl_s": 180}),
        encoding="utf-8",
    )
    huge_fail = "FAILED tests/test_huge.py::test_z\n" + "\n".join(f"E   failure trace {i} " + ("Y" * 90) for i in range(1200))
    with _UdsCaptureServer(rt / "w9_s3.sock", rt / "active_epoch.json") as uds:
        res_s3 = _run_guard_main(
            ["--platform", "agy", "--event", "PostToolUse"],
            {**conv, "toolCall": {"id": "p-s3", "name": "run_command", "args": {"CommandLine": "pytest"}}, "tool_response": {"exitCode": 1, "output": huge_fail}},
        )
        assert len(res_s3["overwriteResult"]) <= 3000
        assert len(res_s3["overwriteResult"]) < len(huge_fail)
        assert len(uds.wait_for(1, timeout=1.0)) == 1

    search_raw = "\n".join(f"match_{i}.py:{i}: token=glpat-abcdef1234567890" for i in range(300))
    res_srch = _run_guard_main(
        ["--platform", "agy", "--event", "PostToolUse"],
        {**conv, "toolCall": {"id": "p-srch", "name": "grep_search", "args": {"Query": "token"}}, "tool_response": {"output": search_raw}},
    )
    assert "overwriteResult" in res_srch
    assert len(res_srch["overwriteResult"]) <= 3500
    assert len(res_srch["overwriteResult"]) < len(search_raw)
    assert "glpat-abcdef" not in res_srch["overwriteResult"]

    # Non-AGY (claude) keeps hookSpecificOutput.additionalContext
    res_cl = agy_guard.evaluate_hook(
        "claude",
        "PostToolUse",
        {"session_id": "cl-1", "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "pytest"}, "tool_response": {"exitCode": 0, "output": pass_raw}},
    )
    assert "hookSpecificOutput" in res_cl


def test_pretooluse_run_command_auto_compact_wrap_and_skip_safety(w9_env: Dict[str, Path]) -> None:
    # Ensure a script target exists at bridge_root/scripts/agy_worker_exec.py if not yet committed at repo root
    dummy_exec = w9_env["bridge_root"] / "scripts" / "agy_worker_exec.py"
    dummy_exec.parent.mkdir(parents=True, exist_ok=True)
    dummy_exec.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

    # 1. Noisy commands get base64-wrapped safely (including multiline / quoted / env-prefixed / agy-bridge path arg)
    noisy_cmds = [
        "pytest -q tests/test_foo.py",
        "pytest -q tests/test_agy-bridge.py",
        "cargo test --workspace",
        "npm test",
        "git diff HEAD~1 -- 'file with spaces.py'",
        "rg -n \"pattern\" src/\necho done",
        'echo "ssh host" && pytest -q',
        "python3 bridge_lint.py",
    ]
    for idx, cmd in enumerate(noisy_cmds):
        t0 = time.monotonic()
        res = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"cwd": str(w9_env["repo"]), "toolCall": {"id": f"rc-{idx}", "name": "run_command", "args": {"CommandLine": cmd}}},
        )
        assert (time.monotonic() - t0) < 0.05
        assert res["decision"] == "allow"
        wrapped = res["overwrite"]["CommandLine"]
        toks = shlex.split(wrapped)
        assert toks[0] == (sys.executable or "python3")
        assert toks[1].endswith("agy_worker_exec.py")
        assert toks[2] == "--b64-cmd"
        assert base64.b64decode(toks[3]).decode("utf-8") == cmd

    # 2. Daemon, already-wrapped, interactive, quoted-newline commit, and trivial commands remain untouched
    untouched = [
        {"CommandLine": "pytest -q", "IsDaemon": True},
        {"CommandLine": "agy-exec -- pytest -q"},
        {"CommandLine": "python3 scripts/agy_worker_exec.py --cmd 'pytest'"},
        {"CommandLine": "agy-bridge run --prompt hi"},
        {"CommandLine": 'git commit -m "fix\npytest"'},
        {"CommandLine": "ssh user@host pytest"},
        {"CommandLine": "tmux attach -t dev"},
        {"CommandLine": "vim foo.py"},
        {"CommandLine": "sudo apt update"},
        {"CommandLine": "docker exec -it c1 bash"},
        {"CommandLine": "git status"},
        {"CommandLine": "ls -la"},
        {"CommandLine": "pwd"},
    ]
    for idx, uargs in enumerate(untouched):
        res_u = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"cwd": str(w9_env["repo"]), "toolCall": {"id": f"rc-skip-{idx}", "name": "run_command", "args": uargs}},
        )
        assert res_u == {"decision": "allow"}, uargs

    hooks_cfg = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    pre_matchers = "|".join(str(x.get("matcher") or "") for x in hooks_cfg["agy-gemini-bridge-guard"]["PreToolUse"])
    post_matchers = "|".join(str(x.get("matcher") or "") for x in hooks_cfg["agy-gemini-bridge-guard"]["PostToolUse"])
    assert "bridge_run" in pre_matchers.split("|") and "bridge_jobs" in pre_matchers.split("|")
    assert "mcp_agy-fast_fast_search" in post_matchers.split("|")
