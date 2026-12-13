#!/usr/bin/env python3
"""Behavior tests for Wave 9.8 guard breaker gate, schema seal, audit dedup, subdir CWD, and UDS precision."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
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
            json.dumps({"epoch_id": "w98-ep-1", "sock_path": str(self.sock_path), "pid": os.getpid()}),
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
def w98_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    non_tmp_base = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    non_tmp_dir = Path(tempfile.mkdtemp(prefix="agy_w98_test_", dir=str(non_tmp_base)))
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
    monkeypatch.delenv("AGY_BRIDGE_AGY_SESSION_ID", raising=False)
    for env_k in agy_guard.EXEMPT_ENV_VARS:
        monkeypatch.delenv(env_k, raising=False)
    try:
        yield {
            "home": home,
            "bridge_root": broot,
            "telemetry": tdir,
            "cache": cdir,
            "jobs": jdir,
            "rt": rt,
            "non_tmp": non_tmp_dir,
        }
    finally:
        shutil.rmtree(non_tmp_dir, ignore_errors=True)


def test_web_circuit_breaker_helper_and_gates_speculative_web_dispatch(
    w98_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    home, broot, tdir, rt = w98_env["home"], w98_env["bridge_root"], w98_env["telemetry"], w98_env["rt"]
    bp = broot / "00_STATE" / "web_circuit_breaker.json"
    bp.parent.mkdir(parents=True, exist_ok=True)

    # 1. Helper edge cases: missing, corrupt, expired, open=False, non-finite, active open
    assert agy_guard._is_web_circuit_breaker_open(broot) is False
    bp.write_text("{corrupt json", encoding="utf-8")
    assert agy_guard._is_web_circuit_breaker_open(broot) is False
    bp.write_text(json.dumps({"open": True, "expires_at_ts": time.time() - 10.0}), encoding="utf-8")
    assert agy_guard._is_web_circuit_breaker_open(broot) is False
    bp.write_text(json.dumps({"open": False, "expires_at_ts": time.time() + 120.0}), encoding="utf-8")
    assert agy_guard._is_web_circuit_breaker_open(broot) is False
    bp.write_text(json.dumps({"open": True, "expires_at_ts": float("nan")}), encoding="utf-8")
    assert agy_guard._is_web_circuit_breaker_open(broot) is False
    bp.write_text(json.dumps({"open": True, "until_ts": time.time() + 180.0}), encoding="utf-8")
    assert agy_guard._is_web_circuit_breaker_open(broot) is True
    bp.write_text(json.dumps({"open": True, "expires_at_ts": time.time() + 180.0, "reason": "proxy_outage"}), encoding="utf-8")
    assert agy_guard._is_web_circuit_breaker_open(broot) is True

    # Setup git repo with one cached file and one uncached large file (>350L)
    repo = w98_env["non_tmp"] / "repo_breaker"
    _init_git_repo(repo)
    f_cached = repo / "pkg" / "cached_mod.py"
    f_cold = repo / "pkg" / "uncached_big.py"
    f_cold2 = repo / "pkg" / "uncached_big2.py"
    f_cold3 = repo / "pkg" / "uncached_big3.py"
    sha_cached = _write_large_py(f_cached, "cached", fn_count=105)
    _write_large_py(f_cold, "cold", fn_count=130)
    _write_large_py(f_cold2, "cold2", fn_count=130)
    _write_large_py(f_cold3, "cold3", fn_count=130)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    dkey_cached = pool_router.compute_digest_key({"pkg/cached_mod.py": sha_cached})
    cached = pool_router.write_file_digest(
        dkey_cached, "Purpose: cached_mod verified.", root=broot, file_sha256=sha_cached,
        workspace_hash=pool_router.digest_workspace_hash(repo), meta={"task_id": "t_cb_cached", "tier": "tier2_web"})
    cached_rel = cached.relative_to(broot).as_posix()

    # Mark local 4B unhealthy so speculative fallback would target Web if breaker were closed
    hp = home / ".cache" / "agy-gemini-bridge" / "local_llm_health.json"
    hp.parent.mkdir(parents=True, exist_ok=True)
    hp.write_text(json.dumps({"healthy": False, "checked_at": time.time(), "ttl_s": 180}), encoding="utf-8")
    monkeypatch.setattr(agy_guard, "_compute_m2_bg_web_tabs", lambda *_a, **_kw: 2)

    with _UdsCaptureServer(rt / "w98_brk.sock", rt / "active_epoch.json") as uds_srv:
        # 2. _build_swarm_m2_footer skips Web predigest when breaker is open while inlining cached digest + Tier-0 map
        sw_resp = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-w98-brk",
                "cwd": str(repo),
                "toolCall": {
                    "id": "sw-brk-1",
                    "name": "swarm",
                    "args": {
                        "action": "add",
                        "name": "core-py",
                        "workspace": "share",
                        "brief": f"Edit {f_cached} and {f_cold} cleanly.",
                    },
                },
            },
        )
        assert sw_resp["decision"] == "allow"
        sw_txt = json.dumps(sw_resp)
        assert cached_rel in sw_txt
        assert "uncached_big.py" in sw_txt
        assert uds_srv.wait_for(1, timeout=0.15) == []

        # 3. <=80L surgical slice remains 100% unblocked and dispatches 0 UDS frames
        slice_resp = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-w98-brk",
                "cwd": str(repo),
                "toolCall": {
                    "id": "rd-slice-80",
                    "name": "read_file",
                    "args": {"Path": str(f_cold2), "StartLine": 1, "EndLine": 80},
                },
            },
        )
        assert slice_resp == {"decision": "allow"}
        assert uds_srv.wait_for(1, timeout=0.15) == []

        # 4. Native reads skip speculative dispatch even for uncached files.
        cold_resp = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-w98-brk",
                "cwd": str(repo),
                "toolCall": {"id": "rd-cold-1", "name": "read_file", "args": {"Path": str(f_cold2)}},
            },
        )
        assert cold_resp["decision"] == "allow"
        assert "Cached structural digest served" not in cold_resp.get("reason", "")
        assert uds_srv.wait_for(1, timeout=0.15) == []

        # 5. A cached digest cannot substitute for native reads.
        cached_resp = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-w98-brk",
                "cwd": str(repo),
                "toolCall": {"id": "rd-cached-1", "name": "read_file", "args": {"Path": str(f_cached)}},
            },
        )
        assert cached_resp["decision"] == "allow"
        assert cached_rel not in json.dumps(cached_resp)

        # 6. Once the breaker clears, only the M2 dispatch resumes.
        bp.unlink()
        assert agy_guard._is_web_circuit_breaker_open(broot) is False
        agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-w98-brk-cold",
                "cwd": str(repo),
                "toolCall": {"id": "rd-cold-open", "name": "read_file", "args": {"Path": str(f_cold2)}},
            },
        )
        assert uds_srv.wait_for(1, timeout=0.15) == []

        sw_open_resp = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-w98-brk-2",
                "cwd": str(repo),
                "toolCall": {
                    "id": "sw-brk-2",
                    "name": "swarm",
                    "args": {
                        "action": "add",
                        "name": "core-py2",
                        "workspace": "share",
                        "brief": f"Edit {f_cold3} cleanly.",
                    },
                },
            },
        )
        assert sw_open_resp["decision"] == "allow"
        frames = uds_srv.wait_for(1, timeout=1.5)
        assert len(frames) == 1
        assert frames[0]["params"]["source"] == "m2_hook"
        assert frames[0]["params"]["files"] == ["pkg/uncached_big3.py"]

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    predisp_evs = [e for e in funnel if e.get("event") == "swarm_digest_predispatched"]
    assert len(predisp_evs) == 1
    assert predisp_evs[0]["files"] == ["pkg/uncached_big3.py"]
    pre_cons = [e for e in funnel if e.get("event") == "bridge_result_consumed" and e.get("source_kind") == "pre_read_digest"]
    assert pre_cons == []


def test_bridge_result_consumed_artifact_content_sha256_all_sources(w98_env: Dict[str, Path]) -> None:
    broot, cdir, tdir, jdir = w98_env["bridge_root"], w98_env["cache"], w98_env["telemetry"], w98_env["jobs"]
    repo = w98_env["non_tmp"] / "repo_schema"
    _init_git_repo(repo)
    f_mod = repo / "src" / "schema_mod.py"
    sha_mod = _write_large_py(f_mod, "sch", fn_count=105)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    cid = "conv-w98-schema"
    agy_guard.evaluate_hook("agy", "UserPromptSubmit", {"conversationId": cid, "cwd": str(repo), "prompt": "check status"})
    sess_files = sorted((cdir / "sessions").glob("*.json"))
    assert len(sess_files) == 1
    sess_file = sess_files[0]

    # Prepare result files on disk
    sa_res = broot / "03_ARCHIVE" / "sa_98" / "sa_98.result.md"
    lc_res = broot / "03_ARCHIVE" / "lc_98" / "lc_98.result.md"
    bg_res = broot / "03_ARCHIVE" / "bg_98" / "bg_98.result.md"
    sc_res = broot / "03_ARCHIVE" / "sc_98" / "sc_98.result.md"
    arch_res = broot / "03_ARCHIVE" / "arch_98" / "arch_98.result.md"
    for p, txt in (
        (sa_res, "# Result: sa_98\nStop audit clean.\n"),
        (lc_res, "# Result: lc_98\nLog compressed clean.\n"),
        (bg_res, "# Result: bg_98\nBG job output.\n"),
        (sc_res, "# Result: sc_98\nSidecar audit output.\n"),
        (arch_res, "# Result: arch_98\nArchive read output.\n"),
    ):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(txt, encoding="utf-8")

    bg_disk_sha = hashlib.sha256(bg_res.read_bytes()).hexdigest()
    sc_disk_sha = hashlib.sha256(sc_res.read_bytes()).hexdigest()
    arch_disk_sha = hashlib.sha256(arch_res.read_bytes()).hexdigest()

    st_data = json.loads(sess_file.read_text(encoding="utf-8"))
    now = time.time()
    st_data.update({
        "last_stop_audit_diff_hash": "diff_sa_98",
        "last_stop_audit_at": now - 1.0,
        "last_stop_audit_cwd": os.path.realpath(str(repo)),
        "last_log_compress_sha": "log_sha_98",
        "last_log_compress_at": now - 1.0,
        "last_log_compress_cwd": os.path.realpath(str(repo)),
        "last_bg_job_id": "bg-job-98",
        "last_bg_job_at": now - 1.0,
        "last_bg_job_cwd": os.path.realpath(str(repo)),
    })
    sess_file.write_text(json.dumps(st_data), encoding="utf-8")

    (jdir / "bg-sa-98.json").write_text(json.dumps({
        "job_id": "bg-sa-98", "task_id": "sa_98", "status": "done",
        "task_type": "blind-audit", "source": "stop_audit", "project": str(repo),
        "created_at_ts": now, "result_path": str(sa_res), "artifact_content_sha256": "art_sa_98",
    }), encoding="utf-8")
    (jdir / "bg-lc-98.json").write_text(json.dumps({
        "job_id": "bg-lc-98", "task_id": "lc_98", "status": "done",
        "task_type": "log-compress", "source": "log_compress", "project": str(repo),
        "created_at_ts": now, "result_path": str(lc_res), "file_sha": "file_sha_lc_98",
    }), encoding="utf-8")
    # bg_job intentionally omits artifact_content_sha256/file_sha so it hashes bg_res on disk
    (jdir / "bg-job-98.json").write_text(json.dumps({
        "job_id": "bg-job-98", "task_id": "bg_98", "status": "done",
        "task_type": "research", "source": "mcp_background", "project": str(repo),
        "created_at_ts": now, "result_path": str(bg_res),
    }), encoding="utf-8")

    audits_dir = broot / "00_STATE" / "swarm_sidecar" / "audits"
    audits_dir.mkdir(parents=True, exist_ok=True)
    # sidecar_audit omits artifact_content_sha256/file_sha so it hashes sc_res on disk while keeping diff_sha in file_sha
    (audits_dir / "sc_98.meta.json").write_text(json.dumps({
        "id": "sc_aud_98", "job_id": "bg-sc-98", "task_id": "sc_98",
        "worktree": str(repo), "diff_sha": "diff_sc_98", "result_path": str(sc_res),
    }), encoding="utf-8")

    ups_resp = agy_guard.evaluate_hook("agy", "UserPromptSubmit", {"conversationId": cid, "cwd": str(repo), "prompt": "continue"})
    ups_txt = json.dumps(ups_resp)
    assert "sa_98" in ups_txt and "lc_98" in ups_txt and "bg_98" in ups_txt and "sc_98" in ups_txt

    # pre_read_digest
    _write_cached_digest(broot, "src/schema_mod.py", sha_mod, "Purpose: schema_mod digest.", "t_sch_98")
    pre_resp = agy_guard.evaluate_hook(
        "agy", "PreToolUse",
        {"conversationId": cid, "cwd": str(repo), "toolCall": {"id": "rd-sch-1", "name": "read_file", "args": {"Path": str(f_mod)}}},
    )
    assert pre_resp["decision"] == "allow"

    # Archive consumption requires successful PostToolUse.
    arch_resp = agy_guard.evaluate_hook(
        "agy", "PreToolUse",
        {"conversationId": cid, "cwd": str(repo), "toolCall": {"id": "rd-arch-98", "name": "read_file", "args": {"Path": str(arch_res)}}},
    )
    assert arch_resp == {"decision": "allow"}
    assert not any(e.get("source_kind") == "archive_read" for e in _read_jsonl(tdir / "guard_funnel.jsonl"))
    agy_guard.evaluate_hook(
        "agy", "PostToolUse",
        {"conversationId": cid, "cwd": str(repo), "toolCall": {"id": "rd-arch-98", "name": "read_file", "args": {"Path": str(arch_res)}},
         "toolResponse": {"output": arch_res.read_text()}},
    )

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    by_kind = {e.get("source_kind"): e for e in funnel if e.get("event") == "bridge_result_consumed"}
    assert set(by_kind.keys()) == {"stop_audit", "log_compress", "bg_job", "sidecar_audit", "archive_read"}
    assert by_kind["stop_audit"]["artifact_content_sha256"] == "art_sa_98"
    assert by_kind["stop_audit"]["file_sha"] == "art_sa_98"
    assert by_kind["log_compress"]["artifact_content_sha256"] == "file_sha_lc_98"
    assert by_kind["bg_job"]["artifact_content_sha256"] == bg_disk_sha
    assert by_kind["sidecar_audit"]["artifact_content_sha256"] == sc_disk_sha
    assert by_kind["sidecar_audit"]["file_sha"] == "diff_sc_98"
    assert "pre_read_digest" not in by_kind
    assert by_kind["archive_read"]["artifact_content_sha256"] == arch_disk_sha


def test_seen_sidecar_audit_ids_survives_80_tool_ids_and_legacy_compat(w98_env: Dict[str, Path]) -> None:
    broot, cdir, tdir = w98_env["bridge_root"], w98_env["cache"], w98_env["telemetry"]
    repo = w98_env["non_tmp"] / "repo_sc_dedup"
    _init_git_repo(repo)
    target = repo / "pkg" / "small.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(f"x_{i} = {i}" for i in range(40)) + "\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    audits_dir = broot / "00_STATE" / "swarm_sidecar" / "audits"
    audits_dir.mkdir(parents=True, exist_ok=True)
    sc_res = broot / "03_ARCHIVE" / "sc_dedup" / "sc_dedup.result.md"
    sc_res.parent.mkdir(parents=True, exist_ok=True)
    sc_res.write_text("# Result: sc_dedup\nFinding: dedup check.\n", encoding="utf-8")
    aid = "sc_audit_persist_1"
    (audits_dir / "sc_persist.meta.json").write_text(json.dumps({
        "id": aid,
        "job_id": "bg-sc-persist",
        "worktree": str(repo.resolve()),
        "git_common_dir": str((repo / ".git").resolve()),
        "artifact_content_sha256": "art_sc_persist",
        "result_path": str(sc_res),
    }), encoding="utf-8")

    cid = "conv-w98-sc-dedup"
    r1 = agy_guard.evaluate_hook("agy", "UserPromptSubmit", {"conversationId": cid, "cwd": str(repo), "prompt": "status"})
    assert "Finding: dedup check." in json.dumps(r1)

    # Rotate seen_tool_ids past MAX_SEEN_TOOL_IDS (64) with 85 small read calls
    for idx in range(85):
        resp = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": cid,
                "cwd": str(repo),
                "toolCall": {"id": f"rot-{idx}", "name": "read_file", "args": {"Path": str(target), "StartLine": 1, "EndLine": 10}},
            },
        )
        assert resp == {"decision": "allow"}

    sess_files = sorted((cdir / "sessions").glob("*.json"))
    assert len(sess_files) == 1
    st_saved = json.loads(sess_files[0].read_text(encoding="utf-8"))
    exp_sha16 = agy_guard._sha256_short(aid, 16)
    assert exp_sha16 in st_saved["seen_sidecar_audit_ids"]
    assert len(st_saved["seen_tool_ids"]) <= agy_guard.MAX_SEEN_TOOL_IDS

    # Subsequent UserPromptSubmit must NOT re-surface the already-consumed sidecar audit
    r2 = agy_guard.evaluate_hook("agy", "UserPromptSubmit", {"conversationId": cid, "cwd": str(repo), "prompt": "check again"})
    assert "Finding: dedup check." not in json.dumps(r2)

    # _fit_state_size preserves up to 32 seen_sidecar_audit_ids even under 64KB byte pressure
    pressured_auds = [f"aud_{i:04d}" for i in range(50)]
    pressured_state = agy_guard._normalize_state({
        "large_files": [f"/very/long/repo/path/segment_{i}/" + ("x" * 1800) for i in range(45)],
        "large_file_ids": [f"fid_{i}" for i in range(45)],
        "seen_tool_ids": [f"pre:t_{i}:allow" for i in range(64)],
        "seen_sidecar_audit_ids": pressured_auds,
    }, "agy")
    fitted = json.loads(agy_guard._fit_state_size(pressured_state).decode("utf-8"))
    assert len(fitted["seen_sidecar_audit_ids"]) == 32
    assert fitted["seen_sidecar_audit_ids"] == pressured_auds[-32:]

    # Legacy compatibility: sidecar_aud:<sha16> in seen_tool_ids still suppresses surfacing
    legacy_aid = "sc_legacy_compat_1"
    legacy_sha16 = agy_guard._sha256_short(legacy_aid, 16)
    legacy_st = {
        "seen_tool_ids": [f"sidecar_aud:{legacy_sha16}"],
        "seen_sidecar_audit_ids": [],
        "observed_git_roots": [str(repo.resolve())],
    }
    (audits_dir / "sc_persist.meta.json").write_text(json.dumps({
        "id": legacy_aid,
        "job_id": "bg-sc-legacy",
        "worktree": str(repo.resolve()),
        "git_common_dir": str((repo / ".git").resolve()),
        "result_path": str(sc_res),
    }), encoding="utf-8")
    assert agy_guard._find_completed_sidecar_audit_hint(legacy_st, cwd=str(repo)) is None

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    sc_cons = [e for e in funnel if e.get("event") == "bridge_result_consumed" and e.get("source_kind") == "sidecar_audit"]
    assert len(sc_cons) == 1


def test_find_completed_job_hint_subdirectory_cwd_and_rejects_sibling(w98_env: Dict[str, Path]) -> None:
    broot, jdir = w98_env["bridge_root"], w98_env["jobs"]
    repo = w98_env["non_tmp"] / "repo_sub"
    sub_dir = repo / "pkg" / "deep" / "sub"
    sibling = w98_env["non_tmp"] / "repo_sub_other"
    sub_dir.mkdir(parents=True, exist_ok=True)
    sibling.mkdir(parents=True, exist_ok=True)

    res_file = broot / "03_ARCHIVE" / "sa_sub_1" / "sa_sub_1.result.md"
    res_file.parent.mkdir(parents=True, exist_ok=True)
    res_file.write_text("# Result: sa_sub_1\nSubdir CWD match ok.\n", encoding="utf-8")

    now = time.time()
    (jdir / "bg-sub-1.json").write_text(json.dumps({
        "job_id": "bg-sub-1",
        "task_id": "sa_sub_1",
        "status": "done",
        "task_type": "blind-audit",
        "source": "stop_audit",
        "project": str(repo),
        "created_at_ts": now,
        "result_path": str(res_file),
        "artifact_content_sha256": "art_sub_1",
    }), encoding="utf-8")

    # 1. Subdirectory expected_cwd matches job["project"]
    st_sub = {
        "last_stop_audit_diff_hash": "diff_sub_1",
        "last_stop_audit_at": now - 1.0,
        "last_stop_audit_cwd": str(sub_dir),
    }
    cons: List[Dict[str, Any]] = []
    hint = agy_guard._find_completed_stop_audit_hint(st_sub, cwd=str(sub_dir), consumed_out=cons)
    assert hint is not None
    assert "Subdir CWD match ok." in hint
    assert cons and cons[0]["artifact_content_sha256"] == "art_sub_1"

    # 2. Unrelated sibling directory (/repo_sub_other) must NOT match job["project"] (/repo_sub)
    st_sib = {
        "last_stop_audit_diff_hash": "diff_sub_1",
        "last_stop_audit_at": now - 1.0,
        "last_stop_audit_cwd": str(sibling),
    }
    assert agy_guard._find_completed_stop_audit_hint(st_sib, cwd=str(sibling)) is None


def test_pre_read_digest_tool_use_id_replay_idempotency_and_partial_uds_failure(
    w98_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    broot, cdir, tdir, rt = w98_env["bridge_root"], w98_env["cache"], w98_env["telemetry"], w98_env["rt"]
    repo = w98_env["non_tmp"] / "repo_replay_uds"
    _init_git_repo(repo)
    f_idem = repo / "pkg" / "idem.py"
    f_fail0 = repo / "pkg" / "fail0.py"
    f_ok1 = repo / "pkg" / "ok1.py"
    sha_idem = _write_large_py(f_idem, "idem", fn_count=105)
    sha0 = _write_large_py(f_fail0, "fail0", fn_count=50)
    sha1 = _write_large_py(f_ok1, "ok1", fn_count=50)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    dkey = _write_cached_digest(broot, "pkg/idem.py", sha_idem, "Purpose: idem digest.", "t_idem")
    conv = {"conversationId": "conv-w98-idem", "cwd": str(repo)}

    # Part A: Replay idempotency via pre:{tid}:allow
    call_payload = {
        **conv,
        "toolCall": {"id": "tid-replay-1", "name": "read_file", "args": {"Path": str(f_idem)}},
    }
    r1 = agy_guard.evaluate_hook("agy", "PreToolUse", call_payload)
    assert r1 == {"decision": "allow"}
    assert f"04_SNAPSHOTS/digests/{dkey[:16]}.md" not in json.dumps(r1)

    sess_files = sorted((cdir / "sessions").glob("*.json"))
    assert len(sess_files) == 1
    st_after = json.loads(sess_files[0].read_text(encoding="utf-8"))
    assert "pre:tid-replay-1:allow" in st_after["seen_tool_ids"]

    # Replay exact same tool_use_id: idempotent allow, no bridge_result_consumed
    r2 = agy_guard.evaluate_hook("agy", "PreToolUse", call_payload)
    assert r2 == r1

    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    pre_cons = [e for e in funnel if e.get("event") == "bridge_result_consumed" and e.get("source_kind") == "pre_read_digest"]
    assert pre_cons == []
    assert len([e for e in funnel if e["event"] == "guard_decision"]) == 1

    # Part B: Partial UDS send failure (frames[0] fails, frames[1] succeeds)
    real_socket_cls = socket.socket
    attempts = {"n": 0}

    class _FailingFirstSocket:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            return

        def __enter__(self) -> "_FailingFirstSocket":
            return self

        def __exit__(self, *_exc: Any) -> None:
            return

        def settimeout(self, _t: float) -> None:
            return

        def connect(self, _addr: Any) -> None:
            raise OSError("simulated uds failure on frame 0")

    def _socket_factory(*args: Any, **kwargs: Any) -> Any:
        if args and args[0] == socket.AF_UNIX:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return _FailingFirstSocket()
        return real_socket_cls(*args, **kwargs)

    with _UdsCaptureServer(rt / "w98_part.sock", rt / "active_epoch.json") as uds_srv:
        monkeypatch.setattr(socket, "socket", _socket_factory)
        disp: List[str] = []
        ok = agy_guard._fire_and_forget_uds_digest(
            str(repo),
            [("pkg/fail0.py", sha0, 1200, str(repo)), ("pkg/ok1.py", sha1, 1200, str(repo))],
            conv,
            max_tabs=2,
            dispatched_out=disp,
        )
        assert ok is True
        assert disp == ["pkg/ok1.py"]
        frames = uds_srv.wait_for(1, timeout=1.5)
        assert len(frames) == 1
        assert frames[0]["params"]["files"] == ["pkg/ok1.py"]

    inflight = json.loads((cdir / "m2_inflight.json").read_text(encoding="utf-8"))
    assert f"pkg/fail0.py|{sha0}" not in inflight
    assert f"pkg/ok1.py|{sha1}" in inflight
