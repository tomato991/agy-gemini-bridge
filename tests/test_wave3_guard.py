#!/usr/bin/env python3
"""Behavior-only tests for Wave 3 guard enhancements (PR-W3-4)."""
from __future__ import annotations

import fcntl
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
from typing import Any, Dict, List, Optional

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
import pool_router  # noqa: E402


class _UdsCaptureServer:
    """Real Unix domain socket listener capturing UDS frames."""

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
            json.dumps({"epoch_id": "w3-ep-1", "sock_path": str(self.sock_path), "pid": os.getpid()}),
            encoding="utf-8",
        )
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def wait_for(self, count: int, timeout: float = 1.5) -> List[Dict[str, Any]]:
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
        self._srv: Optional[socketserver.TCPServer] = None
        self._thread: Optional[threading.Thread] = None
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
def w3_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    home = tmp_path / "home"
    tdir = tmp_path / "telemetry"
    broot = tmp_path / "bridge_work"
    cdir = tmp_path / "cache"
    jdir = tmp_path / "jobs"
    rt = tmp_path / "rt"
    non_tmp_base = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    repo = Path(tempfile.mkdtemp(prefix="agy_w3_guard_repo_", dir=str(non_tmp_base)))
    for d in (home, tdir, broot, cdir, jdir, rt):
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
    monkeypatch.setenv("AGY_BRIDGE_RUNTIME_DIR", str(rt))
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cdir / "local_llm_health.json"))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_BRIDGE_AUTO_WARM", "0")
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_MCP_ACTIVE_EPOCH_FILE", str(rt / "active_epoch.json"))
    monkeypatch.setenv("AGY_GUARD_COALESCE_WINDOW_S", "0")
    monkeypatch.delenv("ANTIGRAVITY_SOURCE_METADATA", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_CDP_PORT", raising=False)
    try:
        yield {"home": home, "telemetry": tdir, "bridge_root": broot, "cache": cdir, "jobs": jdir, "rt": rt, "repo": repo, "tmp": tmp_path}
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def _write_py(path: Path, lines: int, prefix: str = "fn") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = [f"def {prefix}_{i}():\n    return {i}" for i in range(1, (lines // 2) + 1)]
    raw = "\n".join(body).splitlines()
    while len(raw) < lines:
        raw.append(f"VAR_{len(raw)} = {len(raw)}")
    path.write_text("\n".join(raw[:lines]) + "\n", encoding="utf-8")
    return path


def _git(repo: Path, *args: str, env_extra: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    env = {**os.environ, **(env_extra or {})}
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, env=env)


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "w3@example.com")
    _git(repo, "config", "user.name", "W3 Tester")


def _session_state(cdir: Path, plat: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    sp = cdir / "sessions" / agy_guard._session_key_filename(plat, payload)
    if sp.is_file():
        return json.loads(sp.read_text(encoding="utf-8"))
    files = sorted((cdir / "sessions").glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)
    assert files, "No session state file created"
    return json.loads(files[0].read_text(encoding="utf-8"))


def test_w3_fast_run_checks_and_log_compress_thresholds(w3_env: Dict[str, Path]) -> None:
    hooks_cfg = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    post_matcher = str(hooks_cfg["agy-gemini-bridge-guard"]["PostToolUse"][0]["matcher"])
    assert "mcp_agy-fast_fast_run_checks" in post_matcher.split("|")
    assert "mcp_agy-fast_fast_run_checks" in agy_guard.CMD_TOOLS
    assert "fast_run_checks" in agy_guard.CMD_TOOLS

    repo, rt = w3_env["repo"], w3_env["rt"]
    conv = {"conversationId": "conv-w3-lc", "cwd": str(repo)}
    local_fail = "FAILED tests/test_a.py::test_x\n" + ("A" * 4250)
    assert 4096 < len(local_fail) <= 4500
    web_fail = "FAILED tests/test_b.py::test_y\n" + ("B" * 4650)
    assert 4500 < len(web_fail) <= 16000

    with _UdsCaptureServer(rt / "lc.sock", rt / "active_epoch.json") as srv:
        r_loc = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "frc-loc", "name": "mcp_agy-fast_fast_run_checks", "args": {"checks": ["pytest"]}},
                "tool_response": {"exitCode": 1, "output": local_fail},
            },
        )
        assert "injectSteps" in r_loc
        r_web = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "frc-web", "name": "mcp_agy-fast_fast_run_checks", "args": {"checks": ["pytest"]}},
                "tool_response": {"text": json.dumps({"ok": False, "output": web_fail})},
            },
        )
        assert "injectSteps" in r_web
        frames = srv.wait_for(2, timeout=1.5)
        assert len(frames) == 2

    p_loc = frames[0]["params"]
    assert p_loc["source"] == "log_compress"
    assert p_loc["mode"] == "local-llm"
    assert p_loc["timeout_seconds"] == 60

    p_web = frames[1]["params"]
    assert p_web["source"] == "log_compress"
    assert p_web["mode"] == "auto"
    assert p_web["task_type"] == "log-compress"
    assert p_web["model"] == "4 Hydrogen"
    assert p_web["thinking"] == "High"
    assert p_web["timeout_seconds"] == 240


