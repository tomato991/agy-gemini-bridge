#!/usr/bin/env python3
"""Property and unit tests for Wave 9 PR 9.2 (INV-W9-3 context packet and agy_worker_exec)."""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
WORKER_EXEC_PATH = REPO_ROOT / "scripts" / "agy_worker_exec.py"

for _p in (REPO_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import agy_guard  # noqa: E402
import pool_router  # noqa: E402


class _Digest4BHandler(http.server.BaseHTTPRequestHandler):
    requests: List[Dict[str, Any]] = []
    delay_s: float = 0.0
    reply_text: str = "Purpose: Auth session manager. Invariants: lock ordering and token TTL check."

    def log_message(self, *_args: Any) -> None:
        return

    def do_GET(self) -> None:
        body = json.dumps({"data": [{"id": "qwen3.5-4b"}]}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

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


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)


def _write_large_py(path: Path, fn_prefix: str, count: int = 90) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f'"""Module {path.name} handles {fn_prefix} operations."""', "", f"class {fn_prefix.title()}Manager:"]
    lines.append("    def validate(self, token: str) -> bool:")
    lines.append("        return bool(token)")
    for i in range(count):
        lines.append(f"def {fn_prefix}_step_{i}(val: int) -> int:")
        lines.append("    x = val + 1")
        lines.append(f"    return x + {i}")
    txt = "\n".join(lines) + "\n"
    path.write_text(txt, encoding="utf-8")
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()


