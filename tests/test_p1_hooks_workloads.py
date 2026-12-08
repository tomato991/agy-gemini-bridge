#!/usr/bin/env python3
"""Behavior-driven TDD tests for P1 Hooks Workloads (A3, C1, C3, C4)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
HOOKS_JSON_PATH = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "hooks.json"
GUARD_SCRIPT = SCRIPTS_DIR / "agy_guard.py"

for _p in (REPO_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import _bridge_util  # noqa: E402
import agy_guard  # noqa: E402


class _UdsCaptureServer:
    """Real AF_UNIX stream server capturing UDS frames without mocking private internals."""

    def __init__(self, sock_path: Path, epoch_path: Path) -> None:
        self.sock_path = sock_path
        self.epoch_path = epoch_path
        self.frames: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        self._srv: socketserver.UnixStreamServer | None = None
        self._thread: threading.Thread | None = None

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
            json.dumps({"epoch_id": "test-ep-1", "sock_path": str(self.sock_path), "pid": os.getpid()}),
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


class _DummyCdpServer:
    """Real loopback TCP listener simulating reachable Chrome DevTools port."""

    def __init__(self) -> None:
        self._srv: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def __enter__(self) -> "_DummyCdpServer":
        class _NoopHandler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                return

        self._srv = socketserver.TCPServer(("127.0.0.1", 0), _NoopHandler)
        self.port = int(self._srv.server_address[1])
        self._thread = threading.Thread(target=self._srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


@pytest.fixture
def p1_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated guard environment with non-/tmp git workspace and AF_UNIX socket dir."""
    home = tmp_path / "home"
    tdir = tmp_path / "telemetry"
    broot = tmp_path / "bridge_work"
    cdir = tmp_path / "cache"
    jdir = tmp_path / "jobs"
    rtdir = Path(tempfile.mkdtemp(prefix="agy_rt_", dir="/tmp"))
    non_tmp_base = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    repo = Path(tempfile.mkdtemp(prefix="agy_p1_repo_", dir=str(non_tmp_base)))
    for d in (home, tdir, broot, cdir, jdir):
        d.mkdir(parents=True, exist_ok=True)
    for var in agy_guard.EXEMPT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_BRIDGE_DEFAULT_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(cdir))
    monkeypatch.setenv("AGY_BRIDGE_CACHE_DIR", str(cdir))
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cdir / "local_llm_health.json"))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_BRIDGE_AUTO_WARM", "0")
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", "1")
    monkeypatch.setenv("AGY_MCP_ACTIVE_EPOCH_FILE", str(rtdir / "active_epoch.json"))
    monkeypatch.setenv("AGY_GUARD_COALESCE_WINDOW_S", "0")
    monkeypatch.delenv("ANTIGRAVITY_SOURCE_METADATA", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    try:
        yield {
            "home": home,
            "telemetry": tdir,
            "bridge_root": broot,
            "cache": cdir,
            "jobs": jdir,
            "rt": rtdir,
            "repo": repo,
            "tmp": tmp_path,
        }
    finally:
        shutil.rmtree(repo, ignore_errors=True)
        shutil.rmtree(rtdir, ignore_errors=True)


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return res.stdout


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Runner")
    _write_lines(repo / "base.py", 20, prefix="base")
    _git(repo, "add", "base.py")
    _git(repo, "commit", "-m", "init")


def _write_lines(path: Path, count: int, *, prefix: str = "fn") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"def {prefix}_{i}(): return {i}" for i in range(1, count + 1)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _session_state(cdir: Path, plat: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    sp = cdir / "sessions" / agy_guard._session_key_filename(plat, payload)
    if not sp.is_file():
        return {"cum_read_bytes": 0}
    return json.loads(sp.read_text(encoding="utf-8"))


def _read_funnel(tdir: Path) -> List[Dict[str, Any]]:
    fp = tdir / "guard_funnel.jsonl"
    if not fp.is_file():
        return []
    return [json.loads(ln) for ln in fp.read_text(encoding="utf-8").splitlines() if ln.strip()]


# ---------------------------------------------------------------------------
# A3: Hooks Matcher & Search Tool Budget / Offload Nudge
# ---------------------------------------------------------------------------


def test_a3_hooks_json_matchers_and_fast_exit_bypass(p1_env: Dict[str, Path]) -> None:
    raw = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    guard = raw["agy-gemini-bridge-guard"]
    pre_matchers = "|".join(str(e.get("matcher") or "") for e in guard["PreToolUse"])
    post_matchers = "|".join(str(e.get("matcher") or "") for e in guard["PostToolUse"])
    assert "search_web" in pre_matchers
    for tool in ("search_web", "mcp_agy-fast_fast_batch_search", "grep_search"):
        assert tool in post_matchers

    long_query = "Compare WebGPU vs WebGL2 shadow rendering pipelines across browser engines in detail"
    payload = {
        "conversationId": "conv-a3-fastexit",
        "cwd": str(p1_env["repo"]),
        "toolCall": {"id": "sw-cli-1", "name": "search_web", "args": {"query": long_query}},
    }
    proc = subprocess.run(
        [sys.executable, str(GUARD_SCRIPT), "--platform", "agy", "--event", "PreToolUse"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=dict(os.environ),
        check=False,
    )
    assert proc.returncode == 0
    out = json.loads(proc.stdout)
    assert out["decision"] == "allow"
    assert "injectSteps" in out
    msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "bridge_run" in msg and 'task_type="research"' in msg


def test_a3_search_pre_and_post_accounting(p1_env: Dict[str, Path]) -> None:
    repo, cdir = p1_env["repo"], p1_env["cache"]
    conv = {"conversationId": "conv-a3-acct", "cwd": str(repo)}

    # Short query (<40 chars) does not nudge
    short_pre = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv, "toolCall": {"id": "sw-short", "name": "search_web", "args": {"query": "python pathlib docs"}}},
    )
    assert short_pre == {"decision": "allow"}

    # Long query (>=40 chars) emits non-blocking allow nudge once per episode (AGY + Claude)
    long_q = "How do modern Rust async runtimes schedule work stealing tasks across NUMA nodes?"
    long_pre_1 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv, "toolCall": {"id": "sw-long-1", "name": "search_web", "args": {"query": long_q}}},
    )
    assert long_pre_1["decision"] == "allow"
    assert "bridge_run" in long_pre_1["injectSteps"][0]["systemMessage"]["systemMessage"]

    # Second long search_web in same episode is deduped (plain allow)
    long_pre_2 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv, "toolCall": {"id": "sw-long-2", "name": "search_web", "args": {"query": long_q + " benchmarks"}}},
    )
    assert long_pre_2 == {"decision": "allow"}

    # Claude platform returns permissionDecision=allow + additionalContext
    cl_pre = agy_guard.evaluate_hook(
        "claude",
        "PreToolUse",
        {"session_id": "cl-a3", "cwd": str(repo), "tool_name": "search_web", "tool_input": {"query": long_q}},
    )
    assert cl_pre["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert "bridge_run" in cl_pre["hookSpecificOutput"]["additionalContext"]

    # <= 8192 bytes search stays lightweight & unintrusive (0 bytes added)
    light_out = "k" * 8192
    res_light = agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {**conv, "toolCall": {"id": "bs-light", "name": "mcp_agy-fast_fast_batch_search", "args": {"queries": ["q"]}}, "tool_response": {"output": light_out}},
    )
    assert res_light == {}
    assert _session_state(cdir, "agy", conv)["cum_read_bytes"] == 0

    # > 8192 bytes accounts at 1.0x into cum_read_bytes
    chunk_12k = "m" * 12000
    res_1 = agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {**conv, "toolCall": {"id": "bs-1", "name": "mcp_agy-fast_fast_batch_search", "args": {"queries": ["q1"]}}, "tool_response": {"output": chunk_12k}},
    )
    assert res_1 == {}
    assert _session_state(cdir, "agy", conv)["cum_read_bytes"] == 12000

    # Second >8 KiB search crosses 30 KiB soft limit -> structured offload nudge
    chunk_20k = "n" * 20000
    res_2 = agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {**conv, "toolCall": {"id": "gs-2", "name": "grep_search", "args": {"Query": "foo"}}, "tool_response": {"output": chunk_20k}},
    )
    assert "injectSteps" in res_2
    assert _session_state(cdir, "agy", conv)["cum_read_bytes"] == 32000

    # Third >8 KiB search crosses 45 KiB hard limit -> hard nudge once, then deduped
    res_3 = agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {**conv, "toolCall": {"id": "sw-3", "name": "search_web", "args": {"query": "q3"}}, "tool_response": {"output": chunk_20k}},
    )
    assert _session_state(cdir, "agy", conv)["cum_read_bytes"] == 52000
    assert "injectSteps" in res_3
    res_4 = agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {**conv, "toolCall": {"id": "sw-4", "name": "search_web", "args": {"query": "q4"}}, "tool_response": {"output": chunk_20k}},
    )
    assert res_4 == {}


