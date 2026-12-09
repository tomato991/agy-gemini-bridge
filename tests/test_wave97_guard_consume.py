#!/usr/bin/env python3
"""Behavior tests for Wave 9.7 pre_read_digest multi-slice/burst serving and blind-audit fixes."""

from __future__ import annotations

import fcntl
import hashlib
import http.server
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

for _p in (REPO_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import _bridge_util  # noqa: E402
import agy_guard  # noqa: E402
import pool_router  # noqa: E402


class _UdsCaptureServer:
    """Real AF_UNIX stream server capturing UDS control frames."""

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
            json.dumps({"epoch_id": "w97-ep-1", "sock_path": str(self.sock_path), "pid": os.getpid()}),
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


class _Mock4BHandler(http.server.BaseHTTPRequestHandler):
    requests: List[Dict[str, Any]] = []
    lock = threading.Lock()

    def log_message(self, *_args: Any) -> None:
        return

    def do_GET(self) -> None:
        body = json.dumps({"data": [{"id": "qwen3.5-4b-test"}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else "{}"
        with self.__class__.lock:
            self.__class__.requests.append(json.loads(raw))
        body = json.dumps({"choices": [{"message": {"content": "Mock 4B answer"}}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True, text=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")


def _write_large_py(path: Path, prefix: str, fn_count: int = 100) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f'"""Module {path.name} ({prefix})."""', ""]
    for idx in range(fn_count):
        lines.append(f"def {prefix}_fn_{idx}(val: int) -> int:")
        lines.append(f"    # helper line for {prefix} idx {idx}")
        lines.append(f"    return val + {idx}")
    txt = "\n".join(lines) + "\n"
    path.write_text(txt, encoding="utf-8")
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _write_cached_digest(broot: Path, rel_path: str, file_sha: str, summary_text: str, task_id: str) -> str:
    dkey = pool_router.compute_digest_key({rel_path: file_sha}, schema_ver="v1")
    pool_router.write_file_digest(
        dkey,
        f"# Result: {rel_path}\n{summary_text}\n",
        meta={
            "key": dkey,
            "task_id": task_id,
            "tier": "tier2_web",
            "files": [rel_path],
            "file_hashes": {rel_path: file_sha},
        },
        root=broot,
    )
    return dkey


@pytest.fixture
def w97_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    non_tmp_base = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    non_tmp_dir = Path(tempfile.mkdtemp(prefix="agy_w97_test_", dir=str(non_tmp_base)))
    home = non_tmp_dir / "home"
    broot = tmp_path / "bridge_work"
    tdir = tmp_path / "telemetry"
    cdir = tmp_path / "cache"
    jdir = cdir / "jobs"
    rt = tmp_path / "runtime"
    for d in (home, broot, tdir, cdir, jdir, rt):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(cdir))
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_GUARD_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_BRIDGE_RUNTIME_DIR", str(rt))
    monkeypatch.setenv("AGY_MCP_ACTIVE_EPOCH_FILE", str(rt / "active_epoch.json"))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_BRIDGE_AUTOPILOT", "1")
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.delenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", raising=False)
    monkeypatch.delenv("AGY_LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_SOURCE_METADATA", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("AGY_GUARD_ROOT_SESSION", raising=False)
    try:
        yield {
            "tmp": tmp_path,
            "non_tmp": non_tmp_dir,
            "home": home,
            "bridge_root": broot,
            "telemetry": tdir,
            "cache": cdir,
            "jobs": jdir,
            "rt": rt,
        }
    finally:
        shutil.rmtree(non_tmp_dir, ignore_errors=True)


def test_pre_read_digest_surgical_80l_never_blocked(w97_env: Dict[str, Path]) -> None:
    broot, cdir, tdir = w97_env["bridge_root"], w97_env["cache"], w97_env["telemetry"]
    repo = w97_env["non_tmp"] / "repo_80l"
    _init_git_repo(repo)
    mod_a = repo / "src" / "mod_a.py"
    sha_a = _write_large_py(mod_a, "ma", fn_count=100)  # >300L
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    _write_cached_digest(broot, "src/mod_a.py", sha_a, "Purpose: mod_a surgical test digest.", "t_80l")

    conv = {"conversationId": "conv-w97-80l", "cwd": str(repo)}
    fh_a = agy_guard._sha256_short(os.path.realpath(str(mod_a)), 12)
    sess_file = cdir / "sessions" / agy_guard._session_key_filename("agy", conv)
    sess_file.parent.mkdir(parents=True, exist_ok=True)
    sess_file.write_text(
        json.dumps({
            "episode_id": 1,
            "cum_read_lines": 330,
            "file_read_lines": {fh_a: 120, "deadbeef0001": 110, "deadbeef0002": 100},
            "file_slice_counts": {fh_a: 1, "deadbeef0001": 1, "deadbeef0002": 1},
            "seen_tool_ids": [],
        }),
        encoding="utf-8",
    )

    res_80 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv, "toolCall": {"id": "s80-1", "name": "read_file", "args": {"Path": str(mod_a), "StartLine": 1, "EndLine": 80}}},
    )
    assert res_80 == {"decision": "allow"}

    res_50 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv, "toolCall": {"id": "s80-2", "name": "read_file", "args": {"Path": str(mod_a), "StartLine": 101, "EndLine": 150}}},
    )
    assert res_50 == {"decision": "allow"}

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    assert [e for e in funnel if e.get("event") == "bridge_result_consumed" and e.get("source_kind") == "pre_read_digest"] == []
    st_after = json.loads(sess_file.read_text(encoding="utf-8"))
    assert f"digest_served:{fh_a}" not in st_after.get("seen_tool_ids", [])


def test_pre_read_digest_repeated_slice_81_to_149_serves_cached_once(w97_env: Dict[str, Path]) -> None:
    broot, tdir = w97_env["bridge_root"], w97_env["telemetry"]
    repo = w97_env["non_tmp"] / "repo_rep"
    _init_git_repo(repo)
    mod_a = repo / "src" / "repeat_mod.py"
    sha_a = _write_large_py(mod_a, "rep", fn_count=100)  # >300L
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    dkey = _write_cached_digest(broot, "src/repeat_mod.py", sha_a, "Purpose: repeat_mod verified digest.", "t_rep")
    dp_rel = f"04_SNAPSHOTS/digests/{dkey[:16]}.md"
    conv = {"conversationId": "conv-w97-rep", "cwd": str(repo)}

    # Slice #1 (1..110L) passes through
    r1 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv, "toolCall": {"id": "rep-1", "name": "read_file", "args": {"Path": str(mod_a), "StartLine": 1, "EndLine": 110}}},
    )
    assert r1 == {"decision": "allow"}

    # Slice #2 (111..220L, width=110) hits repeat-slice cached digest 1-shot
    r2 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv, "toolCall": {"id": "rep-2", "name": "read_file", "args": {"Path": str(mod_a), "StartLine": 111, "EndLine": 220}}},
    )
    assert r2["decision"] == "deny"
    assert dp_rel in r2["reason"]
    assert "Purpose: repeat_mod verified digest." in r2["reason"]

    # Slice #3 (111..220L) passes straight through after 1-shot served
    r3 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv, "toolCall": {"id": "rep-3", "name": "read_file", "args": {"Path": str(mod_a), "StartLine": 111, "EndLine": 220}}},
    )
    assert r3 == {"decision": "allow"}

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    consumed = [e for e in funnel if e.get("event") == "bridge_result_consumed" and e.get("source_kind") == "pre_read_digest"]
    assert len(consumed) == 1
    assert consumed[0]["digest_key"] == dkey
    assert consumed[0]["artifact_content_sha256"] == sha_a
    assert consumed[0]["result_path"] == dp_rel