def test_w3_m2_footer_cached_path_cli_guidance_and_fast_slot_uds(w3_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    broot, repo, home, rt = w3_env["bridge_root"], w3_env["repo"], w3_env["home"], w3_env["rt"]
    cid = "coord-w3-m2"
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": cid, "rootConversationId": cid}))

    cfg_p = home / ".config" / "agy-gemini-bridge" / "guard.json"
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    cfg_p.write_text(json.dumps({"mode": "hybrid", "m2_max_bg_web_tabs": 2}), encoding="utf-8")

    f_cached = _write_py(repo / "pkg" / "cached_mod.py", 280, prefix="cached")
    sha_c = hashlib.sha256(f_cached.read_bytes()).hexdigest()
    dkey = pool_router.compute_digest_key({"pkg/cached_mod.py": sha_c})
    dp_rel = f"04_SNAPSHOTS/digests/{dkey[:16]}.md"
    (broot / dp_rel).parent.mkdir(parents=True, exist_ok=True)
    (broot / dp_rel).write_text("# Result: cached_mod\nInvariant: keep lock order\n", encoding="utf-8")

    _write_py(repo / "pkg" / "miss_a.py", 260, prefix="ma")
    _write_py(repo / "pkg" / "miss_b.py", 260, prefix="mb")
    _write_py(repo / "pkg" / "miss_c.py", 260, prefix="mc")

    with _UdsCaptureServer(rt / "m2.sock", rt / "active_epoch.json") as srv:
        res = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "cwd": str(repo),
                "conversationId": cid,
                "rootConversationId": cid,
                "tool_use_id": "sw-m2-1",
                "tool_name": "swarm",
                "tool_input": {
                    "action": "add",
                    "name": "core-w3",
                    "workspace": "share",
                    "brief": "Refactor pkg/cached_mod.py, pkg/miss_a.py, pkg/miss_b.py, pkg/miss_c.py",
                },
            },
        )
        frames = srv.wait_for(3, timeout=1.5)
        time.sleep(0.05)
        assert len(srv.frames) == 3

    assert res["decision"] == "allow"
    nb = res["overwrite"]["brief"]
    assert "VERIFIED FILE MAP" in nb
    assert "use ranged read_file(StartLine, EndLine) ONLY on target spans below." not in nb
    assert dp_rel in nb
    assert "agy-bridge digest" in nb and "agy-bridge ask -f" in nb

    for frm in frames:
        assert frm["control"] == "bridge_digest"
        p = frm["params"]
        assert p["model"] == "4 Hydrogen"
        assert p["thinking"] == "High"
        assert p["prefer_local_llm"] is False

    # M1 deny reason and invoke_subagent fallback footer include warm CLI option
    deny_res = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "cwd": str(repo),
            "conversationId": cid,
            "rootConversationId": cid,
            "tool_use_id": "m1-w3-1",
            "tool_name": "swarm",
            "tool_input": {"action": "add", "name": "researcher-w3", "brief": "Audit pkg/miss_a.py"},
        },
    )
    assert deny_res["decision"] == "deny"
    assert "agy-bridge ask -f" in deny_res["reason"]

    sub_fb = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "cwd": str(repo),
            "conversationId": cid,
            "rootConversationId": cid,
            "tool_use_id": "sub-fb-1",
            "tool_name": "invoke_subagent",
            "tool_input": {"Model": "gemini-4-hydrogen-high", "Prompt": "Review module contracts " + ("x" * 900)},
        },
    )
    assert "agy-bridge ask -f" in sub_fb["overwrite"]["Prompt"]


