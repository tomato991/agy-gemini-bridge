#!/usr/bin/env python3
"""Behavior tests for Wave 9.6 by_sha digest index, multi-repo sidecar audits, and Web Gemini routing."""

from __future__ import annotations

import fcntl
import hashlib
import http.server
import json
import os
import shutil
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import Mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"

for _p in (REPO_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import _bridge_util  # noqa: E402
import agy_guard  # noqa: E402
import analytics  # noqa: E402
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
            json.dumps({"epoch_id": "w96-ep-1", "sock_path": str(self.sock_path), "pid": os.getpid()}),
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


@contextmanager
def _capture_uds(rt: Path):
    # macOS pytest temp paths can exceed sockaddr_un.sun_path. Keep the
    # actual socket short without moving the epoch file out of this test.
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="w96-") as tmp:
        with _UdsCaptureServer(Path(tmp) / "capture.sock", rt / "active_epoch.json") as server:
            yield server


class _Mock4BHandler(http.server.BaseHTTPRequestHandler):
    requests: List[Dict[str, Any]] = []
    delay_s: float = 0.0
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
        if self.__class__.delay_s > 0:
            time.sleep(self.__class__.delay_s)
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


def _write_large_code(path: Path, prefix: str, fn_count: int = 130) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"// {path.name} ({prefix})" if path.suffix == ".cpp" else f'"""Module {path.name} ({prefix})."""', ""]
    for idx in range(fn_count):
        if path.suffix == ".cpp":
            lines.append(f"int {prefix}_fn_{idx}(int v) {{")
            lines.append(f"    return v + {idx};")
            lines.append("}")
        else:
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


@pytest.fixture
def w96_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    non_tmp_base = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    non_tmp_dir = Path(tempfile.mkdtemp(prefix="agy_w96_test_", dir=str(non_tmp_base)))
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