def test_pre_read_digest_multifile_burst_81_to_149_serves_cached_once(w97_env: Dict[str, Path]) -> None:
    broot, cdir, tdir = w97_env["bridge_root"], w97_env["cache"], w97_env["telemetry"]
    repo = w97_env["non_tmp"] / "repo_burst"
    _init_git_repo(repo)
    f1 = repo / "src" / "b1.py"
    f2 = repo / "src" / "b2.py"
    f3 = repo / "src" / "b3.py"
    f4 = repo / "src" / "b4.py"
    _write_large_py(f1, "b1", fn_count=40)
    _write_large_py(f2, "b2", fn_count=40)
    sha3 = _write_large_py(f3, "b3", fn_count=100)  # >300L
    sha4 = _write_large_py(f4, "b4", fn_count=100)  # >300L
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    dkey3 = _write_cached_digest(broot, "src/b3.py", sha3, "Purpose: b3 burst digest.", "t_b3")
    dkey4 = _write_cached_digest(broot, "src/b4.py", sha4, "Purpose: b4 cumlines digest.", "t_b4")

    # Part A: >= 2 distinct files read in episode (even with cum_read_lines < 250)
    conv_a = {"conversationId": "conv-w97-burst-a", "cwd": str(repo)}
    assert agy_guard.evaluate_hook(
        "agy", "PreToolUse",
        {**conv_a, "toolCall": {"id": "ba-1", "name": "read_file", "args": {"Path": str(f1), "StartLine": 1, "EndLine": 60}}},
    ) == {"decision": "allow"}
    assert agy_guard.evaluate_hook(
        "agy", "PreToolUse",
        {**conv_a, "toolCall": {"id": "ba-2", "name": "read_file", "args": {"Path": str(f2), "StartLine": 1, "EndLine": 60}}},
    ) == {"decision": "allow"}

    r_b3 = agy_guard.evaluate_hook(
        "agy", "PreToolUse",
        {**conv_a, "toolCall": {"id": "ba-3", "name": "read_file", "args": {"Path": str(f3), "StartLine": 1, "EndLine": 100}}},
    )
    assert r_b3["decision"] == "deny"
    assert f"04_SNAPSHOTS/digests/{dkey3[:16]}.md" in r_b3["reason"]
    assert "Purpose: b3 burst digest." in r_b3["reason"]
    assert agy_guard.evaluate_hook(
        "agy", "PreToolUse",
        {**conv_a, "toolCall": {"id": "ba-4", "name": "read_file", "args": {"Path": str(f3), "StartLine": 1, "EndLine": 100}}},
    ) == {"decision": "allow"}

    # Part B: 1 prior file with cum_read_lines >= 250 triggers burst digest on 81..149L read
    conv_b = {"conversationId": "conv-w97-burst-b", "cwd": str(repo)}
    sess_b = cdir / "sessions" / agy_guard._session_key_filename("agy", conv_b)
    sess_b.parent.mkdir(parents=True, exist_ok=True)
    sess_b.write_text(
        json.dumps({
            "episode_id": 1,
            "cum_read_lines": 260,
            "file_read_lines": {"aaaa1111bbbb": 260},
            "file_slice_counts": {"aaaa1111bbbb": 2},
            "seen_tool_ids": [],
        }),
        encoding="utf-8",
    )
    r_b4 = agy_guard.evaluate_hook(
        "agy", "PreToolUse",
        {**conv_b, "toolCall": {"id": "bb-1", "name": "read_file", "args": {"Path": str(f4), "StartLine": 1, "EndLine": 90}}},
    )
    assert r_b4["decision"] == "deny"
    assert f"04_SNAPSHOTS/digests/{dkey4[:16]}.md" in r_b4["reason"]

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    consumed_keys = {e.get("digest_key") for e in funnel if e.get("event") == "bridge_result_consumed" and e.get("source_kind") == "pre_read_digest"}
    assert {dkey3, dkey4}.issubset(consumed_keys)