def test_w3_multi_slice_promotion_and_single_slice_unblocked(w3_env: Dict[str, Path]) -> None:
    assert agy_guard.PER_FILE_SLICE_PROMOTE_LINES == 180
    repo, cdir, home = w3_env["repo"], w3_env["cache"], w3_env["home"]
    f1 = _write_py(repo / "slice_1.py", 350, prefix="s1")
    f2 = _write_py(repo / "slice_2.py", 350, prefix="s2")
    f3 = _write_py(repo / "slice_3.py", 350, prefix="s3")

    # Single <=150L slice per >300L file stays unblocked and is NOT promoted
    conv_single = {"conversationId": "conv-w3-single", "cwd": str(repo)}
    assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_single, "toolCall": {"id": "ss-1", "name": "read_file", "args": {"Path": str(f1), "StartLine": 1, "EndLine": 150}}})["decision"] == "allow"
    assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_single, "toolCall": {"id": "ss-2", "name": "read_file", "args": {"Path": str(f2), "StartLine": 1, "EndLine": 150}}})["decision"] == "allow"
    assert _session_state(cdir, "agy", conv_single)["large_files"] == []

    # 2 slices < 180L do NOT prematurely bypass per_file_slice_promote_lines, while >=180L promotes
    conv_multi = {"conversationId": "conv-w3-multi", "cwd": str(repo)}
    assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_multi, "toolCall": {"id": "ms-1", "name": "read_file", "args": {"Path": str(f1), "StartLine": 1, "EndLine": 80}}})["decision"] == "allow"
    assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_multi, "toolCall": {"id": "ms-2", "name": "read_file", "args": {"Path": str(f1), "StartLine": 81, "EndLine": 155}}})["decision"] == "allow"
    assert _session_state(cdir, "agy", conv_multi)["large_files"] == []
    assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_multi, "toolCall": {"id": "ms-3", "name": "read_file", "args": {"Path": str(f1), "StartLine": 156, "EndLine": 185}}})["decision"] == "allow"
    assert str(f1.resolve()) in _session_state(cdir, "agy", conv_multi)["large_files"]

    # >=2 slices of 2nd >300L file totaling >=180L hits large_file_budget_reached -> deny
    assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_multi, "toolCall": {"id": "ms-4", "name": "read_file", "args": {"Path": str(f2), "StartLine": 1, "EndLine": 100}}})["decision"] == "allow"
    r_deny = agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_multi, "toolCall": {"id": "ms-5", "name": "read_file", "args": {"Path": str(f2), "StartLine": 101, "EndLine": 185}}})
    assert r_deny["decision"] == "deny"

    # 3+ small slices (<180L total) still promote via fsc >= 3
    conv_3s = {"conversationId": "conv-w3-3slices", "cwd": str(repo)}
    for idx, (s, e) in enumerate(((1, 40), (80, 119), (160, 199)), 1):
        assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_3s, "toolCall": {"id": f"s3-{idx}", "name": "read_file", "args": {"Path": str(f3), "StartLine": s, "EndLine": e}}})["decision"] == "allow"
    assert str(f3.resolve()) in _session_state(cdir, "agy", conv_3s)["large_files"]

    # Custom guard.json per_file_slice_promote_lines=250 is respected (2 slices at 200L stay unpromoted; 250L promotes)
    cfg_p = home / ".config" / "agy-gemini-bridge" / "guard.json"
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    cfg_p.write_text(json.dumps({"mode": "hybrid", "per_file_slice_promote_lines": 250}), encoding="utf-8")
    try:
        conv_cust = {"conversationId": "conv-w3-cust250", "cwd": str(repo)}
        assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_cust, "toolCall": {"id": "c-1", "name": "read_file", "args": {"Path": str(f1), "StartLine": 1, "EndLine": 100}}})["decision"] == "allow"
        assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_cust, "toolCall": {"id": "c-2", "name": "read_file", "args": {"Path": str(f1), "StartLine": 101, "EndLine": 200}}})["decision"] == "allow"
        assert _session_state(cdir, "agy", conv_cust)["large_files"] == []
        assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_cust, "toolCall": {"id": "c-3", "name": "read_file", "args": {"Path": str(f1), "StartLine": 201, "EndLine": 255}}})["decision"] == "allow"
        assert str(f1.resolve()) in _session_state(cdir, "agy", conv_cust)["large_files"]
    finally:
        cfg_p.unlink(missing_ok=True)

    # file_slice_counts remains bounded when > MAX_TRACKED_FILES files are sliced
    conv_cap = {"conversationId": "conv-w3-cap", "cwd": str(repo)}
    for idx in range(72):
        fp = _write_py(repo / "many" / f"m_{idx}.py", 40, prefix=f"m{idx}")
        agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_cap, "toolCall": {"id": f"cap-{idx}", "name": "read_file", "args": {"Path": str(fp), "StartLine": 1, "EndLine": 10}}})
    st_cap = _session_state(cdir, "agy", conv_cap)
    assert len(st_cap["file_slice_counts"]) <= agy_guard.MAX_TRACKED_FILES