def test_pool_router_by_sha_index_priority_lookup_and_backfill(w96_env: Dict[str, Path]) -> None:
    broot = w96_env["bridge_root"]
    sha_a = hashlib.sha256(b"content-alpha").hexdigest()
    key_web = pool_router.compute_digest_key({"packages/core/server.cpp": sha_a}, schema_ver="v1")
    key_t0 = pool_router.compute_digest_key({"src/server.cpp": sha_a}, schema_ver="v1")

    # 1. Writing tier2_web creates by_sha/<sha[:16]>.json with 0600 permissions
    pool_router.write_file_digest(
        key_web,
        "# Result: server.cpp\nPurpose: Web Gemini deep digest.\n",
        meta={
            "tier": "tier2_web",
            "files": ["packages/core/server.cpp"],
            "file_hashes": {"packages/core/server.cpp": sha_a},
        },
        root=broot,
    )
    ptr_p = broot / "04_SNAPSHOTS" / "digests" / "by_sha" / f"{sha_a[:16]}.json"
    assert ptr_p.is_file()
    assert stat.S_IMODE(ptr_p.stat().st_mode) == 0o600
    ptr_data = json.loads(ptr_p.read_text(encoding="utf-8"))
    assert ptr_data["key"] == key_web
    assert ptr_data["digest_rel_path"] == f"04_SNAPSHOTS/digests/{key_web[:16]}.md"
    assert ptr_data["file_sha256"] == sha_a
    assert ptr_data["rel_path"] == "packages/core/server.cpp"
    assert ptr_data["tier"] == "tier2_web"

    # 2. tier0_ast_sync MUST NOT clobber existing tier2_web pointer
    pool_router.write_file_digest(
        key_t0,
        "# Result: src/server.cpp\nSymbols: shallow tier0 stub\n",
        meta={"tier": "tier0_ast_sync", "file_sha256": sha_a, "rel_path": "src/server.cpp"},
        root=broot,
    )
    ptr_after = json.loads(ptr_p.read_text(encoding="utf-8"))
    assert ptr_after["key"] == key_web
    assert ptr_after["tier"] == "tier2_web"

    # 3. read_file_digest_by_sha verifies exact full SHA match & non-empty target
    hit = pool_router.read_file_digest_by_sha(sha_a, root=broot)
    assert hit is not None
    assert hit["key"] == key_web
    assert hit["digest_rel_path"] == f"04_SNAPSHOTS/digests/{key_web[:16]}.md"
    assert "Web Gemini deep digest" in hit["content"]
    assert hit["meta"]["tier"] == "tier2_web"

    same_prefix_diff_sha = sha_a[:16] + ("0" if sha_a[16] != "0" else "1") + sha_a[17:]
    assert pool_router.read_file_digest_by_sha(same_prefix_diff_sha, root=broot) is None

    # 4. tier1_local upgrades tier0_ast_sync, and multi-file digest does not emit by_sha pointer
    sha_b = hashlib.sha256(b"content-beta").hexdigest()
    k_b_t0 = pool_router.compute_digest_key({"a/b.py": sha_b})
    k_b_t1 = pool_router.compute_digest_key({"c/b.py": sha_b})
    pool_router.write_file_digest(k_b_t0, "# Result: a/b.py\nTier0\n", meta={"tier": "tier0_ast_sync", "file_sha256": sha_b}, root=broot)
    pool_router.write_file_digest(k_b_t1, "# Result: c/b.py\nTier1 local\n", meta={"tier": "tier1_local", "file_hashes": {"c/b.py": sha_b}}, root=broot)
    hit_b = pool_router.read_file_digest_by_sha(sha_b, root=broot)
    assert hit_b is not None
    assert hit_b["key"] == k_b_t1

    sha_m = hashlib.sha256(b"multi").hexdigest()
    k_multi = pool_router.compute_digest_key({"m1.py": sha_m, "m2.py": sha_a})
    pool_router.write_file_digest(k_multi, "# Multi\nCombined\n", meta={"tier": "tier2_web", "file_hashes": {"m1.py": sha_m, "m2.py": sha_a}}, root=broot)
    assert not (broot / "04_SNAPSHOTS" / "digests" / "by_sha" / f"{sha_m[:16]}.json").exists()

    # 5. backfill_digest_sha_index populates missing pointers preferring tier2_web > tier1_local > tier0
    ddir = broot / "04_SNAPSHOTS" / "digests"
    sha_c = hashlib.sha256(b"legacy-gamma").hexdigest()
    k_c_t0 = pool_router.compute_digest_key({"old/gamma.py": sha_c})
    k_c_t2 = pool_router.compute_digest_key({"new/gamma.py": sha_c})
    (ddir / f"{k_c_t0[:16]}.md").write_text("# Result: old/gamma.py\nLegacy tier0\n", encoding="utf-8")
    (ddir / f"{k_c_t0[:16]}.meta.json").write_text(
        json.dumps({"key": k_c_t0, "tier": "tier0_ast_sync", "file_hashes": {"old/gamma.py": sha_c}}),
        encoding="utf-8",
    )
    (ddir / f"{k_c_t2[:16]}.md").write_text("# Result: new/gamma.py\nLegacy tier2 web\n", encoding="utf-8")
    (ddir / f"{k_c_t2[:16]}.meta.json").write_text(
        json.dumps({"key": k_c_t2, "tier": "tier2_web", "file_hashes": {"new/gamma.py": sha_c}}),
        encoding="utf-8",
    )
    # Remove by_sha dir to test full backfill from disk
    shutil.rmtree(ddir / "by_sha")
    count = pool_router.backfill_digest_sha_index(root=broot, max_files=100)
    assert count == 3
    hit_c = pool_router.read_file_digest_by_sha(sha_c, root=broot)
    assert hit_c is not None
    assert hit_c["key"] == k_c_t2
    assert "Legacy tier2 web" in hit_c["content"]
    assert pool_router.backfill_digest_sha_index(root=broot, max_files=100) == 0