def test_pre_read_digest_81_to_149_uncached_passes_through_without_cold_4b(w97_env: Dict[str, Path]) -> None:
    home, cdir, rt = w97_env["home"], w97_env["cache"], w97_env["rt"]
    repo = w97_env["non_tmp"] / "repo_uncached"
    _init_git_repo(repo)
    uncached = repo / "src" / "uncached_big.py"
    _write_large_py(uncached, "uc", fn_count=130)  # >390L
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mock4BHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        llm_url = f"http://127.0.0.1:{port}/v1/chat/completions"
        cfg_dir = home / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "guard.json").write_text(
            json.dumps({"mode": "hybrid", "local_llm_auto": True, "local_llm_url": llm_url}),
            encoding="utf-8",
        )
        hp = home / ".cache" / "agy-gemini-bridge" / "local_llm_health.json"
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(json.dumps({"healthy": True, "llm_url": llm_url, "checked_at": time.time(), "ttl_s": 180}), encoding="utf-8")
        _Mock4BHandler.requests.clear()

        conv = {"conversationId": "conv-w97-uncached", "cwd": str(repo)}
        fh_u = agy_guard._sha256_short(os.path.realpath(str(uncached)), 12)
        sess_file = cdir / "sessions" / agy_guard._session_key_filename("agy", conv)
        sess_file.parent.mkdir(parents=True, exist_ok=True)
        sess_file.write_text(
            json.dumps({
                "episode_id": 1,
                "cum_read_lines": 320,
                "file_read_lines": {fh_u: 120, "f11111111111": 100, "f22222222222": 100},
                "file_slice_counts": {fh_u: 1, "f11111111111": 1, "f22222222222": 1},
                "seen_tool_ids": [],
            }),
            encoding="utf-8",
        )

        with _UdsCaptureServer(rt / "w97_uc.sock", rt / "active_epoch.json") as uds_srv:
            t0 = time.monotonic()
            res = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {**conv, "toolCall": {"id": "uc-1", "name": "read_file", "args": {"Path": str(uncached), "StartLine": 121, "EndLine": 220}}},
            )
            elapsed = time.monotonic() - t0
            assert res == {"decision": "allow"}
            assert elapsed < 0.25
            time.sleep(0.05)
            assert _Mock4BHandler.requests == []
            assert uds_srv.frames == []
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=1.0)