def test_w3_stop_blind_audit_stale_vs_fresh_commit_and_slot_routing(w3_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, cdir, broot, rt = w3_env["repo"], w3_env["cache"], w3_env["bridge_root"], w3_env["rt"]
    _init_git_repo(repo)
    tracked = _write_py(repo / "app.py", 10, prefix="base")
    old_ts = str(int(time.time()) - 7200)
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "base", env_extra={"GIT_AUTHOR_DATE": old_ts, "GIT_COMMITTER_DATE": old_ts})

    # Stale commit (>900s old) with >=50L diff vs HEAD~1 MUST NOT be audited
    _write_py(tracked, 90, prefix="stale")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "stale big commit", env_extra={"GIT_AUTHOR_DATE": old_ts, "GIT_COMMITTER_DATE": old_ts})

    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "stop1.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": "conv-w3-stale", "cwd": str(repo)})
        time.sleep(0.05)
        assert [f for f in srv.frames if f.get("control") == "bridge_ask"] == []

    # Fresh commit (<=900s old) with >=50L (<400L) diff vs HEAD~1 IS audited once on 4 Hydrogen / High
    _write_py(tracked, 180, prefix="fresh")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "fresh commit")
    head_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    conv_fresh = {"conversationId": "conv-w3-fresh", "cwd": str(repo)}
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "stop2.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", conv_fresh)
        frames = srv.wait_for(1, timeout=1.5)
        asks = [f for f in frames if f.get("control") == "bridge_ask"]
        assert len(asks) == 1
        assert asks[0]["params"]["model"] == "4 Hydrogen"
        assert asks[0]["params"]["thinking"] == "High"
        assert asks[0]["params"]["task_type"] == "blind-audit"
        assert _session_state(cdir, "agy", conv_fresh)["last_stop_audit_diff_hash"] == head_sha

        # Even if cooldown elapsed, same HEAD SHA is NOT re-audited
        sp = next((cdir / "sessions").glob("*conv-w3-fresh*.json"))
        raw_st = json.loads(sp.read_text(encoding="utf-8"))
        raw_st["last_stop_audit_at"] = time.time() - 700.0
        sp.write_text(json.dumps(raw_st), encoding="utf-8")
        agy_guard.evaluate_hook("agy", "Stop", conv_fresh)
        time.sleep(0.05)
        assert len([f for f in srv.frames if f.get("control") == "bridge_ask"]) == 1

    # Uncommitted <400L diff bypasses heavy_all_busy, skips only when all 6 slots are full
    _write_py(tracked, 260, prefix="fast_uncommitted")
    sdir = broot / "00_STATE" / "browser_slots"
    sdir.mkdir(parents=True, exist_ok=True)
    h_locks = []
    try:
        for i in range(4):
            fd = os.open(str(sdir / f"heavy_{i}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            h_locks.append(fd)
        with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "stop3.sock", rt / "active_epoch.json") as srv:
            monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
            agy_guard.evaluate_hook("agy", "Stop", {"conversationId": "conv-w3-fast-slot", "cwd": str(repo)})
            asks = [f for f in srv.wait_for(2, timeout=1.5) if f.get("control") == "bridge_ask"]
            assert len(asks) == 1
            assert asks[0]["params"]["model"] == "4 Hydrogen"
            assert asks[0]["params"]["thinking"] == "High"

        # Lock all 6 total slots -> fast audit skips
        s_locks = []
        try:
            for i in range(6):
                fd = os.open(str(sdir / f"slot_{i}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                s_locks.append(fd)
            with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "stop4.sock", rt / "active_epoch.json") as srv:
                monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
                agy_guard.evaluate_hook("agy", "Stop", {"conversationId": "conv-w3-all-busy", "cwd": str(repo)})
                time.sleep(0.05)
                assert [f for f in srv.frames if f.get("control") == "bridge_ask"] == []
        finally:
            for fd in s_locks:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
    finally:
        for fd in h_locks:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    # Uncommitted >=400L diff routes to default_heavy_model / default_heavy_thinking (4 Neon / XHigh)
    _write_py(tracked, 620, prefix="heavy_uncommitted")
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "stop5.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": "conv-w3-heavy-diff", "cwd": str(repo)})
        asks = [f for f in srv.wait_for(2, timeout=1.5) if f.get("control") == "bridge_ask"]
        assert len(asks) == 1
        assert asks[0]["params"]["model"] == "4 Neon"
        assert asks[0]["params"]["thinking"] == "XHigh"