@pytest.fixture
def w9_p2_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    home = tmp_path / "home"
    broot = tmp_path / "bridge_work"
    tdir = tmp_path / "telemetry"
    cdir = tmp_path / "cache"
    jdir = cdir / "jobs"
    repo = tmp_path / "repo"
    for d in (home, broot, tdir, cdir, jdir, repo):
        d.mkdir(parents=True, exist_ok=True)
    _init_git_repo(repo)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(cdir))
    monkeypatch.setenv("AGY_BRIDGE_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_GUARD_JOBS_DIR", str(jdir))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_BRIDGE_AUTOPILOT", "1")
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.delenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", raising=False)
    monkeypatch.delenv("AGY_LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_SOURCE_METADATA", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    return {"home": home, "bridge_root": broot, "telemetry": tdir, "cache": cdir, "jobs": jdir, "repo": repo}


def test_inv_w9_3_cold_cache_sync_digest_4b_and_tier0_fallback_and_packet(
    w9_p2_env: Dict[str, Path],
) -> None:
    home, broot, tdir, repo = w9_p2_env["home"], w9_p2_env["bridge_root"], w9_p2_env["telemetry"], w9_p2_env["repo"]

    # Create 3 >250L files, commit, then dirty one for git diff hunk extraction
    f1 = repo / "pkg" / "auth_core.py"
    f2 = repo / "pkg" / "session_store.py"
    f3 = repo / "pkg" / "rate_limiter.py"
    _write_large_py(f1, "auth", count=90)
    _write_large_py(f2, "sess", count=90)
    _write_large_py(f3, "rate", count=90)
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

    # Dirty auth_core.py so hunk headers appear
    f1.write_text(f1.read_text(encoding="utf-8") + "\ndef auth_dirty_hook() -> int:\n    return 7\n", encoding="utf-8")
    sha1 = hashlib.sha256(f1.read_bytes()).hexdigest()
    sha2 = hashlib.sha256(f2.read_bytes()).hexdigest()
    sha3 = hashlib.sha256(f3.read_bytes()).hexdigest()

    # 1) Mock healthy :11435 4B fast response -> single-file cold cache synthesis + sha256 match
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Digest4BHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        _Digest4BHandler.requests.clear()
        _Digest4BHandler.delay_s = 0.0
        llm_url = f"http://127.0.0.1:{port}/v1/chat/completions"
        cfg_dir = home / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "guard.json").write_text(json.dumps({"local_llm_url": llm_url}), encoding="utf-8")
        hp = home / ".cache" / "agy-gemini-bridge" / "local_llm_health.json"
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(
            json.dumps({"healthy": True, "llm_url": llm_url, "checked_at": time.time(), "ttl_s": 180}),
            encoding="utf-8",
        )

        res1 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-w9-p2-4b",
                "cwd": str(repo),
                "toolCall": {
                    "id": "sw-p2-1",
                    "name": "swarm",
                    "args": {"action": "add", "name": "core-auth", "workspace": "share", "brief": "Implement fix in pkg/auth_core.py"},
                },
            },
        )
        assert res1["decision"] == "allow"
        brief1 = res1["overwrite"]["brief"]
        assert len(brief1) <= 10500
        assert "VERIFIED FILE MAP" in brief1
        assert "AuthManager" in brief1
        assert "Auth session manager" in brief1
        assert "PYTEST_ADDOPTS=" in brief1 and "agy-exec" in brief1
        dk1 = pool_router.compute_digest_key({"pkg/auth_core.py": sha1}, schema_ver="v1")
        workspace = pool_router.digest_workspace_hash(repo)
        dig1 = Path(pool_router.read_file_digest(dk1, root=broot, file_sha256=sha1, workspace_hash=workspace)["digest_path"])
        assert dig1.is_file()
        dig1_txt = dig1.read_text(encoding="utf-8")
        assert sha1 in dig1_txt
        assert "Dirty hunks:" in dig1_txt
        assert len(_Digest4BHandler.requests) == 1

        # Dedup offload_events.jsonl for same (agy_session_id, sha)
        res1_dup = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-w9-p2-4b",
                "cwd": str(repo),
                "toolCall": {
                    "id": "sw-p2-1b",
                    "name": "swarm",
                    "args": {"action": "add", "name": "core-auth2", "workspace": "share", "brief": "Patch pkg/auth_core.py"},
                },
            },
        )
        assert res1_dup["decision"] == "allow"
        ev_rows = [json.loads(ln) for ln in (tdir / "offload_events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        csyn = [e for e in ev_rows if e.get("source") == "coord_sync_digest"]
        assert len(csyn) == 1
        # Collect alone is not delivery. The inlined brief provides that evidence.
        assert csyn[0]["consumed_by_agy"] is False
        funnel = [json.loads(ln) for ln in (tdir / "guard_funnel.jsonl").read_text().splitlines()]
        refs = [ref for e in funnel if e["event"] == "swarm_digest_inlined" for ref in e["digest_refs"]]
        assert refs[0]["task_id"] == csyn[0]["task_id"]
        assert refs[0]["trace_id"] == refs[1]["trace_id"] == csyn[0]["offload_id"]
        assert refs[0]["attempt_id"] == refs[1]["attempt_id"] == csyn[0]["attempt_id"]
        assert refs[0]["file_hash"] == agy_guard._sha256_short(str(f1.resolve()), 12)
        assert refs[0]["artifact_content_sha256"] == sha1
        assert refs[0]["read_range"] == "full"
        assert csyn[0]["artifact_content_sha256"] == sha1

        # 2) Timeout / unreachable 4B fallback -> immediate Tier-0 AST synthesis + multi-file worker packet (>=3 files)
        _Digest4BHandler.delay_s = 3.2
        hp.write_text(
            json.dumps({"healthy": True, "llm_url": llm_url, "checked_at": time.time(), "ttl_s": 180}),
            encoding="utf-8",
        )
        res_multi = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-w9-p2-multi",
                "cwd": str(repo),
                "toolCall": {
                    "id": "sw-p2-multi",
                    "name": "swarm",
                    "args": {
                        "action": "add",
                        "name": "core-multi",
                        "workspace": "share",
                        "brief": "Refactor pkg/auth_core.py, pkg/session_store.py, and pkg/rate_limiter.py",
                    },
                },
            },
        )
        assert res_multi["decision"] == "allow"
        brief_m = res_multi["overwrite"]["brief"]
        assert len(brief_m) <= 10500
        assert "04_SNAPSHOTS/worker_packets/" in brief_m
        assert "Do not full-read files covered in this packet; only slice <=120L around edit anchors." in brief_m
        assert "SessManager" in brief_m and "RateManager" in brief_m
        pkt_files = list((broot / "04_SNAPSHOTS" / "worker_packets").glob("*.md"))
        assert len(pkt_files) == 1
        pkt_txt = pkt_files[0].read_text(encoding="utf-8")
        assert "pkg/session_store.py" in pkt_txt and "pkg/rate_limiter.py" in pkt_txt

        for rel, fsha in (("pkg/session_store.py", sha2), ("pkg/rate_limiter.py", sha3)):
            dk = pool_router.compute_digest_key({rel: fsha}, schema_ver="v1")
            dp = Path(pool_router.read_file_digest(dk, root=broot, file_sha256=fsha, workspace_hash=workspace)["digest_path"])
            assert dp.is_file()
            assert fsha in dp.read_text(encoding="utf-8")
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=1.0)