def test_sidecar_audit_multirepo_no_starvation_and_long_id_no_collision(w97_env: Dict[str, Path]) -> None:
    broot, cdir, tdir = w97_env["bridge_root"], w97_env["cache"], w97_env["telemetry"]
    repo_a = w97_env["non_tmp"] / "repo_a"
    repo_b = w97_env["non_tmp"] / "repo_b"
    for r in (repo_a, repo_b):
        _init_git_repo(r)
        (r / "app.py").write_text("x = 1\n", encoding="utf-8")
        _git(r, "add", "app.py")
        _git(r, "commit", "-m", "init")

    audits_dir = broot / "00_STATE" / "swarm_sidecar" / "audits"
    audits_dir.mkdir(parents=True, exist_ok=True)
    res_a = broot / "03_ARCHIVE" / "aud_repo_a.md"
    res_b = broot / "03_ARCHIVE" / "aud_repo_b.md"
    res_a.parent.mkdir(parents=True, exist_ok=True)
    res_a.write_text("# Result: repo_a\nFinding A: lock order.\n", encoding="utf-8")
    res_b.write_text("# Result: repo_b\nFinding B: buffer bound.\n", encoding="utf-8")

    shared_pfx = "audit_shared_" + ("x" * 60)
    aid_a = f"{shared_pfx}_repo_a"
    aid_b = f"{shared_pfx}_repo_b"
    assert aid_a[:64] == aid_b[:64]

    meta_b = audits_dir / "repo_b.meta.json"
    meta_a = audits_dir / "repo_a.meta.json"
    meta_b.write_text(
        json.dumps({
            "id": aid_b,
            "job_id": "bg-aud-b",
            "worktree": str(repo_b.resolve()),
            "git_common_dir": str((repo_b / ".git").resolve()),
            "result_path": str(res_b),
            "created_at_ts": time.time() - 5.0,
        }),
        encoding="utf-8",
    )
    meta_a.write_text(
        json.dumps({
            "id": aid_a,
            "job_id": "bg-aud-a",
            "worktree": str(repo_a.resolve()),
            "git_common_dir": str((repo_a / ".git").resolve()),
            "result_path": str(res_a),
            "created_at_ts": time.time(),
        }),
        encoding="utf-8",
    )
    now_t = time.time()
    os.utime(meta_b, (now_t - 5.0, now_t - 5.0))
    os.utime(meta_a, (now_t, now_t))

    coord_home = w97_env["home"] / "coord"
    coord_home.mkdir(parents=True, exist_ok=True)
    conv = {"conversationId": "conv-w97-multiaud", "cwd": str(coord_home)}
    sess_file = cdir / "sessions" / agy_guard._session_key_filename("agy", conv)
    sess_file.parent.mkdir(parents=True, exist_ok=True)
    sess_file.write_text(
        json.dumps({"observed_git_roots": [str(repo_a.resolve()), str(repo_b.resolve())]}),
        encoding="utf-8",
    )

    out1 = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "status"})
    msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert aid_a in msg1
    assert "Finding A: lock order." in msg1

    out2 = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "status"})
    msg2 = out2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert aid_b in msg2
    assert "Finding B: buffer bound." in msg2

    out3 = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "status"})
    assert out3 == {}

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    sc_cons = [e for e in funnel if e.get("event") == "bridge_result_consumed" and e.get("source_kind") == "sidecar_audit"]
    assert [e["job_id"] for e in sc_cons] == ["bg-aud-a", "bg-aud-b"]


