#!/usr/bin/env python3
"""Behavior-driven TDD tests for B24a (C4 log_compress) and B25 (Stop cwd fallback)."""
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

for _p in (REPO_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import _bridge_util  # noqa: E402
import agy_guard  # noqa: E402


class _UdsCaptureServer:
    """Real AF_UNIX stream server capturing UDS frames."""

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
            json.dumps({"epoch_id": "test-b24-b25", "sock_path": str(self.sock_path), "pid": os.getpid()}),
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
def guard_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated guard environment with non-git home and external git repo."""
    home = tmp_path / "home_nongit"
    tdir = tmp_path / "telemetry"
    broot = tmp_path / "bridge_work"
    cdir = tmp_path / "cache"
    jdir = tmp_path / "jobs"
    rtdir = Path(tempfile.mkdtemp(prefix="agy_b24_rt_", dir="/tmp"))
    non_tmp_base = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    repo = Path(tempfile.mkdtemp(prefix="agy_b25_repo_", dir=str(non_tmp_base)))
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


def _write_lines(path: Path, count: int, *, prefix: str = "fn") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"def {prefix}_{i}(): return {i}" for i in range(1, count + 1)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _init_git_repo(repo: Path) -> Path:
    _git(repo, "init")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "CI Runner")
    tracked = _write_lines(repo / "mod.py", 10, prefix="orig")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "init")
    return tracked


def _session_state(cdir: Path, plat: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    sp = cdir / "sessions" / agy_guard._session_key_filename(plat, payload)
    if not sp.is_file():
        return {}
    return json.loads(sp.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# B24a: C4 log_compress omits project & sets bounded timeout_seconds
# ---------------------------------------------------------------------------


def test_b24a_log_compress_omits_project_sets_timeouts_and_surfaces_hint(guard_env: Dict[str, Path]) -> None:
    home, cdir, jdir, rt = guard_env["home"], guard_env["cache"], guard_env["jobs"], guard_env["rt"]
    cid = "conv-b24a-1"
    conv = {"conversationId": cid, "cwd": str(home)}

    med_fail = "Traceback (most recent call last):\n  File \"a.py\", line 10, in f\nAssertionError: boom\n" + ("E" * 6000)
    big_fail = "FAILED tests/test_big.py::test_z\n" + ("Z" * 18000)

    with _UdsCaptureServer(rt / "b24a.sock", rt / "active_epoch.json") as srv:
        r1 = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "cmd-b24-1", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
                "tool_response": {"exitCode": 1, "output": med_fail},
            },
        )
        assert "injectSteps" in r1
        r2 = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "cmd-b24-2", "name": "run_command", "args": {"CommandLine": "pytest -vv"}},
                "tool_response": {"exitCode": 1, "output": big_fail},
            },
        )
        assert "injectSteps" in r2
        frames = srv.wait_for(2, timeout=1.5)
        assert len(frames) == 2

    p_loc = frames[0]["params"]
    assert p_loc["mode"] == "local-llm"
    assert p_loc["source"] == "log_compress"
    assert "project" not in p_loc
    assert p_loc.get("timeout_seconds") == 60
    assert frames[0]["context"]["cwd"] == str(home.resolve())

    p_web = frames[1]["params"]
    assert p_web["mode"] == "auto"
    assert p_web["model"] == "4 Hydrogen"
    assert p_web["thinking"] == "High"
    assert p_web["source"] == "log_compress"
    assert "project" not in p_web
    assert p_web.get("timeout_seconds") == 120

    sh = hashlib.sha256(cid.encode("utf-8")).hexdigest()[:16]
    # Wrong session_hash job with project=None must NOT surface
    (jdir / "lc-other.json").write_text(
        json.dumps({
            "job_id": "lc-other",
            "source": "log_compress",
            "status": "done",
            "project": None,
            "session_hash": "deadbeefdeadbeef",
            "created_at_ts": time.time(),
        }),
        encoding="utf-8",
    )
    # Matching session_hash job with project=None MUST surface
    (jdir / "lc-match.json").write_text(
        json.dumps({
            "job_id": "lc-match-42",
            "source": "log_compress",
            "status": "done",
            "project": None,
            "session_hash": sh,
            "created_at_ts": time.time(),
        }),
        encoding="utf-8",
    )
    pre_next = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "check status"})
    assert "injectSteps" in pre_next
    msg = pre_next["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "lc-match-42" in msg and "log-compression" in msg


# ---------------------------------------------------------------------------
# B25: Stop hook fallback to last_git_cwd / last_cwd
# ---------------------------------------------------------------------------


def test_b25_pretooluse_read_in_git_repo_and_stop_without_cwd_triggers_c1_c3(
    guard_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    home, repo, cdir, rt = guard_env["home"], guard_env["repo"], guard_env["cache"], guard_env["rt"]
    tracked = _init_git_repo(repo)
    _write_lines(tracked, 220, prefix="big_edit")
    _write_lines(repo / "hot_extra.py", 180, prefix="hot")

    cid = "conv-b25-read"
    pre_res = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "conversationId": cid,
            "cwd": str(home),
            "toolCall": {"id": "rd-1", "name": "read_file", "args": {"AbsolutePath": str(tracked), "StartLine": 1, "EndLine": 40}},
        },
    )
    assert pre_res == {"decision": "allow"}

    st = _session_state(cdir, "agy", {"conversationId": cid, "cwd": str(home)})
    assert st.get("last_cwd") == str(home.resolve())
    assert st.get("last_git_cwd") == str(repo.resolve())

    # Stop arrives with NO cwd (even while process cwd is non-git home or another repo)
    monkeypatch.chdir(home)
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "b25_read.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": cid})
        frames = srv.wait_for(3, timeout=1.5)

    digests = [f for f in frames if f.get("control") == "bridge_digest"]
    audits = [f for f in frames if f.get("control") == "bridge_ask"]
    assert len(digests) == 2
    assert all(f["params"]["project"] == str(repo.resolve()) for f in digests)
    assert len(audits) == 1
    assert audits[0]["params"]["project"] == str(repo.resolve())
    assert audits[0]["params"]["task_type"] == "blind-audit"


def test_b25_posttooluse_cd_command_and_stop_with_nongit_home_cwd(
    guard_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    home, repo, cdir, rt = guard_env["home"], guard_env["repo"], guard_env["cache"], guard_env["rt"]
    tracked = _init_git_repo(repo)
    _write_lines(tracked, 220, prefix="cmd_edit")

    cid = "conv-b25-cmd"
    agy_guard.evaluate_hook("agy", "SessionStart", {"conversationId": cid, "cwd": str(home)})
    agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            "conversationId": cid,
            "cwd": str(home),
            "toolCall": {"id": "cmd-cd-1", "name": "run_command", "args": {"CommandLine": f"cd {repo} && pytest -q"}},
            "tool_response": {"exitCode": 0, "output": "1 passed"},
        },
    )

    st = _session_state(cdir, "agy", {"conversationId": cid, "cwd": str(home)})
    assert st.get("last_cwd") == str(home.resolve())
    assert st.get("last_git_cwd") == str(repo.resolve())

    # Stop arrives with explicit non-git $HOME cwd -> still falls back to last_git_cwd
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "b25_cmd.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": cid, "cwd": str(home)})
        frames = srv.wait_for(2, timeout=1.5)

    digests = [f for f in frames if f.get("control") == "bridge_digest"]
    audits = [f for f in frames if f.get("control") == "bridge_ask"]
    assert len(digests) == 1
    assert digests[0]["params"]["project"] == str(repo.resolve())
    assert len(audits) == 1
    assert audits[0]["params"]["project"] == str(repo.resolve())


def test_b25_stop_without_cwd_when_os_getcwd_differs_from_session_cwd(
    guard_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    home, repo, rt = guard_env["home"], guard_env["repo"], guard_env["rt"]
    tracked = _init_git_repo(repo)
    _write_lines(tracked, 210, prefix="diff_cwd")

    cid = "conv-b25-diffproc"
    agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "conversationId": cid,
            "cwd": str(home),
            "toolCall": {"id": "rd-diff-1", "name": "read_file", "args": {"path": str(tracked), "StartLine": 1, "EndLine": 30}},
        },
    )

    # Even if Stop executes from another directory (e.g. REPO_ROOT) with no cwd in payload,
    # it must resolve the session's last_git_cwd rather than running against os.getcwd().
    monkeypatch.chdir(REPO_ROOT)
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "b25_diff.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": cid})
        frames = srv.wait_for(2, timeout=1.5)

    audits = [f for f in frames if f.get("control") == "bridge_ask"]
    assert len(audits) == 1
    assert audits[0]["params"]["project"] == str(repo.resolve())


def test_b25_deleted_last_git_cwd_gracefully_skips(guard_env: Dict[str, Path]) -> None:
    home, repo = guard_env["home"], guard_env["repo"]
    tracked = _init_git_repo(repo)
    cid = "conv-b25-deleted"
    agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "conversationId": cid,
            "cwd": str(home),
            "toolCall": {"id": "rd-del-1", "name": "read_file", "args": {"path": str(tracked), "StartLine": 1, "EndLine": 20}},
        },
    )
    shutil.rmtree(repo)
    res = agy_guard.evaluate_hook("agy", "Stop", {"conversationId": cid, "cwd": str(home)})
    assert res == {}


def test_b26_posttooluse_archive_result_read_on_idle_session_does_not_crash(guard_env: Dict[str, Path]) -> None:
    home, broot = guard_env["home"], guard_env["bridge_root"]
    arch_file = broot / "03_ARCHIVE" / "t_idle" / "t_idle.result.md"
    arch_file.parent.mkdir(parents=True, exist_ok=True)
    arch_file.write_text("# Result\nOK\n", encoding="utf-8")

    res = agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            "conversationId": "conv-b26-idle",
            "cwd": str(home),
            "toolCall": {"id": "rd-arch-idle", "name": "read_file", "args": {"Path": str(arch_file)}},
            "tool_response": {"output": "# Result\nOK\n"},
        },
    )
    assert res == {}


def test_stop_blind_audit_skips_when_heavy_slots_busy_and_honors_cfg_model(
    guard_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import autopilot  # noqa: E402

    repo, rt, broot = guard_env["repo"], guard_env["rt"], guard_env["bridge_root"]
    tracked = _init_git_repo(repo)
    _write_lines(tracked, 220, prefix="busy_edit")

    # Lock all heavy slots so heavy_all_busy=True
    sdir = broot / "00_STATE" / "browser_slots"
    sdir.mkdir(parents=True, exist_ok=True)
    import fcntl as _fcntl

    locks = []
    try:
        for i in range(4):
            fd = os.open(str(sdir / f"heavy_{i}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            locks.append(fd)
        with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "b_heavy.sock", rt / "active_epoch.json") as srv:
            monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
            dispatched = agy_guard._maybe_dispatch_stop_blind_audit(
                "agy",
                str(repo),
                {"p1_stop_blind_audit": True, "autopilot": True, "default_heavy_model": "4 Neon", "default_heavy_thinking": "XHigh"},
                {"conversationId": "conv-stop-busy", "cwd": str(repo)},
                "hybrid",
            )
            assert dispatched is False
            time.sleep(0.05)
            assert len(srv.frames) == 0
    finally:
        for fd in locks:
            _fcntl.flock(fd, _fcntl.LOCK_UN)
            os.close(fd)

    # Once heavy slots are free, dispatch succeeds and reads cfg default_heavy_model/thinking
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "b_free.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        dispatched_ok = agy_guard._maybe_dispatch_stop_blind_audit(
            "agy",
            str(repo),
            {"p1_stop_blind_audit": True, "autopilot": True, "default_heavy_model": "4 Neon", "default_heavy_thinking": "XHigh"},
            {"conversationId": "conv-stop-free", "cwd": str(repo)},
            "hybrid",
        )
        assert dispatched_ok is True
        frames = srv.wait_for(1, timeout=1.5)
        assert len(frames) == 1
        assert frames[0]["params"]["model"] == "4 Neon"
        assert frames[0]["params"]["thinking"] == "XHigh"
        assert autopilot.are_all_browser_slots_busy(is_heavy=True) is False