def test_match_m1_readonly_role_generic_names_and_write_safety(w9_p2_env: Dict[str, Path]) -> None:
    repo = w9_p2_env["repo"]
    # Generic worker name with explicit read-only / exploration brief MUST be caught
    ro_cases = [
        ("worker-1", "Explore auth/ and trace all session validation paths, read-only, report findings", ""),
        ("helper-a", "Perform a blind audit of mcp_server.py and summarize all risks without editing", ""),
        ("w9-check", "Investigate the entire codebase architecture and report findings (do not edit)", ""),
    ]
    for idx, (wname, brief, ws) in enumerate(ro_cases):
        res = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-m1-gen",
                "cwd": str(repo),
                "toolCall": {
                    "id": f"m1-ro-{idx}",
                    "name": "swarm",
                    "args": {"action": "add", "name": wname, "brief": brief, **({"workspace": ws} if ws else {})},
                },
            },
        )
        assert res["decision"] == "deny", (wname, brief)

    # Write/edit/fix/implement workers (or share/branch) MUST NOT be misclassified
    wr_cases = [
        ("worker-1", "Implement fix in mcp_server.py and write unit tests", ""),
        ("helper-a", "Audit auth.py and patch the token expiry bug", ""),
        ("audit-fix", "Fix failing pytest in tests/test_auth.py", ""),
        ("researcher-1", "Inspect foo.py and summarize", "share"),
    ]
    for idx, (wname, brief, ws) in enumerate(wr_cases):
        res = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-m1-wr",
                "cwd": str(repo),
                "toolCall": {
                    "id": f"m1-wr-{idx}",
                    "name": "swarm",
                    "args": {"action": "add", "name": wname, "brief": brief, **({"workspace": ws} if ws else {})},
                },
            },
        )
        assert res["decision"] == "allow", (wname, brief)