# ---------------------------------------------------------------------------
# C1: Dirty Hot-File Pre-Digest on SessionStart & Stop
# ---------------------------------------------------------------------------


def test_c1_dirty_hot_file_predigest_limits_cache_and_cooldown(p1_env: Dict[str, Path]) -> None:
    repo, broot, tdir, rt = p1_env["repo"], p1_env["bridge_root"], p1_env["telemetry"], p1_env["rt"]
    _init_git_repo(repo)

    # Clean committed >150L file MUST NOT be scanned or predigested
    clean_big = _write_lines(repo / "clean_big.py", 220, prefix="clean")
    _git(repo, "add", "clean_big.py")
    _git(repo, "commit", "-m", "add clean_big")

    # Small dirty <=150L file MUST be skipped
    _write_lines(repo / "small_dirty.py", 120, prefix="small")
    # Ignored directory dirty file MUST be skipped
    _write_lines(repo / "node_modules" / "pkg.js", 250, prefix="nm")

    # 4 dirty >150L source files: 1 already cached by exact sha256, 3 uncached -> top 3 dispatched
    cached_f = _write_lines(repo / "hot_cached.py", 300, prefix="cached")
    cached_sha = hashlib.sha256(cached_f.read_bytes()).hexdigest()
    digest_key = hashlib.sha256(
        json.dumps({"schema_ver": "v1", "files": [["hot_cached.py", cached_sha]]}, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    dp = broot / "04_SNAPSHOTS" / "digests" / f"{digest_key[:16]}.md"
    dp.parent.mkdir(parents=True, exist_ok=True)
    dp.write_text("# Cached digest\nSymbols: cached_1..cached_300\n", encoding="utf-8")

    f_a = _write_lines(repo / "hot_a.py", 180, prefix="alpha")
    f_b = _write_lines(repo / "hot_b.py", 240, prefix="beta")
    f_c = _write_lines(repo / "hot_c.py", 210, prefix="gamma")
    _write_lines(repo / "hot_d.py", 160, prefix="delta")

    conv = {"conversationId": "conv-c1-1", "cwd": str(repo)}
    with _UdsCaptureServer(rt / "hot.sock", rt / "active_epoch.json") as srv:
        agy_guard.evaluate_hook("agy", "SessionStart", conv)
        frames = srv.wait_for(3, timeout=1.0)
        assert len(frames) == 3
        dispatched_files = sorted(f["params"]["files"][0] for f in frames if f.get("control") == "bridge_digest")
        assert dispatched_files == ["hot_a.py", "hot_b.py", "hot_c.py"]
        assert all(f["params"].get("per_file") is True for f in frames)
        assert "clean_big.py" not in dispatched_files
        assert "hot_cached.py" not in dispatched_files
        assert "small_dirty.py" not in dispatched_files

        # Immediate Stop within 300s cooldown must NOT re-dispatch
        agy_guard.evaluate_hook("agy", "Stop", conv)
        time.sleep(0.05)
        assert len(srv.frames) == 3

    events = [ev for ev in _read_funnel(tdir) if ev.get("event") == "hot_file_predigest_dispatched"]
    assert len(events) == 1
    assert sorted(events[0]["files"]) == ["hot_a.py", "hot_b.py", "hot_c.py"]

    # Fresh session on Stop also triggers C1
    conv2 = {"conversationId": "conv-c1-stop", "cwd": str(repo)}
    with _UdsCaptureServer(rt / "hot2.sock", rt / "active_epoch.json") as srv2:
        agy_guard.evaluate_hook("agy", "Stop", conv2)
        frames2 = srv2.wait_for(3, timeout=1.0)
        assert len(frames2) == 3


# ---------------------------------------------------------------------------
# C3: Async Stop Blind-Audit on git diff >= 50 Lines (Fast <400L / Heavy >=400L)
# ---------------------------------------------------------------------------


def test_c3_stop_blind_audit_diff_threshold_dedup_cooldown_and_carryover(p1_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, cdir, tdir, jdir, rt = p1_env["repo"], p1_env["cache"], p1_env["telemetry"], p1_env["jobs"], p1_env["rt"]
    _init_git_repo(repo)
    tracked = _write_lines(repo / "mod.py", 10, prefix="orig")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "add mod.py")

    # Small diff (<50 lines) does NOT trigger blind-audit even when Chrome + UDS are ready
    _write_lines(tracked, 25, prefix="small_edit")
    conv = {"conversationId": "conv-c3-1", "cwd": str(repo)}
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "c3.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", conv)
        time.sleep(0.05)
        assert len([f for f in srv.frames if f.get("control") == "bridge_ask"]) == 0

        # Medium diff (>=50 and <400 lines) triggers async blind-audit on fast 4 Hydrogen / High slot
        _write_lines(tracked, 220, prefix="big_edit")
        agy_guard.evaluate_hook("agy", "Stop", conv)
        frames = srv.wait_for(2, timeout=1.5)
        audit_frames = [f for f in frames if f.get("control") == "bridge_ask"]
        assert len(audit_frames) == 1
        params = audit_frames[0]["params"]
        assert params["background"] is True
        assert params["diff"] is True
        assert params["model"] == "4 Hydrogen"
        assert params["thinking"] == "High"
        assert params["task_type"] == "blind-audit"
        assert params["compact"] is True
        assert params["project"] == str(repo)

        st = _session_state(cdir, "agy", conv)
        assert isinstance(st.get("last_stop_audit_diff_hash"), str) and len(st["last_stop_audit_diff_hash"]) >= 12
        assert isinstance(st.get("last_stop_audit_at"), float)

        # Second Stop within 600s cooldown is skipped
        agy_guard.evaluate_hook("agy", "Stop", conv)
        time.sleep(0.05)
        assert len([f for f in srv.frames if f.get("control") == "bridge_ask"]) == 1

        # Even if cooldown elapsed (>600s), identical diff_sha256 is deduplicated
        sp = cdir / "sessions" / agy_guard._session_key_filename("agy", conv)
        raw_st = json.loads(sp.read_text(encoding="utf-8"))
        raw_st["last_stop_audit_at"] = time.time() - 700.0
        sp.write_text(json.dumps(raw_st), encoding="utf-8")
        agy_guard.evaluate_hook("agy", "Stop", conv)
        time.sleep(0.05)
        assert len([f for f in srv.frames if f.get("control") == "bridge_ask"]) == 1

    assert any(ev.get("event") == "stop_blind_audit_dispatched" for ev in _read_funnel(tdir))

    # Next PreInvocation surfaces compact carryover hint when a matching blind-audit job is done
    (jdir / "bg-audit-99.json").write_text(
        json.dumps({"job_id": "bg-audit-99", "task_type": "blind-audit", "status": "done", "created_at": time.time()}),
        encoding="utf-8",
    )
    pre_next = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "check status"})
    assert "injectSteps" in pre_next
    hint = pre_next["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "bg-audit-99" in hint and "blind-audit" in hint


# ---------------------------------------------------------------------------
# C4: Large run_command Failure/Traceback Log Compression
# ---------------------------------------------------------------------------


def test_c4_run_command_failure_log_compression_routing_and_dedup(p1_env: Dict[str, Path]) -> None:
    repo, cdir, tdir, rt = p1_env["repo"], p1_env["cache"], p1_env["telemetry"], p1_env["rt"]
    conv = {"conversationId": "conv-c4-1", "cwd": str(repo)}

    # Small (<=4 KiB) failure output and large passing output remain untouched
    small_fail = "Command exited with code 1\nFAILED tests/test_x.py::test_a\n" + ("x" * 1024)
    large_pass = "20 passed in 1.2s\n" + ("ok line\n" * 800)

    with _UdsCaptureServer(rt / "c4.sock", rt / "active_epoch.json") as srv:
        r_small = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "cmd-small", "name": "run_command", "args": {"CommandLine": "pytest"}}, "tool_response": {"exitCode": 1, "output": small_fail}},
        )
        assert r_small == {}
        r_pass = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "cmd-pass", "name": "run_command", "args": {"CommandLine": "pytest"}}, "tool_response": {"exitCode": 0, "output": large_pass}},
        )
        assert r_pass == {}
        time.sleep(0.05)
        assert len(srv.frames) == 0
        assert _session_state(cdir, "agy", conv)["cum_read_bytes"] == 0

        # >4 KiB and <=4500 chars failure -> routes to mode="local-llm", counts 1.0x bytes
        med_fail = "Traceback (most recent call last):\n  File \"a.py\", line 10, in f\nAssertionError: boom\n" + ("E" * 4200)
        r_med = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "cmd-med", "name": "run_command", "args": {"CommandLine": "pytest -q"}}, "tool_response": {"exitCode": 1, "output": med_fail}},
        )
        assert "injectSteps" in r_med
        frames_1 = srv.wait_for(1, timeout=1.0)
        assert len(frames_1) == 1
        assert frames_1[0]["control"] == "bridge_ask"
        assert frames_1[0]["params"]["mode"] == "local-llm"
        assert frames_1[0]["params"]["background"] is True
        assert frames_1[0]["params"]["compact"] is True
        assert _session_state(cdir, "agy", conv)["cum_read_bytes"] == len(med_fail.encode("utf-8"))

        # Identical failure log sha256 is deduplicated for UDS dispatch
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "cmd-med-2", "name": "run_command", "args": {"CommandLine": "pytest -q"}}, "tool_response": {"exitCode": 1, "output": med_fail}},
        )
        time.sleep(0.05)
        assert len(srv.frames) == 1

        # >4500 chars failure -> routes to mode="auto" (4 Hydrogen High fast lane), excerpt capped at 16000 chars
        big_fail = "FAILED tests/test_big.py::test_z\n" + ("Z" * 18000)
        r_big = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {**conv, "toolCall": {"id": "cmd-big", "name": "run_command", "args": {"CommandLine": "pytest -vv"}}, "tool_response": {"exitCode": 1, "output": big_fail}},
        )
        assert "injectSteps" in r_big
        frames_2 = srv.wait_for(2, timeout=1.0)
        assert len(frames_2) == 2
        p2 = frames_2[1]["params"]
        assert p2["mode"] == "auto"
        assert p2["model"] == "4 Hydrogen"
        assert p2["thinking"] == "High"
        assert p2["task_type"] == "log-compress"
        assert p2["timeout_seconds"] == 240
        assert len(p2["prompt"]) < 16500

    assert len([ev for ev in _read_funnel(tdir) if ev.get("event") == "log_compress_dispatched"]) == 2