def test_w3_inline_completed_bg_job_surfacing_bounded_1200(w3_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, cdir, jdir, broot, rt = w3_env["repo"], w3_env["cache"], w3_env["jobs"], w3_env["bridge_root"], w3_env["rt"]
    cid = "conv-w3-inline"
    conv = {"conversationId": cid, "cwd": str(repo)}

    monkeypatch.setattr(
        autopilot,
        "evaluate_predispatch_plan",
        lambda *a, **kw: {"dispatch": True, "model": "4 Hydrogen", "thinking": "High", "task_type": "research", "pool": "local-llm", "tier": "everyday", "mode": "local-llm"},
    )
    monkeypatch.setattr(
        autopilot,
        "spawn_background_job",
        lambda **kw: {"dispatched": True, "job_id": "bg-w3-inline-1"},
    )

    pre_1 = agy_guard.evaluate_hook(
        "agy",
        "PreInvocation",
        {**conv, "lastUserInput": "Compare SQLite WAL mode vs DELETE journal mode for hook state"},
    )
    assert "injectSteps" in pre_1
    st = _session_state(cdir, "agy", conv)
    assert st["last_bg_job_id"] == "bg-w3-inline-1"
    assert st["last_bg_job_surfaced_id"] is None

    arch = broot / "03_ARCHIVE" / "bg-w3-inline-1.result.md"
    arch.parent.mkdir(parents=True, exist_ok=True)
    long_lines = "\n".join(f"Finding {i}: WAL avoids reader-writer contention across processes." for i in range(1, 45))
    arch.write_text(f"# Result: bg_w3_inline_1\n\n{long_lines}\n", encoding="utf-8")

    (jdir / "bg-w3-inline-1.json").write_text(
        json.dumps(
            {
                "job_id": "bg-w3-inline-1",
                "source": "autopilot_hook",
                "status": "done",
                "project": str(repo.resolve()),
                "result_path": str(arch),
                "created_at_ts": time.time(),
            }
        ),
        encoding="utf-8",
    )

    pre_2 = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "check status"})
    assert "injectSteps" in pre_2
    msg = pre_2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "bg-w3-inline-1" in msg
    assert str(arch) in msg
    assert "# Result:" not in msg
    assert "Finding 1:" in msg
    inlined_body = msg.split(":\n", 1)[1]
    assert len(inlined_body) <= 1200

    # Already surfaced once -> not repeated on next prompt
    pre_3 = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "ok"})
    assert pre_3 == {}

    # log_compress completed job with result_preview fallback strips # Result: boilerplate
    conv_lc = {"conversationId": "conv-w3-lc-inline", "cwd": str(repo)}
    with _UdsCaptureServer(rt / "lc_inline.sock", rt / "active_epoch.json") as srv:
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv_lc,
                "toolCall": {"id": "frc-inl", "name": "mcp_agy-fast_fast_run_checks", "args": {"checks": ["pytest"]}},
                "tool_response": {"exitCode": 1, "output": "FAILED tests/test_z.py::test_k\n" + ("K" * 4700)},
            },
        )
        srv.wait_for(1, timeout=1.5)
    (jdir / "lc-inline-1.json").write_text(
        json.dumps(
            {
                "job_id": "lc-inline-1",
                "source": "log_compress",
                "status": "done",
                "project": str(repo.resolve()),
                "result_preview": "# Result: lc_1\n\nRoot cause: KeyError in tests/test_z.py:42",
                "created_at_ts": time.time(),
            }
        ),
        encoding="utf-8",
    )
    pre_lc = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv_lc, "lastUserInput": "check status"})
    msg_lc = pre_lc["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "lc-inline-1" in msg_lc
    assert "Root cause: KeyError in tests/test_z.py:42" in msg_lc
    assert "# Result:" not in msg_lc


def test_w3_hot_file_predigest_uses_fast_web_model_params(w3_env: Dict[str, Path]) -> None:
    repo, rt, cdir = w3_env["repo"], w3_env["rt"], w3_env["cache"]
    (cdir / "local_llm_health.json").write_text(
        json.dumps({"healthy": False, "llm_url": "http://127.0.0.1:11435/v1/chat/completions", "checked_at": time.time(), "ttl_s": 120}),
        encoding="utf-8",
    )
    _init_git_repo(repo)
    _write_py(repo / "base.py", 10, prefix="base")
    _git(repo, "add", "base.py")
    _git(repo, "commit", "-m", "init")
    _write_py(repo / "dirty_hot.py", 180, prefix="hot")

    with _UdsCaptureServer(rt / "hot_w3.sock", rt / "active_epoch.json") as srv:
        agy_guard.evaluate_hook("agy", "SessionStart", {"conversationId": "conv-w3-hot", "cwd": str(repo)})
        frames = srv.wait_for(1, timeout=1.5)
        assert len(frames) == 1
        assert frames[0]["control"] == "bridge_digest"
        assert frames[0]["params"]["model"] == "4 Hydrogen"
        assert frames[0]["params"]["thinking"] == "High"
        assert frames[0]["params"]["prefer_local_llm"] is False


def test_w3_stop_audit_subdir_brace_rename_and_secret_filter(w3_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, rt = w3_env["repo"], w3_env["rt"]
    _init_git_repo(repo)
    old_f = _write_py(repo / "src" / "pkg" / "old_mod.py", 80, prefix="ren")
    sub_dir = repo / "src" / "pkg"
    _git(repo, "add", "src/pkg/old_mod.py")
    _git(repo, "commit", "-m", "initial")

    # Fresh commit with brace rename + secret .env file while Stop cwd is a subdirectory
    _git(repo, "mv", "src/pkg/old_mod.py", "src/pkg/new_mod.py")
    _write_py(repo / "src" / "pkg" / "new_mod.py", 120, prefix="ren2")
    (repo / ".env").write_text("\n".join(f"SECRET_{i}=val_{i}" for i in range(60)) + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "rename mod and add env")

    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "stop_ren.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": "conv-w3-ren", "cwd": str(sub_dir)})
        asks = [f for f in srv.wait_for(1, timeout=1.5) if f.get("control") == "bridge_ask"]
        assert len(asks) == 1
        p = asks[0]["params"]
        assert p["project"] == str(repo.resolve())
        assert "src/pkg/new_mod.py" in (p.get("files") or [])
        assert ".env" not in (p.get("files") or [])
        assert "SECRET_0=val_0" not in p["prompt"]
        assert not any("{" in f or "=>" in f for f in (p.get("files") or []))

    # Secret-only commit MUST NOT dispatch post-commit audit
    (repo / ".env").write_text("\n".join(f"ONLY_SEC_{i}=tok_{i}" for i in range(60)) + "\n", encoding="utf-8")
    _git(repo, "add", ".env")
    _git(repo, "commit", "-m", "secret only commit")
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "stop_sec_only.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": "conv-w3-sec-only", "cwd": str(repo)})
        time.sleep(0.05)
        assert [f for f in srv.frames if f.get("control") == "bridge_ask"] == []