def test_agy_worker_exec_passthrough_compact_4b_redaction_and_selftest(
    w9_p2_env: Dict[str, Path],
) -> None:
    cdir, tdir = w9_p2_env["cache"], w9_p2_env["telemetry"]
    env = dict(os.environ)

    # 1. --self-test exits 0
    st_proc = subprocess.run([sys.executable, str(WORKER_EXEC_PATH), "--self-test"], capture_output=True, text=True, env=env, check=False)
    assert st_proc.returncode == 0, st_proc.stderr
    assert "PASS" in st_proc.stdout

    # 2. Passthrough <= 4096B preserves exact stdout and exit code with 0 spill files
    small = subprocess.run(
        [sys.executable, str(WORKER_EXEC_PATH), "--", sys.executable, "-c", "import sys; sys.stdout.write('SMALL_OK\\n'); sys.exit(7)"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert small.returncode == 7
    assert small.stdout == "SMALL_OK\n"
    assert not (cdir / "cmd_logs").exists()

    # 3. Default PYTEST_ADDOPTS injected when unset and cmd invokes pytest
    py_env_chk = subprocess.run(
        [sys.executable, str(WORKER_EXEC_PATH), "--cmd", "true pytest && printf '%s' \"$PYTEST_ADDOPTS\""],
        capture_output=True,
        text=True,
        env={k: v for k, v in env.items() if k != "PYTEST_ADDOPTS"},
        check=False,
    )
    assert py_env_chk.returncode == 0
    assert "--tb=short" in py_env_chk.stdout

    # 4. Failing > 4KB triggers spill (0600), secret redaction, <= 3000 chars, and 4B summary + offload_events dedup
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Digest4BHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        _Digest4BHandler.requests.clear()
        _Digest4BHandler.delay_s = 0.0
        _Digest4BHandler.reply_text = "Root cause: ValueError at worker_mod.py:88"
        env_4b = {**env, "AGY_LOCAL_LLM_URL": f"http://127.0.0.1:{port}/v1/chat/completions", "AGY_BRIDGE_AGY_SESSION_ID": "conv-wexec-4b"}
        noisy_fail_cmd = (
            f"{sys.executable} -c \""
            "import sys; print('sk-worker-secret-9876543210'); "
            "print('\\n'.join(f'E   fail error line {i} ' + ('X'*55) for i in range(80))); "
            "sys.exit(4)\""
        )
        b64 = base64.b64encode(noisy_fail_cmd.encode("utf-8")).decode("ascii")
        p_fail = subprocess.run([sys.executable, str(WORKER_EXEC_PATH), "--b64-cmd", b64], capture_output=True, text=True, env=env_4b, check=False)
        assert p_fail.returncode == 4
        assert p_fail.stdout.startswith("[agy-exec compacted ")
        assert "exit=4" in p_fail.stdout
        assert len(p_fail.stdout) <= 3001
        assert "sk-worker-secret" not in p_fail.stdout
        assert "worker_mod.py:88" in p_fail.stdout
        assert len(_Digest4BHandler.requests) == 1
        assert _Digest4BHandler.requests[0]["max_tokens"] == 250

        # Repeat -> deduped offload_events.jsonl
        p_fail2 = subprocess.run([sys.executable, str(WORKER_EXEC_PATH), "--b64-cmd", b64], capture_output=True, text=True, env=env_4b, check=False)
        assert p_fail2.returncode == 4
        ev_rows = [json.loads(ln) for ln in (tdir / "offload_events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        w4b = [e for e in ev_rows if e.get("source") == "worker_cmd_4b"]
        assert len(w4b) == 1
        assert w4b[0]["consumed_by_agy"] is True
        assert w4b[0]["agy_session_id"] == "conv-wexec-4b"
        logs = list((cdir / "cmd_logs").glob("*.log"))
        assert len(logs) == 1
        assert stat.S_IMODE(logs[0].stat().st_mode) == 0o600
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=1.0)


def test_pr94_utf8_cap_no_double_compact_tier0_refresh_4b_shortcircuit_and_m1_negation(
    w9_p2_env: Dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib
    import mcp_server

    repo, cdir, broot = w9_p2_env["repo"], w9_p2_env["cache"], w9_p2_env["bridge_root"]
    env = dict(os.environ)

    # 1. Multi-byte UTF-8 >4096B output -> <=3500B UTF-8 from agy_worker_exec, and PostToolUse does NOT double-compact
    utf8_cmd = f"{sys.executable} -c \"import sys; print('\\u9519\\u8bef\\u8be6\\u60c5_' * 800); sys.exit(2)\""
    p_u8 = subprocess.run([sys.executable, str(WORKER_EXEC_PATH), "--cmd", utf8_cmd], capture_output=True, text=True, env=env, check=False)
    assert p_u8.returncode == 2
    assert p_u8.stdout.startswith("[agy-exec compacted ")
    assert len(p_u8.stdout.encode("utf-8")) <= 3501
    before_logs = set((cdir / "cmd_logs").glob("*.log"))
    post_res = agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            "conversationId": "conv-nodbl",
            "cwd": str(repo),
            "toolCall": {"id": "tc-nodbl", "name": "run_command", "args": {"CommandLine": "pytest"}},
            "tool_response": {"exitCode": 2, "output": p_u8.stdout},
        },
    )
    assert post_res == {}
    assert set((cdir / "cmd_logs").glob("*.log")) == before_logs

    # 2. Tier-0 sync digest treated as stale by mcp_server bridge_digest so background LLM upgrade queues
    mod_f = repo / "src" / "tier0_up.py"
    mod_f.parent.mkdir(parents=True, exist_ok=True)
    mod_f.write_text("\n".join(f"def fn_{i}():\n    return {i}" for i in range(160)) + "\n", encoding="utf-8")
    rel = "src/tier0_up.py"
    sha = hashlib.sha256(mod_f.read_bytes()).hexdigest()
    dkey = pool_router.compute_digest_key({rel: sha}, schema_ver="v1")
    pool_router.write_file_digest(dkey, f"# Result: {rel}\nsha256: {sha}\n", meta={"key": dkey, "tier": "tier0_ast_sync", "files": [rel], "file_hashes": {rel: sha}}, root=broot)
    with mock.patch.object(pool_router, "generate_local_4b_digest", return_value="Summary: upgraded 4B") as spy_up:
        uds_res = mcp_server._handle_uds_op("bridge_digest", {"project": str(repo), "files": [rel], "file_hashes": {rel: sha}, "background": True, "prefer_local_llm": True}, {"cwd": str(repo)})
        assert uds_res["queued"] is True and uds_res.get("digest_cache_hit") is not True
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            cur_hit = pool_router.read_file_digest(dkey, root=broot) or {}
            if (cur_hit.get("meta") or {}).get("tier") == "tier1_4b":
                break
            time.sleep(0.02)
        assert (pool_router.read_file_digest(dkey, root=broot) or {}).get("meta", {}).get("tier") == "tier1_4b"
        assert spy_up.call_count == 1

    # 3. PreToolUse(swarm) 4B timeout short-circuits remaining cold files to instant Tier-0 AST
    cold_files = []
    for i in range(3):
        fp = repo / "src" / f"cold_{i}.py"
        fp.write_text("\n".join(f"def c{i}_{j}():\n    return {j}" for j in range(150)) + "\n", encoding="utf-8")
        cold_files.append(f"src/cold_{i}.py")
    hc_p = Path(env["HOME"]) / ".cache" / "agy-gemini-bridge" / "local_llm_health.json"
    hc_p.parent.mkdir(parents=True, exist_ok=True)
    hc_p.write_text(json.dumps({"healthy": True, "checked_at": time.time(), "ttl_s": 300.0, "llm_url": "http://127.0.0.1:11435/v1/chat/completions", "models": ["qwen3.5-4b"]}), encoding="utf-8")
    with mock.patch.object(pool_router, "generate_local_4b_digest", return_value="") as spy_4b:
        res_sw = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"conversationId": "conv-4b-sc", "cwd": str(repo), "toolCall": {"id": "tc-sc", "name": "swarm", "args": {"action": "add", "name": "coder-sc", "workspace": "share", "brief": "Edit " + " ".join(cold_files)}}},
        )
    assert spy_4b.call_count == 1
    assert "overwrite" in res_sw and all(f in res_sw["overwrite"]["brief"] for f in cold_files)

    # 4. M1 Chinese negations and negated refactor/apply/implement/fix
    for idx, (wn, br, exp) in enumerate([
        ("worker-cn", "\u5ba1\u67e5 auth.py\uff0c\u53ea\u8bfb\u4e0d\u6539\uff0c\u4e0d\u8981\u4fee\u6539\u4ee3\u7801", "deny"),
        ("worker-en", "Audit mcp_server.py without refactoring, applying, implementing, or fixing anything", "deny"),
        ("worker-wr", "Fix bug in auth.py without modifying tests", "allow"),
    ]):
        m1_r = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"conversationId": "conv-m1-neg", "cwd": str(repo), "toolCall": {"id": f"m1n-{idx}", "name": "swarm", "args": {"action": "add", "name": wn, "brief": br}}},
        )
        assert m1_r["decision"] == exp, (wn, br)

    # 5. Record-before-claim in _record_worker_4b_event + synthetic propagation
    import analytics
    wexec = importlib.import_module("scripts.agy_worker_exec") if "scripts.agy_worker_exec" in sys.modules else None
    if wexec is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location("agy_worker_exec_mod", str(WORKER_EXEC_PATH))
        assert spec and spec.loader
        wexec = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wexec)
    monkeypatch.setenv("AGY_BRIDGE_SYNTHETIC", "1")
    with mock.patch.object(analytics, "record_event", side_effect=RuntimeError("boom")):
        wexec._record_worker_4b_event(raw_bytes_len=5000, summary_text="sum", model="qwen3.5-4b", latency_s=0.1, full_sha="ab" * 32)
    seen_p = cdir / "worker_4b_seen.json"
    assert not seen_p.is_file() or f"worker-default:{'ab' * 32}" not in seen_p.read_text(encoding="utf-8")
    with mock.patch.object(analytics, "record_event", return_value={}) as spy_rec:
        wexec._record_worker_4b_event(raw_bytes_len=5000, summary_text="sum", model="qwen3.5-4b", latency_s=0.1, full_sha="ab" * 32)
    assert spy_rec.call_count == 1
    assert spy_rec.call_args.kwargs.get("synthetic") is True