def test_swarm_m2_footer_inflight_claim_before_max_tabs_cap(w97_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    home, rt, tdir = w97_env["home"], w97_env["rt"], w97_env["telemetry"]
    repo = w97_env["non_tmp"] / "repo_m2_cap"
    _init_git_repo(repo)
    f1 = repo / "pkg" / "m1.py"
    f2 = repo / "pkg" / "m2.py"
    f3 = repo / "pkg" / "m3.py"
    sha1 = _write_large_py(f1, "m1", fn_count=100)
    _write_large_py(f2, "m2", fn_count=100)
    _write_large_py(f3, "m3", fn_count=100)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    hp = home / ".cache" / "agy-gemini-bridge" / "local_llm_health.json"
    hp.parent.mkdir(parents=True, exist_ok=True)
    hp.write_text(json.dumps({"healthy": False, "checked_at": time.time(), "ttl_s": 180}), encoding="utf-8")

    # Pre-claim f1.py in m2_inflight.json and cap max_tabs to 2
    assert len(agy_guard._claim_m2_inflight([(f"pkg/m1.py|{sha1}", ("pkg/m1.py", sha1))])) == 1
    monkeypatch.setattr(agy_guard, "_compute_m2_bg_web_tabs", lambda *_a, **_kw: 2)

    with _UdsCaptureServer(rt / "w97_m2.sock", rt / "active_epoch.json") as uds_srv:
        res = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-w97-m2cap",
                "cwd": str(repo),
                "toolCall": {
                    "id": "sw-m2-1",
                    "name": "swarm",
                    "args": {
                        "action": "add",
                        "name": "core-py",
                        "workspace": "share",
                        "brief": f"Edit {f1}, {f2}, and {f3} carefully.",
                    },
                },
            },
        )
        assert res["decision"] == "allow"
        frames = uds_srv.wait_for(2, timeout=1.5)
        assert len(frames) == 2
        dispatched_files = [f["params"]["files"][0] for f in frames]
        assert dispatched_files == ["pkg/m2.py", "pkg/m3.py"]

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    predisp = [e for e in funnel if e.get("event") == "swarm_digest_predispatched"]
    assert len(predisp) == 1
    assert predisp[0]["files"] == ["pkg/m2.py", "pkg/m3.py"]


def test_is_tmp_git_path_deep_nested_repo_8_levels(w97_env: Dict[str, Path]) -> None:
    # Prefix must not start with "/tmp/tmp" (which is always whitelisted)
    root_tmp = Path(tempfile.mkdtemp(prefix="w97deep_", dir="/tmp"))
    try:
        deep_repo = root_tmp / "l1" / "l2" / "l3" / "l4" / "l5" / "l6" / "l7" / "l8" / "repo"
        _init_git_repo(deep_repo)
        nested_file = deep_repo / "pkg" / "sub" / "mod.py"
        _write_large_py(nested_file, "deep8", fn_count=10)
        _git(deep_repo, "add", "-A")
        _git(deep_repo, "commit", "-m", "init")

        agy_guard._TMP_GIT_CACHE.clear()
        assert agy_guard._is_tmp_git_path(str(nested_file)) is True
        assert agy_guard._is_whitelisted_path(str(nested_file)) is False

        nonexistent_nested = deep_repo / "pkg" / "nonexistent" / "deeper" / "x.py"
        assert agy_guard._is_tmp_git_path(str(nonexistent_nested)) is True
    finally:
        shutil.rmtree(root_tmp, ignore_errors=True)


def test_synthesize_sync_m2_digest_skips_when_lock_held(w97_env: Dict[str, Path]) -> None:
    home, broot = w97_env["home"], w97_env["bridge_root"]
    repo = w97_env["non_tmp"] / "repo_syn_lock"
    _init_git_repo(repo)
    target = repo / "pkg" / "locked_mod.py"
    sha_t = _write_large_py(target, "lck", fn_count=100)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mock4BHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        llm_url = f"http://127.0.0.1:{port}/v1/chat/completions"
        cfg = {"local_llm_auto": True, "local_llm_url": llm_url}
        hp = home / ".cache" / "agy-gemini-bridge" / "local_llm_health.json"
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(json.dumps({"healthy": True, "llm_url": llm_url, "checked_at": time.time(), "ttl_s": 180}), encoding="utf-8")
        _Mock4BHandler.requests.clear()

        lock_p = broot / "00_STATE" / "local_4b_sync.lock"
        lock_p.parent.mkdir(parents=True, exist_ok=True)
        lfd = os.open(str(lock_p), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            dp_rel, summary, dkey, tid, used_4b, failed_4b = agy_guard._synthesize_sync_m2_digest(
                broot,
                "pkg/locked_mod.py",
                str(target),
                310,
                sha_t,
                "pkg/locked_mod.py (302L): lck_fn_0",
                target.stat().st_size,
                str(repo),
                cfg,
                "rcid-lock",
                {"conversationId": "conv-lock"},
                "agy",
                time.monotonic() + 4.5,
            )
            assert (dp_rel, summary, tid, used_4b, failed_4b) == ("", "", "", False, False)
            assert dkey
            assert _Mock4BHandler.requests == []
            assert not (broot / "04_SNAPSHOTS" / "digests" / f"{dkey[:16]}.md").exists()
        finally:
            fcntl.flock(lfd, fcntl.LOCK_UN)
            os.close(lfd)
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=1.0)