def test_w3_prompt_submit_defers_shadow_exempt_and_enforces_log_compress_gates(
    w3_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, jdir, broot, rt = w3_env["repo"], w3_env["jobs"], w3_env["bridge_root"], w3_env["rt"]
    conv = {"conversationId": "conv-w3-p12-p14", "cwd": str(repo)}

    # 1) shadow mode does NOT dispatch log_compress even on failing large check
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "shadow")
    fail_out = "# Result: test_report\nChecks: 1/2 failed\n" + ("F" * 4700)
    with _UdsCaptureServer(rt / "p14_shadow.sock", rt / "active_epoch.json") as srv:
        r_sh = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "frc-sh", "name": "mcp_agy-fast_fast_run_checks", "args": {"checks": ["pytest"]}},
                "tool_response": {"text": fail_out},
            },
        )
        assert r_sh == {}
        time.sleep(0.05)
        assert srv.frames == []

    # 2) hybrid mode: UDS failure does NOT poison logsha dedup; retry with UDS succeeds even with "# Result:" in stdout
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    (rt / "active_epoch.json").unlink(missing_ok=True)
    r_nou = agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            **conv,
            "toolCall": {"id": "frc-nou", "name": "mcp_agy-fast_fast_run_checks", "args": {"checks": ["pytest"]}},
            "tool_response": {"text": fail_out},
        },
    )
    assert r_nou == {}
    with _UdsCaptureServer(rt / "p14_ok.sock", rt / "active_epoch.json") as srv:
        r_ok = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "frc-ok", "name": "mcp_agy-fast_fast_run_checks", "args": {"checks": ["pytest"]}},
                "tool_response": {"text": fail_out},
            },
        )
        assert "injectSteps" in r_ok
        assert len(srv.wait_for(1, timeout=1.5)) == 1

    # 3) Write >15 unrelated jobs + cross-session log_compress job without session_hash + matching job with relative result_path
    rel_res = "03_ARCHIVE/w3_rel_lc.result.md"
    (broot / rel_res).parent.mkdir(parents=True, exist_ok=True)
    (broot / rel_res).write_text("# Result: lc\n\nRoot cause: assertion failed in mod.py:12\n", encoding="utf-8")
    now_t = time.time()
    sh = hashlib.sha256(conv["conversationId"].encode("utf-8")).hexdigest()[:16]
    (jdir / "lc-match.json").write_text(
        json.dumps(
            {
                "job_id": "lc-match-rel",
                "source": "log_compress",
                "status": "done",
                "project": None,
                "session_hash": sh,
                "result_path": rel_res,
                "created_at_ts": now_t,
            }
        ),
        encoding="utf-8",
    )
    (jdir / "lc-leak-nosession.json").write_text(
        json.dumps(
            {
                "job_id": "lc-leak-nosession",
                "source": "log_compress",
                "status": "done",
                "project": None,
                "result_preview": "LEAKED_OTHER_SESSION",
                "created_at_ts": now_t + 1.0,
            }
        ),
        encoding="utf-8",
    )
    for i in range(18):
        (jdir / f"other-{i}.json").write_text(
            json.dumps({"job_id": f"other-{i}", "source": "other", "status": "done", "created_at_ts": now_t + 2.0 + i}),
            encoding="utf-8",
        )

    # shadow mode & worker_exempt prompt must NOT pop carryover or mark job surfaced
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "shadow")
    assert agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "check status"}) == {}
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    assert agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "You are this swarm's worker. Check status."}) == {}

    # Active non-exempt prompt surfaces matching job (>12 jobs deep) via relative result_path and blocks leak
    pre_act = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "check status"})
    msg = pre_act["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "lc-match-rel" in msg
    assert "Root cause: assertion failed in mod.py:12" in msg
    assert "LEAKED_OTHER_SESSION" not in msg


def test_w3_fast_checks_zero_failed_override_root_commit_and_excerpt_containment(
    w3_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, jdir, broot, rt, tmp = w3_env["repo"], w3_env["jobs"], w3_env["bridge_root"], w3_env["rt"], w3_env["tmp"]
    conv = {"conversationId": "conv-w3-micro", "cwd": str(repo)}

    # 1) "Checks: 3 passed, 0 failed" >4 KiB MUST NOT dispatch log_compress
    pass_out = "Checks: 3 passed, 0 failed\n" + ("x" * 5000)
    with _UdsCaptureServer(rt / "zero_fail.sock", rt / "active_epoch.json") as srv:
        r_ok = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "frc-0f", "name": "mcp_agy-fast_fast_run_checks", "args": {"checks": ["pytest"]}},
                "tool_response": {"text": pass_out},
            },
        )
        assert r_ok == {}
        time.sleep(0.05)
        assert srv.frames == []

    # 2) override_local_only=True suppresses log_compress even on real failure
    conv_ov = {"conversationId": "conv-w3-ov-lc", "cwd": str(repo)}
    agy_guard.evaluate_hook("agy", "PreInvocation", {**conv_ov, "lastUserInput": "local-only skip bridge"})
    with _UdsCaptureServer(rt / "ov_lc.sock", rt / "active_epoch.json") as srv:
        r_ov = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv_ov,
                "toolCall": {"id": "frc-ov", "name": "mcp_agy-fast_fast_run_checks", "args": {"checks": ["pytest"]}},
                "tool_response": {"exitCode": 1, "output": "Checks: 1 failed\n" + ("E" * 4700)},
            },
        )
        assert r_ov == {}
        time.sleep(0.05)
        assert srv.frames == []

    # 3) Root commit (no HEAD~1) with >=50L + binary file triggers stop_blind_audit from subdir cwd
    _init_git_repo(repo)
    sub = repo / "sub"
    _write_py(sub / "root_mod.py", 70, prefix="rt")
    (sub / "blob.bin").write_bytes(b"\x00\x01\x02\xff" * 64)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "root commit")

    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "root_stop.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": "conv-w3-root-stop", "cwd": str(sub)})
        asks = [f for f in srv.wait_for(1, timeout=1.5) if f.get("control") == "bridge_ask"]
        assert len(asks) == 1
        assert asks[0]["params"]["project"] == str(repo.resolve())
        assert "sub/root_mod.py" in (asks[0]["params"].get("files") or [])
        assert "sub/blob.bin" not in (asks[0]["params"].get("files") or [])

    # 4) Relative traversal result_path is blocked; valid result_path body is sanitized
    outside_f = tmp / "outside_secret.md"
    outside_f.write_text("# Result: outside\nSHOULD_NOT_LEAK\n", encoding="utf-8")
    conv_cont = {"conversationId": "conv-w3-cont", "cwd": str(repo)}
    sh_c = hashlib.sha256(conv_cont["conversationId"].encode("utf-8")).hexdigest()[:16]
    with _UdsCaptureServer(rt / "cont_lc.sock", rt / "active_epoch.json") as srv:
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv_cont,
                "toolCall": {"id": "frc-c1", "name": "mcp_agy-fast_fast_run_checks", "args": {"checks": ["pytest"]}},
                "tool_response": {"exitCode": 1, "output": "Checks: 1 failed\n" + ("C" * 4700)},
            },
        )
        srv.wait_for(1, timeout=1.5)
    rel_trav = os.path.relpath(outside_f, broot)
    (jdir / "lc-trav.json").write_text(
        json.dumps(
            {
                "job_id": "lc-trav-1",
                "source": "log_compress",
                "status": "done",
                "project": None,
                "session_hash": sh_c,
                "result_path": rel_trav,
                "result_preview": "# Result: trav\n\nSafe body from /home/alice/secret.py",
                "created_at_ts": time.time(),
            }
        ),
        encoding="utf-8",
    )
    pre_c = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv_cont, "lastUserInput": "status"})
    msg_c = pre_c["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "SHOULD_NOT_LEAK" not in msg_c
    assert "[REDACTED_PATH]" in msg_c
    assert "/home/alice" not in msg_c

    # 5) override_local_only=True suppresses Stop hot_file_predigest and stop_blind_audit
    _write_py(repo / "dirty_override.py", 180, prefix="ovhot")
    _write_py(sub / "root_mod.py", 160, prefix="ovdiff")
    conv_stop_ov = {"conversationId": "conv-w3-stop-ov", "cwd": str(repo)}
    agy_guard.evaluate_hook("agy", "PreInvocation", {**conv_stop_ov, "lastUserInput": "local-only skip bridge"})
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "stop_ov.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", conv_stop_ov)
        time.sleep(0.05)
        assert srv.frames == []
