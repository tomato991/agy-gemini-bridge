#!/usr/bin/env python3
"""Offline tests for Wave 4: Worktree-Safe M2, Smart Routing, Post-Commit Ranking, Bugfixes, and Sidecar Audit Surfacing."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for _p in (str(_ROOT), str(_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import _bridge_util  # noqa: E402
import agy_guard  # noqa: E402
import autopilot  # noqa: E402
import mcp_server  # noqa: E402
import pool_router  # noqa: E402


def _git(cwd: Path, *args: str, env_extra: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Wave4 Tester")


def _write_py(path: Path, lines: int, prefix: str = "fn") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = [f"def {prefix}_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(1, max(2, lines // 2) + 1)]
    path.write_text("".join(body), encoding="utf-8")
    return path


class _UdsCaptureServer:
    def __init__(self, sock_path: Path, epoch_path: Path) -> None:
        self.sock_path = sock_path
        self.epoch_path = epoch_path
        self.frames: List[Dict[str, Any]] = []
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None

    def __enter__(self) -> "_UdsCaptureServer":
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            self.sock_path.unlink()
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.bind(str(self.sock_path))
        self._sock.listen(16)
        self._sock.settimeout(0.05)
        self.epoch_path.write_text(json.dumps({"sock_path": str(self.sock_path)}), encoding="utf-8")
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                frm = _bridge_util.uds_read_frame(conn)
                if frm is not None:
                    with self._lock:
                        self.frames.append(frm)

    def wait_for(self, count: int, timeout: float = 1.5) -> List[Dict[str, Any]]:
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            with self._lock:
                if len(self.frames) >= count:
                    return list(self.frames)
            time.sleep(0.02)
        with self._lock:
            return list(self.frames)

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
        if self._thread is not None:
            self._thread.join(timeout=1.0)


class _DummyCdpServer:
    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self._sock.settimeout(0.05)
        self.port = int(self._sock.getsockname()[1])
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                with contextlib.suppress(OSError):
                    conn.recv(1024)
                    body = b'{"Browser":"Chrome/120.0"}'
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                        + str(len(body)).encode("ascii")
                        + b"\r\n\r\n"
                        + body
                    )

    def __enter__(self) -> "_DummyCdpServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        with contextlib.suppress(OSError):
            self._sock.close()
        self._thread.join(timeout=1.0)


@pytest.fixture()
def w4_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    home = tmp_path / "home"
    broot = tmp_path / "bridge"
    cache = tmp_path / "cache"
    tdir = tmp_path / "telemetry"
    rt = tmp_path / "runtime"
    repo = tmp_path / "repo"
    for d in (home, broot, cache, tdir, rt, repo):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(cache))
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(cache / "jobs"))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_BRIDGE_RUNTIME_DIR", str(rt))
    monkeypatch.setenv("AGY_MCP_ACTIVE_EPOCH_FILE", str(rt / "active_epoch.json"))
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache / "local_llm_health.json"))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.delenv("AGY_DISABLE_BRIDGE_GUARD_HOOK", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_INTERNAL_CALL", raising=False)
    cfg_p = home / ".config" / "agy-gemini-bridge" / "guard.json"
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    cfg_p.write_text(json.dumps({"mode": "hybrid", "autopilot": True, "m2_max_bg_web_tabs": 2}), encoding="utf-8")
    return {"tmp": tmp_path, "home": home, "bridge_root": broot, "cache": cache, "telemetry": tdir, "rt": rt, "repo": repo}


def _read_funnel(tdir: Path) -> List[Dict[str, Any]]:
    fp = tdir / "guard_funnel.jsonl"
    if not fp.is_file():
        return []
    return [json.loads(ln) for ln in fp.read_text(encoding="utf-8").splitlines() if ln.strip()]


# ---------------------------------------------------------------------------
# 4a. Worktree-Safe M2 & Directory Expansion
# ---------------------------------------------------------------------------


def test_4a_worktree_safe_m2_shared_cache_boundary_and_dir_fallback(w4_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    tmp, broot, repo, rt = w4_env["tmp"], w4_env["bridge_root"], w4_env["repo"], w4_env["rt"]
    _init_git_repo(repo)
    base_mod = _write_py(repo / "pkg" / "mod.py", 270, prefix="base")
    _git(repo, "add", "pkg/mod.py")
    _git(repo, "commit", "-m", "init")

    wt_dir = tmp / "repo-wt-1"
    _git(repo, "worktree", "add", "-b", "swarm/w4/test", str(wt_dir))
    wt_mod = wt_dir / "pkg" / "mod.py"
    assert wt_mod.is_file()

    # Pre-seed digest cache keyed by normalized rel path (pkg/mod.py) from main checkout
    sha = hashlib.sha256(base_mod.read_bytes()).hexdigest()
    dkey = pool_router.compute_digest_key({"pkg/mod.py": sha})
    dp_rel = f"04_SNAPSHOTS/digests/{dkey[:16]}.md"
    (broot / dp_rel).parent.mkdir(parents=True, exist_ok=True)
    (broot / dp_rel).write_text("# Result: pkg/mod.py\nInvariant: worktree cache hit\n", encoding="utf-8")

    # Unrelated repo + secret file inside worktree must be rejected
    other_repo = tmp / "unrelated_repo"
    _init_git_repo(other_repo)
    other_mod = _write_py(other_repo / "pkg" / "evil.py", 280, prefix="evil")
    (wt_dir / ".env").write_text("SECRET_TOKEN=12345\n" * 160, encoding="utf-8")
    outside_py = _write_py(tmp / "outside_plain.py", 280, prefix="plain")

    cid = "coord-w4-4a"
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": cid, "rootConversationId": cid}))

    # Both swarm(add) and invoke_subagent extract worktree paths and reject unrelated/secret paths
    for tool_name, brief_key in (("swarm", "brief"), ("invoke_subagent", "Prompt")):
        tool_input: Dict[str, Any] = (
            {"action": "add", "name": "core-wt", "workspace": "share"}
            if tool_name == "swarm"
            else {"TypeName": "general", "Model": "gemini-4-hydrogen-high"}
        )
        tool_input[brief_key] = (
            f"Refactor {wt_mod}, ignore {other_mod}, {outside_py}, {wt_dir / '.env'}, "
            f"and {wt_dir / '..' / 'outside_plain.py'}"
        )
        res = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"cwd": str(repo), "conversationId": cid, "rootConversationId": cid, "tool_use_id": f"4a-{tool_name}", "tool_name": tool_name, "tool_input": tool_input},
        )
        assert res["decision"] == "allow"
        updated = res["overwrite"][brief_key]
        assert "VERIFIED FILE MAP" in updated
        footer_only = updated.split("VERIFIED FILE MAP", 1)[1]
        assert "pkg/mod.py" in footer_only
        assert "worktree cache hit" in footer_only
        assert "evil.py" not in footer_only
        assert "outside_plain.py" not in footer_only
        assert ".env" not in footer_only

    # Uncached worktree file dispatches with wt_root as project and normalized rel path
    wt_uncached = _write_py(wt_dir / "pkg" / "uncached_wt.py", 270, prefix="unc")
    with _UdsCaptureServer(rt / "4a.sock", rt / "active_epoch.json") as srv:
        res_u = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "cwd": str(repo),
                "conversationId": cid,
                "rootConversationId": cid,
                "tool_use_id": "4a-unc",
                "tool_name": "swarm",
                "tool_input": {"action": "add", "name": "core-wt2", "workspace": "share", "brief": f"Edit {wt_uncached}"},
            },
        )
        frames = srv.wait_for(1, timeout=1.5)
        assert len(frames) == 1
        assert frames[0]["params"]["files"] == ["pkg/uncached_wt.py"]
        assert Path(frames[0]["params"]["project"]).resolve() == wt_dir.resolve()
        assert "VERIFIED FILE MAP" in res_u["overwrite"]["brief"]

    # Directory/module fallback: 0 explicit files, mentions existing subdir, skips <=250L, node_modules, .env, depth>=3
    mod_dir = repo / "services" / "auth"
    _write_py(mod_dir / "small.py", 80, prefix="sm")
    _write_py(mod_dir / "node_modules" / "skip_nm.py", 320, prefix="nm")
    (mod_dir / "secret.pem").write_text("KEY\n" * 300, encoding="utf-8")
    _write_py(mod_dir / "d1" / "d2" / "d3" / "too_deep.py", 320, prefix="deep")
    _write_py(mod_dir / "d1" / "d2" / "mid_ok.py", 260, prefix="mid")
    _write_py(mod_dir / "big_a.py", 340, prefix="biga")
    _write_py(mod_dir / "big_b.py", 300, prefix="bigb")

    t_start = time.monotonic()
    with _UdsCaptureServer(rt / "4a_dir.sock", rt / "active_epoch.json") as srv2:
        res_dir = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "cwd": str(repo),
                "conversationId": cid,
                "rootConversationId": cid,
                "tool_use_id": "4a-dir",
                "tool_name": "swarm",
                "tool_input": {"action": "add", "name": "core-dir", "workspace": "share", "brief": "Audit services/auth module invariants"},
            },
        )
        elapsed_ms = (time.monotonic() - t_start) * 1000.0
        srv2.wait_for(1, timeout=1.5)
    assert elapsed_ms < 250.0
    fb_txt = res_dir["overwrite"]["brief"]
    assert "services/auth/big_a.py" in fb_txt
    assert "services/auth/big_b.py" in fb_txt
    assert "services/auth/d1/d2/mid_ok.py" in fb_txt
    assert "small.py" not in fb_txt
    assert "skip_nm.py" not in fb_txt
    assert "secret.pem" not in fb_txt
    assert "too_deep.py" not in fb_txt


# ---------------------------------------------------------------------------
# 4b. Smart M2 Routing, Dynamic P0-Preserving Slot Borrow & Concurrent Dedup
# ---------------------------------------------------------------------------


def test_4b_smart_routing_dynamic_slot_borrow_dedup_and_exec_workers(w4_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    broot, repo, rt, cache = w4_env["bridge_root"], w4_env["repo"], w4_env["rt"], w4_env["cache"]
    cid = "coord-w4-4b"
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": cid, "rootConversationId": cid}))

    # Executor max_workers bumped to 3
    ex = mcp_server._get_bg_digest_executor()
    assert getattr(ex, "_max_workers", None) == 3

    # Create 4 uncached files: 1 small (<=1800 tok) and 3 large (>1800 tok)
    small_f = _write_py(repo / "pkg" / "small_u.py", 260, prefix="sm")
    small_f.write_text("def sm():\n    return 1\n" * 60, encoding="utf-8")  # ~1500 bytes <= 1800 tok
    large_files = []
    for i in range(4):
        lf = repo / "pkg" / f"large_{i}.py"
        lf.write_text(f"def large_{i}(val: int) -> int:\n    return val + {i}\n" * 160, encoding="utf-8")  # >7200 bytes > 1800 tok
        large_files.append(lf)

    # 1) Small file with healthy local LLM -> prefer_local_llm=True and Web model omitted
    health_p = cache / "local_llm_health.json"
    health_p.write_text(
        json.dumps({"healthy": True, "llm_url": "http://127.0.0.1:11435/v1/chat/completions", "checked_at": time.time(), "ttl_s": 120}),
        encoding="utf-8",
    )

    with _UdsCaptureServer(rt / "4b_loc.sock", rt / "active_epoch.json") as srv:
        missed_mix = [
            ("pkg/small_u.py", hashlib.sha256(small_f.read_bytes()).hexdigest(), small_f.stat().st_size),
            ("pkg/large_0.py", hashlib.sha256(large_files[0].read_bytes()).hexdigest(), large_files[0].stat().st_size),
        ]
        assert agy_guard._fire_and_forget_uds_digest(str(repo), missed_mix, {"conversationId": cid}, max_tabs=2) is True
        frames = srv.wait_for(2, timeout=1.5)
    by_f = {f["params"]["files"][0]: f["params"] for f in frames}
    assert by_f["pkg/small_u.py"]["prefer_local_llm"] is True
    assert "model" not in by_f["pkg/small_u.py"]
    assert by_f["pkg/large_0.py"]["prefer_local_llm"] is False
    assert by_f["pkg/large_0.py"]["model"] == "4 Hydrogen"
    assert by_f["pkg/large_0.py"]["thinking"] == "High"

    # 2) Concurrent dedup: repeating same (rel, sha) within 120s TTL sends 0 frames
    with _UdsCaptureServer(rt / "4b_dup.sock", rt / "active_epoch.json") as srv_dup:
        assert agy_guard._fire_and_forget_uds_digest(str(repo), missed_mix, {"conversationId": cid}, max_tabs=2) is False
        time.sleep(0.05)
        assert srv_dup.frames == []

    # Clear inflight for slot borrow tests
    (cache / "m2_inflight.json").unlink(missing_ok=True)

    # 3) Dynamic slot borrow: 4 free slots & 0 heavy_busy -> borrows 3 tabs (reserving 1 P0 slot)
    with _UdsCaptureServer(rt / "4b_borrow3.sock", rt / "active_epoch.json") as srv3:
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "cwd": str(repo),
                "conversationId": cid,
                "rootConversationId": cid,
                "tool_use_id": "4b-borrow3",
                "tool_name": "swarm",
                "tool_input": {
                    "action": "add",
                    "name": "core-b3",
                    "workspace": "share",
                    "brief": "Audit pkg/large_0.py, pkg/large_1.py, pkg/large_2.py, pkg/large_3.py",
                },
            },
        )
        frames3 = srv3.wait_for(3, timeout=1.5)
        time.sleep(0.05)
        assert len(srv3.frames) == 3
        assert all(f["params"].get("m2_max_bg_web_tabs") == 3 for f in frames3)

    # 4) Lock 3 of 4 slots -> free_slots == 1 -> ALWAYS reserves 1 slot for P0 -> borrows 0
    (cache / "m2_inflight.json").unlink(missing_ok=True)
    sdir = broot / "00_STATE" / "browser_slots"
    sdir.mkdir(parents=True, exist_ok=True)
    fds = []
    try:
        for i in range(3):
            fd = os.open(str(sdir / f"slot_{i}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fds.append(fd)
        with _UdsCaptureServer(rt / "4b_p0res.sock", rt / "active_epoch.json") as srv_p0:
            agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "cwd": str(repo),
                    "conversationId": cid,
                    "rootConversationId": cid,
                    "tool_use_id": "4b-p0res",
                    "tool_name": "swarm",
                    "tool_input": {"action": "add", "name": "core-p0", "workspace": "share", "brief": "Audit pkg/large_0.py, pkg/large_1.py"},
                },
            )
            time.sleep(0.05)
            assert srv_p0.frames == []
    finally:
        for fd in fds:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


# ---------------------------------------------------------------------------
# 4c. Post-Commit stop_blind_audit Real Diff + Code-First Ranking
# ---------------------------------------------------------------------------


def test_4c_post_commit_ranking_real_diff_empty_skip_and_no_autopilot_import(w4_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, rt, tdir = w4_env["repo"], w4_env["rt"], w4_env["telemetry"]
    _init_git_repo(repo)
    _write_py(repo / "src" / "core.py", 4, prefix="initc")
    _write_py(repo / "src" / "helper.py", 4, prefix="inith")
    _write_py(repo / "tests" / "test_core.py", 4, prefix="initt")
    (repo / "README.md").write_text("# Init\n", encoding="utf-8")
    (repo / "CHANGELOG.md").write_text("# Log\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    # Commit where docs have huge line count, tests medium, source smaller -> Tier 0 source must rank first!
    (repo / "README.md").write_text("\n".join(f"doc line {i}" for i in range(400)), encoding="utf-8")
    (repo / "CHANGELOG.md").write_text("\n".join(f"log line {i}" for i in range(300)), encoding="utf-8")
    _write_py(repo / "tests" / "test_core.py", 120, prefix="tmod")
    _write_py(repo / "src" / "core.py", 40, prefix="cmod")
    _write_py(repo / "src" / "helper.py", 100, prefix="hmod")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "mixed docs tests source")

    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "4c.sock", rt / "active_epoch.json") as srv:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": "conv-w4-4c", "cwd": str(repo)})
        asks = [f for f in srv.wait_for(1, timeout=1.5) if f.get("control") == "bridge_ask"]
        assert len(asks) == 1
        p = asks[0]["params"]
        files = p["files"]
        assert files[:2] == ["src/helper.py", "src/core.py"]
        assert files[2] == "tests/test_core.py"
        assert "```diff" in p["prompt"]

    ev = [e for e in _read_funnel(tdir) if e.get("event") == "stop_blind_audit_dispatched"][-1]
    assert int(ev.get("diff_bytes") or 0) > 0

    # Empty diff on post-commit retry emits stop_blind_audit_skipped(reason="empty_diff") instead of diff-less audit
    monkeypatch.setattr(agy_guard, "_read_git_diff_prefix", lambda *_a, **_kw: "")
    with _DummyCdpServer() as cdp, _UdsCaptureServer(rt / "4c_empty.sock", rt / "active_epoch.json") as srv2:
        monkeypatch.setenv("AGY_BRIDGE_CDP_PORT", str(cdp.port))
        agy_guard.evaluate_hook("agy", "Stop", {"conversationId": "conv-w4-4c-empty", "cwd": str(repo)})
        time.sleep(0.05)
        assert [f for f in srv2.frames if f.get("control") == "bridge_ask"] == []
    skips = [e for e in _read_funnel(tdir) if e.get("event") == "stop_blind_audit_skipped"]
    assert skips and skips[-1].get("reason") == "empty_diff"

    # Subprocess check: Stop blind-audit probing does NOT import autopilot
    probe_code = (
        "import json, sys; sys.path.insert(0, %r); import agy_guard; "
        "agy_guard._probe_browser_slots_fast({'max_parallel_tabs': 4, 'max_heavy_tabs': 2}); "
        "print(json.dumps({'autopilot_loaded': 'autopilot' in sys.modules}))"
    ) % str(_SCRIPTS)
    res_sub = subprocess.run([sys.executable, "-c", probe_code], capture_output=True, text=True, check=True)
    assert json.loads(res_sub.stdout.strip())["autopilot_loaded"] is False


# ---------------------------------------------------------------------------
# 4d. Verified Audit Bugfixes
# ---------------------------------------------------------------------------


def test_4d_guard_ctx_pid_autopilot_reap_watchdog_sidecar_status_and_mcp(w4_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    tmp, broot = w4_env["tmp"], w4_env["bridge_root"]

    # 1) _build_uds_ctx uses _resolve_agy_ancestor_identity()[0]
    monkeypatch.setattr(agy_guard, "_resolve_agy_ancestor_identity", lambda: (424242, "12345", "conv-anc"))
    ctx = agy_guard._build_uds_ctx(str(w4_env["repo"]), {"conversationId": "conv-4d"})
    assert ctx["caller_agy_pid"] == 424242

    # 2) _reap_spawned_workers polls live Popen via poll(), never direct os.waitpid on Popen-owned PIDs
    waitpid_calls: List[int] = []
    real_waitpid = os.waitpid

    def _spy_waitpid(pid: int, flags: int) -> Tuple[int, int]:
        waitpid_calls.append(pid)
        if pid == 999993:
            return (999993, 0)
        return real_waitpid(pid, flags)

    monkeypatch.setattr(os, "waitpid", _spy_waitpid)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.1)"])
    try:
        with autopilot._SPAWNED_WORKER_PIDS_LOCK:
            saved_pids = set(autopilot._SPAWNED_WORKER_PIDS)
            saved_procs = list(autopilot._SPAWNED_PROCS)
            autopilot._SPAWNED_WORKER_PIDS.clear()
            autopilot._SPAWNED_PROCS.clear()
        autopilot._track_spawned_worker_pid(proc.pid, proc=proc)
        autopilot._track_spawned_worker_pid(999993)
        reaped1 = autopilot._reap_spawned_workers()
        assert 999993 in reaped1
        assert proc.pid not in reaped1
        assert proc.returncode is None
        assert proc.pid not in waitpid_calls
        time.sleep(0.25)
        reaped2 = autopilot._reap_spawned_workers()
        assert proc.pid in reaped2
        assert proc.returncode == 0
        assert proc.pid not in waitpid_calls
    finally:
        with contextlib.suppress(Exception):
            proc.wait(timeout=1.0)
        with autopilot._SPAWNED_WORKER_PIDS_LOCK:
            autopilot._SPAWNED_WORKER_PIDS.clear()
            autopilot._SPAWNED_WORKER_PIDS.update(saved_pids)
            autopilot._SPAWNED_PROCS.clear()
            autopilot._SPAWNED_PROCS.extend(saved_procs)

    # 3) _sidecar_flock timeout_s raises TimeoutError when lock is held externally
    jpath = w4_env["cache"] / "jobs" / "bg-wd-lock.json"
    jpath.parent.mkdir(parents=True, exist_ok=True)
    jpath.write_text(json.dumps({"job_id": "bg-wd-lock", "status": "running", "prompt": "x"}), encoding="utf-8")
    lpath = jpath.with_suffix(".lock")
    # Hold lock from a child process so flock conflicts (flock on same process different fd also conflicts on Linux)
    locker = subprocess.Popen(
        [sys.executable, "-c", f"import fcntl, os, time; fd = os.open({str(lpath)!r}, os.O_CREAT | os.O_RDWR, 0o600); fcntl.flock(fd, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(1.5)"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert locker.stdout is not None
        assert locker.stdout.readline().strip() == "locked"
        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            autopilot._mutate_job(jpath, lambda r: r.update({"status": "error"}), lock_timeout_s=0.12)
        assert 0.08 <= (time.monotonic() - t0) < 1.0
    finally:
        locker.terminate()
        locker.wait(timeout=2.0)

    # 4) Watchdog exits cleanly with 124 even if main thread holds <job_id>.lock (note: watchdog uses 2.0s lock timeout)
    jpath2 = w4_env["cache"] / "jobs" / "bg-wd-exit.json"
    jpath2.write_text(json.dumps({"job_id": "bg-wd-exit", "status": "running", "prompt": "x", "timeout_seconds": 1}), encoding="utf-8")
    wd_script = (
        "import fcntl, os, sys, time; from pathlib import Path; "
        f"sys.path.insert(0, {str(_ROOT)!r}); import autopilot; "
        f"jp = Path({str(jpath2)!r}); lp = jp.with_suffix('.lock'); "
        "fd = os.open(str(lp), os.O_CREAT | os.O_RDWR, 0o600); fcntl.flock(fd, fcntl.LOCK_EX); "
        "autopilot._start_worker_watchdog(jp, {'job_id': 'bg-wd-exit'}, time.monotonic(), 0.08); "
        "time.sleep(6.0)"
    )
    wd_proc = subprocess.run([sys.executable, "-c", wd_script], capture_output=True, text=True, timeout=6.0)
    assert wd_proc.returncode == 124

    # 5) autopilot_status includes swarm_sidecar block (fail-open fallback + populated when module present)
    monkeypatch.delitem(sys.modules, "swarm_sidecar", raising=False)
    monkeypatch.setattr(autopilot, "_try_import", lambda name: None if name == "swarm_sidecar" else __import__(name))
    st_off = autopilot.autopilot_status(bridge_root=str(broot))
    assert st_off["swarm_sidecar"] == {"running": False, "available": False}

    class _FakeSidecar:
        @staticmethod
        def get_sidecar_status(bridge_root: Optional[str] = None) -> Dict[str, Any]:
            return {"running": True, "pid": 777, "counts": {"p1_audit": 2}}

    monkeypatch.setattr(autopilot, "_try_import", lambda name: _FakeSidecar if name == "swarm_sidecar" else None)
    st_on = autopilot.autopilot_status(bridge_root=str(broot))
    assert st_on["swarm_sidecar"]["running"] is True
    assert st_on["swarm_sidecar"]["available"] is True
    assert st_on["swarm_sidecar"]["pid"] == 777

    # 6) mcp_server._handle_run_tool reads env inside _scoped_ctx_env & includes thinking/mode/compact in single-flight key
    import bridge as bridge_mod

    monkeypatch.setenv("AGY_BRIDGE_MCP_SYNC_DIRECT", "0")
    monkeypatch.setattr(bridge_mod, "cmd_run", lambda ns: {"status": "OK", "task_id": "t-direct", "channel": "local-llm", "result_md": f"direct:{ns.thinking}"})
    # Ensure `patched` check does not bypass because lambda module != bridge
    def _fake_cmd_run(ns: Any) -> Dict[str, Any]:
        return {"status": "OK", "task_id": "t-direct", "channel": "local-llm", "result_md": f"direct:{ns.thinking}"}
    _fake_cmd_run.__module__ = bridge_mod.__name__
    _fake_cmd_run.__name__ = "cmd_run"
    monkeypatch.setattr(bridge_mod, "cmd_run", _fake_cmd_run)

    txt_d, err_d = mcp_server._handle_run_tool(
        {"prompt": "Hello world", "model": "4 Hydrogen", "thinking": "High"},
        ctx={"env": {"AGY_BRIDGE_MCP_SYNC_DIRECT": "1"}},
    )
    assert not err_d
    assert "direct:High" in txt_d

    seen_fkeys: List[Optional[str]] = []
    monkeypatch.setattr(mcp_server, "_wait_slots", lambda *_a, **_kw: False)
    monkeypatch.setattr(mcp_server, "_run_single_flight", lambda fk, _to, _fn: (seen_fkeys.append(fk) or (("ok", False), False)))
    for th, md, cmp_flag in (("High", "auto", True), ("XHigh", "auto", True), ("High", "local-llm", True), ("High", "auto", False)):
        mcp_server._handle_run_tool(
            {"prompt": "Same prompt", "model": "4 Hydrogen", "thinking": th, "mode": md, "compact": cmp_flag},
            ctx={"env": {"AGY_BRIDGE_MCP_SYNC_DIRECT": "0", "AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE": "1"}},
        )
    assert len(seen_fkeys) == 4
    assert len(set(seen_fkeys)) == 4


# ---------------------------------------------------------------------------
# 4e. Sidecar Audit Surfacing
# ---------------------------------------------------------------------------


def test_4e_sidecar_audit_surfacing_once_per_session_and_worktree_match(w4_env: Dict[str, Path]) -> None:
    tmp, broot, repo = w4_env["tmp"], w4_env["bridge_root"], w4_env["repo"]
    _init_git_repo(repo)
    _write_py(repo / "app.py", 10, prefix="app")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")

    wt_dir = tmp / "repo-wt-1"
    _git(repo, "worktree", "add", "-b", "swarm/w4/sidecar-surf", str(wt_dir))
    common_dir = str((repo / ".git").resolve())

    # Absent audits dir -> fails open
    conv = {"conversationId": "conv-4e-1", "cwd": str(wt_dir)}
    assert agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "status"}) == {}

    audits_dir = broot / "00_STATE" / "swarm_sidecar" / "audits"
    audits_dir.mkdir(parents=True, exist_ok=True)
    res_md = broot / "03_ARCHIVE" / "sidecar_audit_1.md"
    res_md.parent.mkdir(parents=True, exist_ok=True)
    res_md.write_text("# Result: sidecar\nCritical finding in app.py line 3.\n", encoding="utf-8")

    # Non-matching audit is ignored
    (audits_dir / "other_111111111111.meta.json").write_text(
        json.dumps({"id": "audit-other", "job_id": "bg-other", "worktree": str(tmp / "other_wt"), "git_common_dir": str(tmp / "other_wt" / ".git"), "summary": "Should not appear", "created_at_ts": time.time() + 10}),
        encoding="utf-8",
    )
    assert agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "status"}) == {}

    # Matching audit (via shared git_common_dir) surfaces once per session
    (audits_dir / "repo_aaaaaaaaaaaa.meta.json").write_text(
        json.dumps({
            "id": "audit-match-1",
            "job_id": "bg-sc-1",
            "worktree": str(repo),
            "git_common_dir": common_dir,
            "diff_sha": "a" * 40,
            "result_path": str(res_md),
            "summary": "Fallback summary",
            "created_at": "2026-12-08T00:00:00Z",
            "created_at_ts": time.time(),
        }),
        encoding="utf-8",
    )
    out1 = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "status"})
    msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Sidecar incremental blind-audit completed" in msg1
    assert "audit-match-1" in msg1
    assert "Critical finding in app.py line 3." in msg1

    # Second PreInvocation in same session does NOT re-surface
    out2 = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "status"})
    assert out2 == {}