def test_cross_worktree_by_sha_miss_in_pre_read_and_swarm_m2_footer(w96_env: Dict[str, Path]) -> None:
    broot, tdir = w96_env["bridge_root"], w96_env["telemetry"]
    repo_wt = w96_env["non_tmp"] / "wt_cross"
    _init_git_repo(repo_wt)
    srv_cpp = repo_wt / "src" / "server.cpp"
    sha_srv = _write_large_code(srv_cpp, "srv", fn_count=110)  # >330L
    helper_py = repo_wt / "src" / "helper.py"
    _write_large_code(helper_py, "hlp", fn_count=95)  # >285L
    _git(repo_wt, "add", "-A")
    _git(repo_wt, "commit", "-m", "init")

    # Digest was stored under a completely different rel_path (packages/core/server.cpp)
    dkey = pool_router.compute_digest_key({"packages/core/server.cpp": sha_srv}, schema_ver="v1")
    other_ws = pool_router.digest_workspace_hash(w96_env["home"])
    dp = pool_router.write_file_digest(
        dkey,
        "# Result: packages/core/server.cpp\nPurpose: Cross-worktree Web Gemini digest for server.cpp.\nInvariants: epoll lock order.",
        meta={
            "key": dkey,
            "task_id": "t_w96_cross",
            "tier": "tier2_web",
            "files": ["packages/core/server.cpp"],
            "file_hashes": {"packages/core/server.cpp": sha_srv},
        },
        root=broot, workspace_hash=other_ws,
    )
    dp_rel = dp.relative_to(broot).as_posix()
    assert pool_router.read_file_digest_by_sha(sha_srv, root=broot, workspace_hash=other_ws)
    assert pool_router.read_file_digest_by_sha(
        sha_srv, root=broot, workspace_hash=pool_router.digest_workspace_hash(repo_wt)) is None

    # 1. The digest is available, but native reads do not consume it.
    conv = {"conversationId": "conv-w96-xwt", "cwd": str(repo_wt)}
    res_read = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv, "toolCall": {"id": "xr-1", "name": "read_file", "args": {"Path": str(srv_cpp)}}},
    )
    assert res_read == {"decision": "allow"}

    res_slice = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv, "toolCall": {"id": "xr-2", "name": "read_file", "args": {"Path": str(srv_cpp), "StartLine": 1, "EndLine": 100}}},
    )
    assert res_slice["decision"] == "allow"

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    consumed = [e for e in funnel if e.get("event") == "bridge_result_consumed" and e.get("source_kind") == "pre_read_digest"]
    assert consumed == []

    # 2. A matching SHA alone cannot authorize another worktree's digest in M2.
    res_swarm = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "conversationId": "conv-w96-coord",
            "cwd": str(w96_env["home"]),
            "toolCall": {
                "id": "xsw-1",
                "name": "swarm",
                "args": {
                    "action": "add",
                    "name": "core-cpp",
                    "workspace": "share",
                    "brief": f"Edit {srv_cpp} and {helper_py} carefully.",
                },
            },
        },
    )
    assert res_swarm["decision"] == "allow"
    brief_out = res_swarm["overwrite"]["brief"]
    assert dp_rel not in brief_out
    assert "Cross-worktree Web Gemini digest" not in brief_out
    funnel2 = _read_jsonl(tdir / "guard_funnel.jsonl")
    inlined = [e for e in funnel2 if e.get("event") == "swarm_digest_inlined"]
    assert len(inlined) >= 1
    assert dkey not in inlined[-1]["digest_keys"]
    assert "t_w96_cross" not in inlined[-1]["task_ids"]
    assert all(ref["digest_key"] != dkey for ref in inlined[-1]["digest_refs"])


