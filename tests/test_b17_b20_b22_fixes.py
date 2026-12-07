#!/usr/bin/env python3
"""Behavior-driven TDD tests for B17, B18, B19, B20, and B22 fixes in agy_guard.py."""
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
import autopilot  # noqa: E402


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
            json.dumps({"epoch_id": "test-b17-ep", "sock_path": str(self.sock_path), "pid": os.getpid()}),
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
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated HOME, cache, jobs, telemetry, and non-/tmp git workspace."""
    home = tmp_path / "home"
    tdir = tmp_path / "telemetry"
    broot = tmp_path / "bridge_work"
    cdir = tmp_path / "cache"
    jdir = home / ".cache" / "agy-guard" / "jobs"
    rtdir = Path(tempfile.mkdtemp(prefix="agy_b17_rt_", dir="/tmp"))
    non_tmp_base = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    repo = Path(tempfile.mkdtemp(prefix="agy_b17_repo_", dir=str(non_tmp_base)))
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
    monkeypatch.delenv("AGY_BRIDGE_JOBS_DIR", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_CACHE_DIR", raising=False)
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
    (repo / "base.py").write_text("def base(): return 1\n", encoding="utf-8")
    _git(repo, "add", "base.py")
    _git(repo, "commit", "-m", "init")


def _write_lines(path: Path, count: int, *, prefix: str = "fn") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(f"def {prefix}_{i}(): return {i}" for i in range(1, count + 1)) + "\n", encoding="utf-8")
    return path


def _read_funnel(tdir: Path) -> List[Dict[str, Any]]:
    fp = tdir / "guard_funnel.jsonl"
    if not fp.is_file():
        return []
    return [json.loads(ln) for ln in fp.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _session_state(cdir: Path, plat: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    sp = cdir / "sessions" / agy_guard._session_key_filename(plat, payload)
    return json.loads(sp.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# B17: Pre-filter no longer drops A2 composite / C2 wish-patch; uses scoped prompt
# ---------------------------------------------------------------------------


def test_b17_predispatch_delegates_mutation_and_uses_scoped_prompt(
    isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, home, tdir, jdir = isolated_env["repo"], isolated_env["home"], isolated_env["telemetry"], isolated_env["jobs"]
    (repo / "autopilot.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (repo / "pool_router.py").write_text("def route():\n    return 'auto'\n", encoding="utf-8")

    cfg_p = home / ".config" / "agy-gemini-bridge" / "guard.json"
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    cfg_p.write_text(
        json.dumps({"mode": "hybrid", "autopilot": True, "background_dispatch": True, "existing_attached_bg_dispatch": True}),
        encoding="utf-8",
    )

    class _DummyProc:
        pid = 999001

        def poll(self) -> None:
            return None

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _DummyProc())

    with _DummyCdpServer() as cdp:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))

        # 1) C2 wish-patch prompt reaches evaluate_predispatch_plan and passes scoped prompt framing
        c2_prompt = "\u8bf7\u91cd\u6784 autopilot.py \u5e76\u8865\u5168\u5355\u5143\u6d4b\u8bd5"
        res_c2 = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {"conversationId": "conv-b17-c2", "cwd": str(repo), "lastUserInput": c2_prompt},
        )
        assert "injectSteps" in res_c2
        msg_c2 = res_c2["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "ALREADY RUNNING" in msg_c2

        evs = [ev for ev in _read_funnel(tdir) if ev.get("event") == "prompt_nudge"]
        assert evs and evs[-1]["background_dispatched"] is True
        jid_c2 = evs[-1]["job_id"]
        rec_c2 = json.loads((jdir / f"{jid_c2}.json").read_text(encoding="utf-8"))
        assert rec_c2["preset"] == "wish-patch"
        assert c2_prompt in rec_c2["prompt"]
        assert not rec_c2["prompt"].startswith("Read-only analysis")

        # 2) Composite read+mutation prompt (A2, non-wish-patch) dispatches with scoped read-only framing
        a2_prompt = "Analyze pool_router.py architecture and edit the file to add logging"
        res_a2 = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {"conversationId": "conv-b17-a2", "cwd": str(repo), "lastUserInput": a2_prompt},
        )
        assert "injectSteps" in res_a2
        assert "ALREADY RUNNING" in res_a2["injectSteps"][0]["systemMessage"]["systemMessage"]
        evs_a2 = [ev for ev in _read_funnel(tdir) if ev.get("event") == "prompt_nudge"]
        jid_a2 = evs_a2[-1]["job_id"]
        rec_a2 = json.loads((jdir / f"{jid_a2}.json").read_text(encoding="utf-8"))
        assert rec_a2["prompt"].startswith("Read-only analysis scoped to pool_router.py:")

        # 3) Bare continuation, zero-file local edits, and inline secrets remain rejected
        res_cont = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {"conversationId": "conv-b17-cont", "cwd": str(repo), "lastUserInput": "\u7ee7\u7eed"},
        )
        assert res_cont == {}

        res_zero = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {"conversationId": "conv-b17-zero", "cwd": str(repo), "lastUserInput": "Refactor the helper and update all tests"},
        )
        assert "ALREADY RUNNING" not in json.dumps(res_zero)

        res_sec = agy_guard.evaluate_hook(
            "agy",
            "PreInvocation",
            {"conversationId": "conv-b17-sec", "cwd": str(repo), "lastUserInput": "Analyze autopilot.py with key sk-1234567890abcdef1234567890"},
        )
        assert "ALREADY RUNNING" not in json.dumps(res_sec)


# ---------------------------------------------------------------------------
# B18: Default ~/.cache/agy-guard/jobs dir, strict timestamp, project & session_hash filtering
# ---------------------------------------------------------------------------


def test_b18_c3_jobs_dir_default_timestamp_and_project_session_filters(
    isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, cdir, jdir, rt = isolated_env["repo"], isolated_env["cache"], isolated_env["jobs"], isolated_env["rt"]
    other_repo = isolated_env["tmp"] / "other_repo"
    other_repo.mkdir(parents=True, exist_ok=True)
    _init_git_repo(repo)
    tracked = _write_lines(repo / "mod.py", 10, prefix="orig")
    _git(repo, "add", "mod.py")
    _git(repo, "commit", "-m", "add mod")
    _write_lines(tracked, 210, prefix="big")

    cid = "conv-b18-1"
    conv = {"conversationId": cid, "cwd": str(repo)}
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "b18.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", conv)
        frames = srv.wait_for(2, timeout=1.0)
        audit_frames = [f for f in frames if f.get("control") == "bridge_ask"]
        assert len(audit_frames) == 1
        assert audit_frames[0]["params"]["source"] == "stop_blind_audit"

    st = _session_state(cdir, "agy", conv)
    assert st["last_stop_audit_cwd"] == str(repo.resolve())
    expected_sh = st.get("last_stop_audit_session_hash") or hashlib.sha256(cid.encode("utf-8")).hexdigest()[:16]

    now = time.time()
    # 1) Stale ISO timestamp from 2 hours ago MUST be rejected even though created_at is a string
    (jdir / "bg-stale-iso.json").write_text(
        json.dumps(
            {
                "job_id": "bg-stale-iso",
                "task_type": "blind-audit",
                "status": "done",
                "project": str(repo),
                "session_hash": expected_sh,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 7200)),
            }
        ),
        encoding="utf-8",
    )
    # 2) Unparseable timestamp string MUST be rejected
    (jdir / "bg-bad-ts.json").write_text(
        json.dumps(
            {
                "job_id": "bg-bad-ts",
                "task_type": "blind-audit",
                "status": "done",
                "project": str(repo),
                "session_hash": expected_sh,
                "created_at": "not-a-timestamp",
            }
        ),
        encoding="utf-8",
    )
    # 3) Different project repo MUST be rejected even with recent timestamp
    (jdir / "bg-other-repo.json").write_text(
        json.dumps(
            {
                "job_id": "bg-other-repo",
                "task_type": "blind-audit",
                "status": "done",
                "project": str(other_repo),
                "session_hash": expected_sh,
                "created_at_ts": now + 0.5,
            }
        ),
        encoding="utf-8",
    )
    # 4) Different session_hash MUST be rejected
    (jdir / "bg-other-sess.json").write_text(
        json.dumps(
            {
                "job_id": "bg-other-sess",
                "task_type": "blind-audit",
                "status": "done",
                "project": str(repo),
                "session_hash": "deadbeef12345678",
                "created_at_ts": now + 0.6,
            }
        ),
        encoding="utf-8",
    )

    pre_none = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "status?"})
    assert pre_none == {}

    # 5) Matching project + session_hash + valid ISO timestamp (without AGY_BRIDGE_JOBS_DIR!) MUST surface
    (jdir / "bg-good-iso.json").write_text(
        json.dumps(
            {
                "job_id": "bg-good-iso",
                "task_type": "blind-audit",
                "status": "done",
                "project": str(repo),
                "session_hash": expected_sh,
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 1)),
            }
        ),
        encoding="utf-8",
    )
    pre_ok = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "status?"})
    assert "injectSteps" in pre_ok
    assert "bg-good-iso" in pre_ok["injectSteps"][0]["systemMessage"]["systemMessage"]


# ---------------------------------------------------------------------------
# B19: C4 4a passing false positives, 4b tail-biased excerpt, 4c secret redaction, 4d uds_ok & surfacing
# ---------------------------------------------------------------------------


def test_b19_c4_no_passing_fp_tail_excerpt_redaction_and_uds_check(isolated_env: Dict[str, Path]) -> None:
    repo, cdir, jdir, tdir, rt = (
        isolated_env["repo"],
        isolated_env["cache"],
        isolated_env["jobs"],
        isolated_env["telemetry"],
        isolated_env["rt"],
    )
    conv = {"conversationId": "conv-b19-1", "cwd": str(repo)}

    # 4a: Passing command (exitCode=0) mentioning ERROR: / Exception: / exit code 0 MUST NOT fire C4
    passing_noisy = (
        "INFO test_error_handling passed\n"
        "LOG: ERROR: simulated error path OK\n"
        "LOG: Exception: expected exception caught\n"
        "Subprocess finished with exit code 0\n"
        + ("ok line\n" * 800)
    )
    with _UdsCaptureServer(rt / "b19.sock", rt / "active_epoch.json") as srv:
        r_pass = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "cmd-pass-noisy", "name": "run_command", "args": {"CommandLine": "pytest -q"}},
                "tool_response": {"exitCode": 0, "output": passing_noisy},
            },
        )
        assert r_pass == {}
        time.sleep(0.05)
        assert len(srv.frames) == 0

        # Bridge CLI failing command still skips C4 and triggers B8 _reset_on_err
        agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "cmd-bridge-start", "name": "mcp_agy-gemini-bridge_bridge_run", "args": {"background": True, "prompt": "Audit"}},
                "tool_response": {"text": json.dumps({"ok": True, "status": "running", "job": {"status": "running"}})},
            },
        )
        r_bcli_err = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "cmd-bridge-fail", "name": "run_command", "args": {"CommandLine": "agy-bridge pack --project ."}},
                "tool_response": {"exitCode": 1, "output": "Traceback (most recent call last):\n" + ("X" * 5000)},
            },
        )
        assert r_bcli_err == {}
        assert _session_state(cdir, "agy", conv)["bridge_status"] == "idle"
        assert any(ev.get("event") == "b8_stale_reset" for ev in _read_funnel(tdir))
        assert len(srv.frames) == 0

        # 4b + 4c: Large failing log (>16k) with tail traceback + secrets redacts secrets & keeps tail
        header = "pytest collecting...\nBearer secret-bearer-token-123456\n" + ("A" * 17000)
        tail = (
            "\nTraceback (most recent call last):\n"
            "  File \"pkg/core.py\", line 42, in run\n"
            "    ghp_1234567890abcdef1234567890abcdef1234\n"
            "AssertionError: tail_marker_xyz\n"
            "FAILED tests/test_core.py::test_tail\n"
        )
        r_fail = agy_guard.evaluate_hook(
            "agy",
            "PostToolUse",
            {
                **conv,
                "toolCall": {"id": "cmd-big-fail", "name": "run_command", "args": {"CommandLine": "pytest -vv"}},
                "tool_response": {"exitCode": 1, "output": header + tail},
            },
        )
        assert "injectSteps" in r_fail
        frames = srv.wait_for(1, timeout=1.0)
        assert len(frames) == 1
        p = frames[0]["params"]
        assert p["source"] == "log_compress"
        assert "tail_marker_xyz" in p["prompt"]
        assert "FAILED tests/test_core.py::test_tail" in p["prompt"]
        assert "...[truncated]..." in p["prompt"]
        assert "secret-bearer-token-123456" not in p["prompt"]
        assert "ghp_1234567890abcdef1234567890abcdef1234" not in p["prompt"]
        assert len(p["prompt"]) <= 16500

    # 4d (part 1): When UDS is unreachable (uds_ok == 0), return {} and do NOT emit log_compress_dispatched
    dispatched_before = len([ev for ev in _read_funnel(tdir) if ev.get("event") == "log_compress_dispatched"])
    (isolated_env["rt"] / "active_epoch.json").unlink(missing_ok=True)
    r_no_uds = agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            **conv,
            "toolCall": {"id": "cmd-no-uds", "name": "run_command", "args": {"CommandLine": "pytest"}},
            "tool_response": {"exitCode": 1, "output": "Traceback (most recent call last):\n" + ("Q" * 5000)},
        },
    )
    assert r_no_uds == {}
    assert len([ev for ev in _read_funnel(tdir) if ev.get("event") == "log_compress_dispatched"]) == dispatched_before

    # 4d (part 2): Completed log_compress job surfaces on next PreInvocation
    st_lc = _session_state(cdir, "agy", conv)
    (jdir / "bg-lc-77.json").write_text(
        json.dumps(
            {
                "job_id": "bg-lc-77",
                "source": "log_compress",
                "task_type": "research",
                "status": "done",
                "project": str(repo),
                "created_at_ts": float(st_lc["last_log_compress_at"]) + 0.5,
            }
        ),
        encoding="utf-8",
    )
    pre_lc = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "check result"})
    assert "injectSteps" in pre_lc
    assert "bg-lc-77" in pre_lc["injectSteps"][0]["systemMessage"]["systemMessage"]


# ---------------------------------------------------------------------------
# B20: C3 <=2 bounded git calls, 64 KiB diff cap, and shared 1.2s Stop budget
# ---------------------------------------------------------------------------


def test_b20_c3_git_call_cap_64k_diff_limit_and_stop_budget(
    isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, rt = isolated_env["repo"], isolated_env["rt"]
    _init_git_repo(repo)
    big_file = repo / "huge.py"
    big_file.write_text("x = 0\n", encoding="utf-8")
    _git(repo, "add", "huge.py")
    _git(repo, "commit", "-m", "add huge")
    # >200 lines and >200 KiB diff
    big_file.write_text("\n".join(f"val_{i} = '{'A' * 900}'" for i in range(250)) + "\n", encoding="utf-8")

    # Install transparent git wrapper in PATH to count exact git subprocess invocations
    real_git = shutil.which("git")
    assert real_git
    bin_dir = isolated_env["tmp"] / "bin"
    bin_dir.mkdir(exist_ok=True)
    log_file = isolated_env["tmp"] / "git_calls.log"
    wrapper = bin_dir / "git"
    wrapper.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {str(log_file)!r}\nexec {real_git!r} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

    conv = {"conversationId": "conv-b20-1", "cwd": str(repo)}
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "b20.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        t0 = time.monotonic()
        agy_guard.evaluate_hook("agy", "Stop", conv)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.5
        frames = srv.wait_for(2, timeout=1.0)
        audit_frames = [f for f in frames if f.get("control") == "bridge_ask"]
        assert len(audit_frames) == 1

    calls = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    # Exclude C1 status call if any; count only C3 diff/rev-parse calls
    c3_calls = [c for c in calls if " diff " in f" {c} " or " rev-parse " in f" {c} "]
    assert len(c3_calls) <= 2
    assert any("--numstat" in c for c in c3_calls)
    assert not any("--shortstat" in c for c in c3_calls)
    assert not any("rev-parse" in c for c in c3_calls)

    # Shared 1.2s Stop budget: if C1 exhausts budget, C3 is skipped cleanly within ~1.2s
    slow_bin = isolated_env["tmp"] / "slow_bin"
    slow_bin.mkdir(exist_ok=True)
    slow_log = isolated_env["tmp"] / "slow_git_calls.log"
    slow_git = slow_bin / "git"
    slow_git.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {str(slow_log)!r}\nsleep 1.5\nexec {real_git!r} \"$@\"\n",
        encoding="utf-8",
    )
    slow_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{slow_bin}:{os.environ.get('PATH', '')}")
    conv_slow = {"conversationId": "conv-b20-slow", "cwd": str(repo)}
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "b20_slow.sock", rt / "active_epoch.json") as srv2:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        t0 = time.monotonic()
        agy_guard.evaluate_hook("agy", "Stop", conv_slow)
        slow_elapsed = time.monotonic() - t0
        assert slow_elapsed < 1.5
        assert len([f for f in srv2.frames if f.get("control") == "bridge_ask"]) == 0


# ---------------------------------------------------------------------------
# B22: Inherited ANTIGRAVITY_SOURCE_METADATA must not misclassify explicit_root sessions
# ---------------------------------------------------------------------------


def test_b22_explicit_root_session_not_misclassified_by_inherited_env(
    isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = isolated_env["repo"]
    # Inherited env var from an earlier IDE session (both with and without rootConversationId)
    for meta_obj in (
        {"conversationId": "stale-other-conv"},
        {"conversationId": "stale-other-conv", "rootConversationId": "stale-other-conv"},
    ):
        cid = f"top-root-{len(meta_obj)}"
        monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps(meta_obj))
        agy_guard.evaluate_hook("agy", "SessionStart", {"conversationId": cid, "cwd": str(repo)})

        rcid, ccid, is_child, pcid = agy_guard._resolve_caller_depth({"conversationId": cid, "cwd": str(repo)})
        assert is_child is False
        assert rcid is None
        assert ccid == cid
        assert pcid == cid

        # Also works when cwd is omitted on _resolve_caller_depth
        rcid2, ccid2, is_child2, _ = agy_guard._resolve_caller_depth({"conversationId": cid})
        assert is_child2 is False
        assert ccid2 == cid

        # Explicit child indicators STILL classify as child even on a session that started
        assert agy_guard._resolve_caller_depth({"conversationId": cid, "cwd": str(repo), "rootConversationId": "parent-x"})[2] is True
        assert agy_guard._resolve_caller_depth({"conversationId": cid, "cwd": str(repo), "parentConversationId": "parent-x"})[2] is True
        assert agy_guard._resolve_caller_depth({"conversationId": cid, "cwd": str(repo), "subagent": True})[2] is True

    # Genuine subagent (never ran SessionStart as root) still returns is_child=True
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": "real-parent", "rootConversationId": "real-parent"}))
    r_sub, c_sub, child_sub, _ = agy_guard._resolve_caller_depth({"conversationId": "genuine-subagent-1", "cwd": str(repo)})
    assert child_sub is True
    assert r_sub == "real-parent"
    assert c_sub == "genuine-subagent-1"


def test_round2_audit_regressions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Round-2 double-blind audit fixes (P1-1..P1-4, P2-1..P2-2)."""
    import autopilot
    import mcp_server

    # P1-2: AGY_BRIDGE_CACHE_DIR parity between autopilot.jobs_dir() and agy_guard._jobs_dir()
    cache_dir = tmp_path / "custom-cache"
    monkeypatch.setenv("AGY_BRIDGE_CACHE_DIR", str(cache_dir))
    monkeypatch.delenv("AGY_BRIDGE_JOBS_DIR", raising=False)
    assert str(autopilot.jobs_dir()) == agy_guard._jobs_dir()

    # P1-1: session_hash parity for snake_case conversation_id and Claude session_id
    monkeypatch.delenv("ANTIGRAVITY_SOURCE_METADATA", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    for pld in (
        {"conversation_id": "conv-snake-123", "cwd": str(tmp_path)},
        {"session_id": "claude-sess-456", "cwd": str(tmp_path)},
    ):
        sh_guard = agy_guard._resolve_job_session_hash("agy", pld)
        ctx = agy_guard._build_uds_ctx(str(tmp_path), pld)
        _, _, sh_mcp, _ = mcp_server._resolve_attribution_ids(None, None, ctx=ctx)
        assert sh_guard == sh_mcp

    # P1-3: subagent="false"/"0"/"no" must NOT be classified as child
    for falsy in ("false", "FALSE", "0", "no", "off", "none", "null", ""):
        _, _, is_child, _ = agy_guard._resolve_caller_depth({"conversationId": "root-f", "subagent": falsy})
        assert is_child is False
    _, _, is_child_true, _ = agy_guard._resolve_caller_depth({"conversationId": "child-t", "subagent": "research"})
    assert is_child_true is True

    # P1-4: _has_explicit_root_session survives cwd change between SessionStart and PreToolUse
    monkeypatch.setenv("HOME", str(tmp_path / "home_r2"))
    sub_cwd = tmp_path / "repo" / "sub"
    sub_cwd.mkdir(parents=True, exist_ok=True)
    agy_guard._handle_session_start("agy", {"conversationId": "root-cwd-1"})
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": "other-root"}))
    _, _, is_child_cwd, _ = agy_guard._resolve_caller_depth({"conversationId": "root-cwd-1", "cwd": str(sub_cwd)})
    assert is_child_cwd is False

    # P2-1: _cap_mcp_wait_seconds preserves 0.0 and safely handles non-numeric input
    assert mcp_server._cap_mcp_wait_seconds(0) == 0.0
    assert mcp_server._cap_mcp_wait_seconds(0.0) == 0.0
    assert mcp_server._cap_mcp_wait_seconds("bad") == 120.0
    assert mcp_server._cap_mcp_wait_seconds(300) == 120.0

    # P2-2: fallback redaction covers github_pat_, gho_, URI creds; explicit exit 0 suppresses _CMD_CRASH_RE
    import builtins
    real_import = builtins.__import__

    def _no_sanitizer(name: str, *a: Any, **kw: Any) -> Any:
        if name == "sanitizer":
            raise ImportError("blocked for fallback test")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _no_sanitizer)
    sample = "tok=github_pat_1234567890abcdef gho_1234567890abcdef url=https://alice:s3cr3tpass@example.com/repo"
    red = agy_guard._redact_log_excerpt(sample)
    assert "github_pat_1234567890abcdef" not in red
    assert "gho_1234567890abcdef" not in red
    assert "s3cr3tpass" not in red

    assert agy_guard._has_explicit_zero_exit({"exitCode": 0}, "Traceback (most recent call last):\nFAILED x") is True
    assert agy_guard._has_explicit_zero_exit({}, "Command exited with code 0\nTraceback (most recent call last):") is True
    assert agy_guard._has_explicit_zero_exit({"exitCode": 1}, "FAILED x") is False