def test_sidecar_audit_surfaces_on_nongit_coordinator_via_observed_git_roots(w96_env: Dict[str, Path]) -> None:
    broot, cdir, tdir = w96_env["bridge_root"], w96_env["cache"], w96_env["telemetry"]
    non_git_home = w96_env["home"] / "nongit_coord"
    non_git_home.mkdir(parents=True, exist_ok=True)

    repo = w96_env["non_tmp"] / "main_repo"
    _init_git_repo(repo)
    f_app = repo / "app.py"
    f_app.write_text("def hello():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "init")
    wt_dir = w96_env["non_tmp"] / "linked_wt"
    _git(repo, "worktree", "add", "-b", "swarm/w96/audit-wt", str(wt_dir))

    audits_dir = broot / "00_STATE" / "swarm_sidecar" / "audits"
    audits_dir.mkdir(parents=True, exist_ok=True)
    res_md = broot / "03_ARCHIVE" / "w96_sidecar_audit.md"
    res_md.parent.mkdir(parents=True, exist_ok=True)
    res_md.write_text("# Result: blind-audit\nHigh severity race in app.py.\n", encoding="utf-8")
    common_dir = str((repo / ".git").resolve())
    (audits_dir / "w96_repo_111122223333.meta.json").write_text(
        json.dumps({
            "id": "audit-w96-1",
            "job_id": "bg-w96-aud-1",
            "task_id": "task_w96_aud",
            "worktree": str(repo.resolve()),
            "git_common_dir": common_dir,
            "diff_sha": "b" * 40,
            "result_path": str(res_md),
            "summary": "Fallback summary",
            "created_at_ts": time.time(),
        }),
        encoding="utf-8",
    )

    # 1. Before any git repo is observed, non-git cwd does not match the audit
    cid = "conv-w96-nongit-aud"
    coord_payload = {"conversationId": cid, "cwd": str(non_git_home)}
    assert agy_guard.evaluate_hook("agy", "PreInvocation", {**coord_payload, "lastUserInput": "status"}) == {}

    # 2. Observing linked worktree via a normal tool call records it in observed_git_roots
    wt_file = wt_dir / "app.py"
    agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**coord_payload, "toolCall": {"id": "obs-r1", "name": "read_file", "args": {"Path": str(wt_file)}}},
    )
    sess_file = cdir / "sessions" / agy_guard._session_key_filename("agy", coord_payload)
    st_disk = json.loads(sess_file.read_text(encoding="utf-8"))
    assert str(wt_dir.resolve()) in st_disk.get("observed_git_roots", [])

    # 3. Subsequent PreInvocation from non_git_home surfaces the audit once and emits telemetry
    out1 = agy_guard.evaluate_hook("agy", "PreInvocation", {**coord_payload, "lastUserInput": "status"})
    msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Sidecar incremental blind-audit completed" in msg1
    assert "audit-w96-1" in msg1
    assert "High severity race in app.py." in msg1

    out2 = agy_guard.evaluate_hook("agy", "PreInvocation", {**coord_payload, "lastUserInput": "status"})
    assert out2 == {}

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    sc_cons = [e for e in funnel if e.get("event") == "bridge_result_consumed" and e.get("source_kind") == "sidecar_audit"]
    assert len(sc_cons) == 1
    assert sc_cons[0]["job_id"] == "bg-w96-aud-1"

    # 4. Also works when observed_cwds (without observed_git_roots) contains a linked worktree
    cid_cwds = "conv-w96-cwds-only"
    p_cwds = {"conversationId": cid_cwds, "cwd": str(non_git_home)}
    s_cwds = cdir / "sessions" / agy_guard._session_key_filename("agy", p_cwds)
    s_cwds.parent.mkdir(parents=True, exist_ok=True)
    s_cwds.write_text(json.dumps({"observed_cwds": [str(wt_dir)]}), encoding="utf-8")
    out_cwds = agy_guard.evaluate_hook("agy", "PreInvocation", {**p_cwds, "lastUserInput": "status"})
    assert "audit-w96-1" in out_cwds["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_cold_read_skips_web_uds_and_action_prompt_blocks_4b_predispatch(w96_env: Dict[str, Path]) -> None:
    home, broot, rt, jdir = w96_env["home"], w96_env["bridge_root"], w96_env["rt"], w96_env["jobs"]
    repo = w96_env["non_tmp"] / "repo_cold"
    _init_git_repo(repo)
    cold_unavail = repo / "pkg" / "cold_unavail.py"
    cold_contend = repo / "pkg" / "cold_contend.py"
    cold_timeout = repo / "pkg" / "cold_timeout.py"
    _write_large_code(cold_unavail, "cu", fn_count=130)  # >390L
    _write_large_code(cold_contend, "cc", fn_count=130)
    _write_large_code(cold_timeout, "ct", fn_count=130)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    with _capture_uds(rt) as uds_srv:
        # Part A1: 4B unavailable -> cold >350L read does not dispatch
        r1 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"conversationId": "c-unavail", "cwd": str(repo), "toolCall": {"id": "u1", "name": "read_file", "args": {"Path": str(cold_unavail)}}},
        )
        assert r1 == {"decision": "allow"}
        assert uds_srv.wait_for(1, timeout=0.15) == []

        # Start mock 4B HTTP server for contention, timeout, and prompt-routing checks
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mock4BHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            llm_url = f"http://127.0.0.1:{port}/v1/chat/completions"
            cfg_dir = home / ".config" / "agy-gemini-bridge"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "guard.json").write_text(
                json.dumps({"mode": "hybrid", "autopilot": True, "background_dispatch": True, "local_llm_auto": True, "local_llm_url": llm_url}),
                encoding="utf-8",
            )
            hp = home / ".cache" / "agy-gemini-bridge" / "local_llm_health.json"
            hp.parent.mkdir(parents=True, exist_ok=True)
            hp.write_text(json.dumps({"healthy": True, "llm_url": llm_url, "checked_at": time.time(), "ttl_s": 180}), encoding="utf-8")

            # Part A2: 4B lock contended -> still no dispatch
            lock_p = broot / "00_STATE" / "local_4b_sync.lock"
            lock_p.parent.mkdir(parents=True, exist_ok=True)
            lfd = os.open(str(lock_p), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(lfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                r2 = agy_guard.evaluate_hook(
                    "agy",
                    "PreToolUse",
                    {"conversationId": "c-contend", "cwd": str(repo), "toolCall": {"id": "u2", "name": "read_file", "args": {"Path": str(cold_contend)}}},
                )
                assert r2 == {"decision": "allow"}
            finally:
                fcntl.flock(lfd, fcntl.LOCK_UN)
                os.close(lfd)
            assert uds_srv.wait_for(1, timeout=0.15) == []

            # Part A3: A slow 4B endpoint is not contacted by native reads.
            _Mock4BHandler.requests.clear()
            _Mock4BHandler.delay_s = 2.4
            r3 = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {"conversationId": "c-timeout", "cwd": str(repo), "toolCall": {"id": "u3", "name": "read_file", "args": {"Path": str(cold_timeout)}}},
            )
            assert r3 == {"decision": "allow"}
            assert uds_srv.wait_for(1, timeout=0.15) == []
            assert _Mock4BHandler.requests == []

            # Part B: Engineering action prompts NEVER fire local :11435 4B background Q&A pre-dispatch
            _Mock4BHandler.requests.clear()
            _Mock4BHandler.delay_s = 0.0
            action_prompts = (
                "\u4fee\u5fa9\u5df2\u77e5\u554f\u984c\u4e26\u5408\u5165 PR",
                "\u8acb\u89e3\u91cb\u70ba\u4ec0\u9ebc\u4fee\u5fa9\u5df2\u77e5\u554f\u984c\u4e26\u5408\u5165 PR \u6703\u963b\u585e",
                "Explain why the PR merge fix is failing and debug the regression",
                "\u512a\u5316\u4e26\u91cd\u69cb\u9019\u500b\u6a21\u584a\uff0c\u6392\u67e5\u5347\u7d1a\u53d7\u963b\u539f\u56e0",
                "Explain how Python asyncio works. " + ("detail " * 400),  # >2500 chars
            )
            for idx, prompt_txt in enumerate(action_prompts):
                ci = agy_guard.classify_prompt_intent(prompt_txt)
                assert ci["dispatch_decision"] != "bg_predispatch_eligible", prompt_txt
                agy_guard.evaluate_hook(
                    "agy",
                    "PreInvocation",
                    {"conversationId": f"c-act-{idx}", "cwd": str(repo), "lastUserInput": prompt_txt},
                )
            time.sleep(0.15)
            assert len(_Mock4BHandler.requests) == 0
            assert list(jdir.glob("*.json")) == []

            # Positive control: pure short Q&A <= 2500 chars still routes to local 4B
            qa_prompt = "Compare SQLite WAL mode vs DELETE journal mode for hook state"
            ci_qa = agy_guard.classify_prompt_intent(qa_prompt)
            assert ci_qa["dispatch_decision"] == "bg_predispatch_eligible"
            qa_res = agy_guard.evaluate_hook(
                "agy",
                "PreInvocation",
                {"conversationId": "c-qa-ok", "cwd": str(repo), "lastUserInput": qa_prompt},
            )
            qa_msg = qa_res["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "Local :11435" in qa_msg
            job_files = list(jdir.glob("*.json"))
            assert len(job_files) == 1
            assert json.loads(job_files[0].read_text(encoding="utf-8"))["pool"] == "local-llm"
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=1.0)


def _assert_deep_cold_read(repo: Path, home: Path, deep_py: Path) -> None:
    for path in (deep_py, deep_py.parent / "nonexistent" / "x.py"):
        assert agy_guard._find_git_root_dir(str(path)) == str(repo.resolve())
    payload = {
        "conversationId": "c-deep-read", "cwd": str(home),
        "toolCall": {"id": "dr-1", "name": "read_file", "args": {"Path": str(deep_py)}},
    }
    assert agy_guard.evaluate_hook("agy", "PreToolUse", payload) == {"decision": "allow"}
    reply = {**payload, "toolResponse": {"output": deep_py.read_text(encoding="utf-8")}}
    assert agy_guard.evaluate_hook("agy", "PostToolUse", reply) == {}


def test_deep_cold_read_never_requests_web_dispatch(w96_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the dispatch boundary even where AF_UNIX binding is unavailable."""
    repo = w96_env["non_tmp"] / "repo_deep"
    _init_git_repo(repo)
    rel = "a/b/c/d/e/f/deep_mod.py"
    deep_py = repo / rel
    sha = _write_large_code(deep_py, "deep")
    frames = Mock(return_value=1)
    monkeypatch.setattr(agy_guard, "_resolve_hot_mcp_sock", lambda: "/unused.sock")
    monkeypatch.setattr(agy_guard, "_fire_and_forget_uds_frames", frames)
    _assert_deep_cold_read(repo, w96_env["home"], deep_py)
    frames.assert_not_called()

    # Positive control: explicit M2 work reaches the same frame boundary.
    swarm = {
        "conversationId": "c-deep-m2", "cwd": str(repo),
        "toolCall": {"id": "sw-1", "name": "swarm", "args": {
            "action": "add", "name": "worker-m2", "workspace": "share", "brief": f"Edit {deep_py} carefully",
        }},
    }
    assert agy_guard.evaluate_hook("agy", "PreToolUse", swarm)["decision"] == "allow"
    frames.assert_called_once()
    params = frames.call_args.args[0][0]["params"]
    assert params["source"] == "m2_hook"
    assert params["files"] == [rel]
    assert params["file_hashes"] == {rel: sha}


def test_blind_audit_4_preexisting_fixes(w96_env: Dict[str, Path]) -> None:
    home, broot, rt, tdir = w96_env["home"], w96_env["bridge_root"], w96_env["rt"], w96_env["telemetry"]
    repo = w96_env["non_tmp"] / "repo_4fixes"
    _init_git_repo(repo)
    deep_py = repo / "a" / "b" / "c" / "d" / "e" / "f" / "deep_mod.py"
    _write_large_code(deep_py, "deep", fn_count=130)  # >390L, >=6 levels below .git
    miss2_py = repo / "a" / "b" / "c" / "d" / "e" / "f" / "miss_two.py"
    _write_large_code(miss2_py, "m2", fn_count=100)  # >300L
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    # 1. Long >64-char sidecar audit ID surfaces once and does NOT re-surface infinitely
    long_aid = "audit_long_" + ("x" * 70)
    assert len(long_aid) > 64
    audits_dir = broot / "00_STATE" / "swarm_sidecar" / "audits"
    audits_dir.mkdir(parents=True, exist_ok=True)
    res_md = broot / "03_ARCHIVE" / "w96_long_id_audit.md"
    res_md.parent.mkdir(parents=True, exist_ok=True)
    res_md.write_text("# Result: long-id\nFinding: single-surface verified.\n", encoding="utf-8")
    (audits_dir / "long_id_audit.meta.json").write_text(
        json.dumps({
            "id": long_aid,
            "job_id": "bg-long-1",
            "worktree": str(repo.resolve()),
            "git_common_dir": str((repo / ".git").resolve()),
            "result_path": str(res_md),
            "created_at_ts": time.time(),
        }),
        encoding="utf-8",
    )
    conv_l = {"conversationId": "conv-long-aid", "cwd": str(repo)}
    out_l1 = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv_l, "lastUserInput": "status"})
    assert long_aid in out_l1["injectSteps"][0]["systemMessage"]["systemMessage"]
    out_l2 = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv_l, "lastUserInput": "status"})
    assert out_l2 == {}

    # 2. Resolve a deeply nested file, but never dispatch for a native read.
    with _capture_uds(rt) as uds_srv:
        _assert_deep_cold_read(repo, home, deep_py)
        assert uds_srv.wait_for(1, timeout=0.15) == []

        # 3. _build_swarm_m2_footer still dispatches background Web digest when sync 4B takes >1.5s (<=6.0s)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mock4BHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            llm_url = f"http://127.0.0.1:{port}/v1/chat/completions"
            cfg_dir = home / ".config" / "agy-gemini-bridge"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "guard.json").write_text(
                json.dumps({"mode": "hybrid", "local_llm_auto": True, "local_llm_url": llm_url, "m2_max_bg_web_tabs": 2}),
                encoding="utf-8",
            )
            hp = home / ".cache" / "agy-gemini-bridge" / "local_llm_health.json"
            hp.parent.mkdir(parents=True, exist_ok=True)
            hp.write_text(json.dumps({"healthy": True, "llm_url": llm_url, "checked_at": time.time(), "ttl_s": 180}), encoding="utf-8")
            _Mock4BHandler.requests.clear()
            _Mock4BHandler.delay_s = 1.65

            # 3 files >250L: first 2 succeed via 4B at 1.65s each (3.3s), 3rd hits 4.5s synth_deadline -> missed after >1.5s
            miss3_py = repo / "a" / "b" / "c" / "d" / "e" / "f" / "miss_three.py"
            miss4_py = repo / "a" / "b" / "c" / "d" / "e" / "f" / "miss_four.py"
            _write_large_code(miss3_py, "m3", fn_count=100)
            _write_large_code(miss4_py, "m4", fn_count=100)
            r_sw = agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "conversationId": "c-m2-6s",
                    "cwd": str(repo),
                    "toolCall": {
                        "id": "sw-6s",
                        "name": "swarm",
                        "args": {
                            "action": "add",
                            "name": "worker-m2",
                            "workspace": "share",
                            "brief": f"Edit {miss2_py} and {miss3_py} and {miss4_py} carefully",
                        },
                    },
                },
            )
            assert r_sw["decision"] == "allow"
            # The only dispatches belong to M2 after >1.5s sync 4B.
            frames_m2 = uds_srv.wait_for(1, timeout=1.5)
            assert frames_m2 and all(f["params"].get("source") == "m2_hook" for f in frames_m2)
        finally:
            _Mock4BHandler.delay_s = 0.0
            srv.shutdown()
            srv.server_close()
            th.join(timeout=1.0)

    # 4. analytics._expand_consumed_refs & _fold_auto_sp: empty lists fall back to scalars; empty events ignored
    brc_tdir = w96_env["tmp"] / "brc_telemetry"
    brc_tdir.mkdir(parents=True, exist_ok=True)
    today_s = "2026-12-08"
    rows = [
        {
            "schema_version": 2,
            "event_id": "e_scalar_fb",
            "ts": f"{today_s}T10:00:00Z",
            "ts_utc": f"{today_s}T10:00:00Z",
            "date_local": today_s,
            "event": "bridge_result_consumed",
            "event_type": "bridge_result_consumed",
            "episode_id": 1,
            "session_hash": "sh_1",
            "agy_session_id": "conv-1",
            "digest_keys": [],
            "file_shas": [],
            "task_ids": [],
            "digest_key": "dk_scalar_1",
            "file_sha": "fsha_scalar_1",
            "task_id": "tid_scalar_1",
            "source_kind": "pre_read_digest",
            "workspace_hash": "ws_1",
            "mode": "hybrid",
            "status": "ok",
            "synthetic": False,
        },
        {
            "schema_version": 2,
            "event_id": "e_empty_brc",
            "ts": f"{today_s}T10:01:00Z",
            "ts_utc": f"{today_s}T10:01:00Z",
            "date_local": today_s,
            "event": "bridge_result_consumed",
            "event_type": "bridge_result_consumed",
            "episode_id": 1,
            "session_hash": "sh_1",
            "agy_session_id": "conv-1",
            "digest_keys": [],
            "file_shas": [],
            "task_ids": [],
            "source_kind": "pre_read_digest",
            "workspace_hash": "ws_1",
            "mode": "hybrid",
            "status": "ok",
            "synthetic": False,
        },
    ]
    (brc_tdir / "guard_funnel.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    summary = analytics.summarize_guard_funnel_auto_triggers(brc_tdir, today_only=True, today_str=today_s)
    assert len(summary["consumed_refs"]) == 1
    assert summary["consumed_refs"][0]["digest_key"] == "dk_scalar_1"
    assert summary["consumed_refs"][0]["file_sha"] == "fsha_scalar_1"
    assert summary["consumed_refs"][0]["task_id"] == "tid_scalar_1"
    assert len(summary["adoption_events_ts"]) == 1
