#!/usr/bin/env python3
"""Regression and property tests for Wave 9.5 Guard (B1, B2, B3, B4, B5, B7)."""

from __future__ import annotations

import concurrent.futures
import hashlib
import http.server
import json
import os
import shutil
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

for _p in (REPO_ROOT, SCRIPTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import agy_guard  # noqa: E402
import pool_router  # noqa: E402


class _Mock4BServerHandler(http.server.BaseHTTPRequestHandler):
    requests: List[Dict[str, Any]] = []
    delay_s: float = 0.0
    reply_text: str = "Purpose: Core order processor. Invariants: idempotency key and lock ordering."
    lock = threading.Lock()

    def log_message(self, *_args: Any) -> None:
        return

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else "{}"
        parsed = json.loads(raw)
        with self.__class__.lock:
            self.__class__.requests.append(parsed)
        if self.__class__.delay_s > 0:
            time.sleep(self.__class__.delay_s)
        body = json.dumps({"choices": [{"message": {"content": self.__class__.reply_text}}]}).encode("utf-8")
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


def _write_code_py(path: Path, prefix: str, fn_count: int = 120, secret_line: str = "") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f'"""Module {path.name} ({prefix})."""', "", f"class {prefix.title()}Service:"]
    if secret_line:
        lines.append(f'    TOKEN = "{secret_line}"')
    lines.append("    def run(self, x: int) -> int:")
    lines.append("        return x + 1")
    for idx in range(fn_count):
        lines.append(f"def {prefix}_fn_{idx}(val: int) -> int:")
        lines.append(f"    # padded comment for {prefix} operation index {idx}")
        lines.append(f"    return val + {idx}")
    txt = "\n".join(lines) + "\n"
    path.write_text(txt, encoding="utf-8")
    return hashlib.sha256(txt.encode("utf-8")).hexdigest()


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


@pytest.fixture
def w95_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    non_tmp_base = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    non_tmp_dir = Path(tempfile.mkdtemp(prefix="agy_w95_test_", dir=str(non_tmp_base)))
    home = non_tmp_dir / "home"
    broot = tmp_path / "bridge_work"
    tdir = tmp_path / "telemetry"
    cdir = tmp_path / "cache"
    jdir = cdir / "jobs"
    for d in (home, broot, tdir, cdir, jdir):
        d.mkdir(parents=True, exist_ok=True)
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
    monkeypatch.delenv("AGY_GUARD_ROOT_SESSION", raising=False)
    try:
        yield {"tmp": tmp_path, "non_tmp": non_tmp_dir, "home": home, "bridge_root": broot, "telemetry": tdir, "cache": cdir, "jobs": jdir}
    finally:
        shutil.rmtree(non_tmp_dir, ignore_errors=True)


def test_p1_worktrees_unwhitelisted_shared_session_and_non_git_coord(w95_env: Dict[str, Path]) -> None:
    home, broot = w95_env["home"], w95_env["bridge_root"]
    agy_guard._TMP_GIT_CACHE.clear()

    # 1. Whitelist invariants: pytest-of-*, /tmp/tmp*, and narrow .gemini subdirs stay whitelisted;
    #    ~/.gemini/.../worktrees/ and /tmp/*-wt-* git worktrees are NOT whitelisted.
    assert agy_guard._is_whitelisted_path("/tmp/pytest-of-u/pytest-0/repo/a.py") is True
    assert agy_guard._is_whitelisted_path("/tmp/tmp123/a.py") is True
    assert agy_guard._is_whitelisted_path(str(home / ".gemini" / "antigravity-cli" / "brain" / "c1" / "notes.md")) is True
    assert agy_guard._is_whitelisted_path(str(home / ".gemini" / "config" / "settings.json")) is True
    assert agy_guard._is_whitelisted_path(str(home / ".gemini" / "antigravity-cli" / "worktrees" / "wt1" / "a.py")) is False
    assert agy_guard._is_whitelisted_path(str(home / ".gemini" / "antigravity" / "worktrees" / "wt1" / "a.py")) is False

    base_tmp = Path(tempfile.mkdtemp(prefix="w95_p1_", dir="/tmp"))
    try:
        main_repo = base_tmp / "main_repo"
        _init_git_repo(main_repo)
        f_main = main_repo / "pkg" / "main_mod.py"
        _write_code_py(f_main, "mainmod", fn_count=120)
        _git(main_repo, "add", "-A")
        _git(main_repo, "commit", "-m", "init")

        wt_cli = home / ".gemini" / "antigravity-cli" / "worktrees" / "wt-cli"
        _git(main_repo, "worktree", "add", "-b", "swarm/w95/cli", str(wt_cli))
        f_cli_1 = wt_cli / "pkg" / "cli_one.py"
        f_cli_2 = wt_cli / "pkg" / "cli_two.py"
        _write_code_py(f_cli_1, "clione", fn_count=120)
        _write_code_py(f_cli_2, "clitwo", fn_count=120)

        wt_tmp = base_tmp / "myrepo-wt-1"
        _git(main_repo, "worktree", "add", "-b", "swarm/w95/tmpwt", str(wt_tmp))
        f_tmp_1 = wt_tmp / "pkg" / "tmp_one.py"
        f_tmp_2 = wt_tmp / "pkg" / "tmp_two.py"
        _write_code_py(f_tmp_1, "tmpone", fn_count=120)
        _write_code_py(f_tmp_2, "tmptwo", fn_count=120)

        plain_tmp = base_tmp / "plain_scratch" / "note.py"
        _write_code_py(plain_tmp, "plain", fn_count=120)

        assert agy_guard._is_whitelisted_path(str(f_tmp_1)) is False
        assert agy_guard._is_whitelisted_path(str(plain_tmp)) is True

        # Canonical session key shared across main checkout and linked worktrees
        sk_main = agy_guard._session_key_filename("agy", {"conversationId": "conv-p1", "cwd": str(main_repo)})
        sk_cli = agy_guard._session_key_filename("agy", {"conversationId": "conv-p1", "cwd": str(wt_cli)})
        sk_tmp = agy_guard._session_key_filename("agy", {"conversationId": "conv-p1", "cwd": str(wt_tmp)})
        assert sk_main == sk_cli == sk_tmp

        # Non-git fallback remains distinct
        sk_nongit = agy_guard._session_key_filename("agy", {"conversationId": "conv-p1", "cwd": str(home)})
        assert sk_nongit != sk_main

        # Reading >300L in ~/.gemini/.../worktrees/ enforces budget & shares budget with main checkout
        r1 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"conversationId": "conv-wt-cli", "cwd": str(wt_cli), "toolCall": {"id": "c1", "name": "read_file", "args": {"Path": str(f_cli_1)}}},
        )
        assert r1["decision"] == "allow"
        r2 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"conversationId": "conv-wt-cli", "cwd": str(main_repo), "toolCall": {"id": "c2", "name": "read_file", "args": {"Path": str(f_cli_2)}}},
        )
        assert r2["decision"] == "deny"
        assert "large file" in r2["reason"].lower()

        # Reading >300L in /tmp/*-wt-* enforces budget across 2 files (read 1 in wt_tmp, read 2 in wt_tmp -> deny)
        t1 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"conversationId": "conv-wt-tmp", "cwd": str(wt_tmp), "toolCall": {"id": "t1", "name": "read_file", "args": {"Path": str(f_tmp_1)}}},
        )
        assert t1["decision"] == "allow"
        t2 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"conversationId": "conv-wt-tmp", "cwd": str(wt_tmp), "toolCall": {"id": "t2", "name": "read_file", "args": {"Path": str(f_tmp_2)}}},
        )
        assert t2["decision"] == "deny"

        # Plain non-git /tmp file stays whitelisted even after budget
        t3 = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"conversationId": "conv-wt-tmp", "cwd": str(wt_tmp), "toolCall": {"id": "t3", "name": "read_file", "args": {"Path": str(plain_tmp)}}},
        )
        assert t3["decision"] == "allow"

        # B4(guard): Non-git Coordinator cwd (home) resolves worktree paths, compiles >=2-file packet, and injects lifecycle rule
        sw_res = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {
                "conversationId": "conv-coord-nongit",
                "cwd": str(home),
                "toolCall": {
                    "id": "sw-p1",
                    "name": "swarm",
                    "args": {
                        "action": "add",
                        "name": "core-wt",
                        "workspace": "share",
                        "brief": f"Edit {f_tmp_1} and {f_cli_1} carefully.",
                    },
                },
            },
        )
        assert sw_res["decision"] == "allow"
        brief_out = sw_res["overwrite"]["brief"]
        assert "VERIFIED FILE MAP" in brief_out
        assert "pkg/tmp_one.py" in brief_out and "pkg/cli_one.py" in brief_out
        assert "04_SNAPSHOTS/worker_packets/" in brief_out
        assert "Keep worker context <200K" in brief_out
        assert len(list((broot / "04_SNAPSHOTS" / "worker_packets").glob("*.md"))) == 1
    finally:
        shutil.rmtree(base_tmp, ignore_errors=True)


def test_p2_intra_file_burst_gate_cached_digest_and_4b_hardening(w95_env: Dict[str, Path]) -> None:
    home, broot, tdir = w95_env["home"], w95_env["bridge_root"], w95_env["telemetry"]
    repo = w95_env["non_tmp"] / "repo_p2"
    _init_git_repo(repo)

    f_burst = repo / "pkg" / "burst_mod.py"
    _write_code_py(f_burst, "burst", fn_count=150)  # >450L
    f_edit = repo / "pkg" / "edit_mod.py"
    _write_code_py(f_edit, "editm", fn_count=150)  # >450L
    f_cached = repo / "pkg" / "cached_mod.py"
    sha_cached = _write_code_py(f_cached, "cached", fn_count=100)  # >300L
    f_cold = repo / "pkg" / "cold_big.py"
    _write_code_py(f_cold, "coldbig", fn_count=200, secret_line="sk-live-secret-token-1234567890")  # >600L & >6500 chars
    f_secret = repo / "secrets" / "prod.env.py"
    _write_code_py(f_secret, "secenv", fn_count=140)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")

    # 1. B3: 4 parallel 200L slices on one >400L file deny on slice #2 (frl[fh] > 300)
    conv_burst = {"conversationId": "conv-burst", "cwd": str(repo)}
    b1 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv_burst, "toolCall": {"id": "b-1", "name": "read_file", "args": {"Path": str(f_burst), "StartLine": 1, "EndLine": 200}}},
    )
    assert b1["decision"] == "allow"
    b2 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv_burst, "toolCall": {"id": "b-2", "name": "read_file", "args": {"Path": str(f_burst), "StartLine": 201, "EndLine": 400}}},
    )
    assert b2["decision"] == "deny"
    assert "large file" in b2["reason"].lower()

    # Surgical <=80L edit slices still pass when frl[fh] <= 300
    conv_surg = {"conversationId": "conv-surg", "cwd": str(repo)}
    s1 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv_surg, "toolCall": {"id": "s-1", "name": "read_file", "args": {"Path": str(f_edit), "StartLine": 1, "EndLine": 180}}},
    )
    assert s1["decision"] == "allow"
    s2 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv_surg, "toolCall": {"id": "s-2", "name": "read_file", "args": {"Path": str(f_edit), "StartLine": 250, "EndLine": 310}}},
    )
    assert s2["decision"] == "allow"

    # 2. B2: Cached digest hit returns 1-shot deny with inline digest + bridge_result_consumed,
    #    and follow-up <=150L slice passes untouched.
    dkey = pool_router.compute_digest_key({"pkg/cached_mod.py": sha_cached}, schema_ver="v1")
    dp_rel = f"04_SNAPSHOTS/digests/{dkey[:16]}.md"
    pool_router.write_file_digest(
        dkey,
        "# Result: pkg/cached_mod.py\nPurpose: Cached service module.\nInvariants: deterministic digest hit.",
        meta={"key": dkey, "task_id": "t_w95_cached", "files": ["pkg/cached_mod.py"], "file_hashes": {"pkg/cached_mod.py": sha_cached}},
        root=broot,
    )
    conv_cached = {"conversationId": "conv-cached-hit", "cwd": str(repo)}
    hit_resp = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv_cached, "toolCall": {"id": "ch-1", "name": "read_file", "args": {"Path": str(f_cached)}}},
    )
    assert hit_resp["decision"] == "deny"
    assert dp_rel in hit_resp["reason"]
    assert "Cached service module" in hit_resp["reason"]
    assert "overwrite" not in hit_resp
    follow_slice = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {**conv_cached, "toolCall": {"id": "ch-2", "name": "read_file", "args": {"Path": str(f_cached), "StartLine": 10, "EndLine": 120}}},
    )
    assert follow_slice == {"decision": "allow"}
    funnel = _read_jsonl(tdir / "guard_funnel.jsonl")
    pre_cons = [e for e in funnel if e.get("event") == "bridge_result_consumed" and e.get("source_kind") == "pre_read_digest"]
    assert len(pre_cons) == 1
    assert pre_cons[0]["digest_key"] == dkey
    assert pre_cons[0]["artifact_content_sha256"] == sha_cached
    assert pre_cons[0]["result_path"] == dp_rel

    # 3. B7: 4 parallel cold-cache wide read_file calls complete <=2.5s with <=1 :11435 request,
    #    input strictly <=6500 chars, and secret redacted.
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Mock4BServerHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        _Mock4BServerHandler.requests.clear()
        _Mock4BServerHandler.delay_s = 0.25
        llm_url = f"http://127.0.0.1:{port}/v1/chat/completions"
        cfg_dir = home / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "guard.json").write_text(json.dumps({"mode": "hybrid", "local_llm_url": llm_url}), encoding="utf-8")
        hp = home / ".cache" / "agy-gemini-bridge" / "local_llm_health.json"
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(json.dumps({"healthy": True, "llm_url": llm_url, "checked_at": time.time(), "ttl_s": 180}), encoding="utf-8")

        def _do_cold_read(idx: int) -> Dict[str, Any]:
            return agy_guard.evaluate_hook(
                "agy",
                "PreToolUse",
                {
                    "conversationId": f"conv-cold-{idx}",
                    "cwd": str(repo),
                    "toolCall": {"id": f"cr-{idx}", "name": "read_file", "args": {"Path": str(f_cold)}},
                },
            )

        t0 = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(_do_cold_read, range(4)))
        elapsed = time.monotonic() - t0
        assert elapsed <= 2.5
        assert len(_Mock4BServerHandler.requests) <= 1
        assert len(_Mock4BServerHandler.requests) == 1
        req_msgs = _Mock4BServerHandler.requests[0]["messages"]
        total_chars = sum(len(str(m.get("content") or "")) for m in req_msgs)
        assert total_chars <= 6500
        joined_req = "\n".join(str(m.get("content") or "") for m in req_msgs)
        assert "sk-live-secret-token" not in joined_req
        assert any(r["decision"] == "deny" and "Core order processor" in r["reason"] for r in results)

        # Slow >2.0s 4B times out cleanly and fails open without writing empty Tier-0 stub
        _Mock4BServerHandler.requests.clear()
        _Mock4BServerHandler.delay_s = 2.6
        f_slow = repo / "pkg" / "slow_big.py"
        sha_slow = _write_code_py(f_slow, "slowbig", fn_count=140)
        t_slow0 = time.monotonic()
        slow_res = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"conversationId": "conv-slow-4b", "cwd": str(repo), "toolCall": {"id": "sl-1", "name": "read_file", "args": {"Path": str(f_slow)}}},
        )
        assert (time.monotonic() - t_slow0) <= 2.4
        assert slow_res == {"decision": "allow"}
        dk_slow = pool_router.compute_digest_key({"pkg/slow_big.py": sha_slow}, schema_ver="v1")
        assert not (broot / "04_SNAPSHOTS" / "digests" / f"{dk_slow[:16]}.md").exists()
    finally:
        srv.shutdown()
        srv.server_close()
        th.join(timeout=1.0)

    # 4. hooks.json timeout bumped from 3 -> 5
    hooks_data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    pre_hooks = hooks_data["agy-gemini-bridge-guard"]["PreToolUse"]
    read_entry = next(h for h in pre_hooks if "read_file" in h["matcher"])
    assert read_entry["hooks"][0]["timeout"] == 5


def test_p3_preinvocation_200k_compact_advisory_and_tail_guards(w95_env: Dict[str, Path]) -> None:
    home = w95_env["home"]
    cid = "conv-w95-p3"
    tx_dir = home / ".gemini" / "antigravity-cli" / "brain" / cid / ".system_generated" / "logs"
    tx_dir.mkdir(parents=True, exist_ok=True)
    tx_path = tx_dir / "transcript.jsonl"

    def _write_tx(usage_records: List[Dict[str, Any]], *, extra_tail_kb: int = 0, bad_tail_line: bool = False) -> None:
        buf = bytearray()
        for rec in usage_records:
            buf.extend((json.dumps(rec) + "\n").encode("utf-8"))
        if extra_tail_kb > 0:
            # Include multibyte UTF-8 so a seek boundary splits inside multibyte sequences
            chunk_unit = ("utf8_\u4e2d\u6587_" * 200)
            per_line = json.dumps({"type": "TOOL_OUTPUT", "output": chunk_unit}) + "\n"
            b_line = per_line.encode("utf-8")
            count = max(1, (extra_tail_kb * 1024) // len(b_line) + 1)
            for _ in range(count):
                buf.extend(b_line)
        if bad_tail_line:
            buf.extend(b'{"type":"PLANNER_RESPONSE","input_tokens":999')
        tx_path.write_bytes(bytes(buf))

    # Synthetic transcript with >40 KiB trailing tool output + split multibyte UTF-8 + truncated final line
    # Multiple usage lines must NOT be summed (only latest 205K counts).
    _write_tx(
        [
            {"type": "PLANNER_RESPONSE", "input_tokens": 50_000, "cache_read_tokens": 50_000},
            {"type": "PLANNER_RESPONSE", "input_tokens": 5_000, "cache_read_tokens": 200_000},
        ],
        extra_tail_kb=48,
        bad_tail_line=True,
    )
    assert agy_guard._read_transcript_latest_context_tokens(str(tx_path)) == 205_000

    # 1) 205K -> emits injectSteps once
    r_205 = agy_guard.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": cid, "cwd": str(home), "lastUserInput": "continue"},
    )
    steps_205 = r_205.get("injectSteps") or []
    assert len(steps_205) == 1
    msg_205 = steps_205[0]["systemMessage"]["systemMessage"]
    assert "205K tokens (>=200K)" in msg_205
    assert "/compact" in msg_205
    assert "205K mid_zero" in msg_205

    # 2) 220K -> same 200K bucket, does NOT re-fire
    _write_tx(
        [{"type": "PLANNER_RESPONSE", "input_tokens": 20_000, "cache_read_tokens": 200_000}],
        extra_tail_kb=44,
    )
    r_220 = agy_guard.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": cid, "cwd": str(home), "lastUserInput": "continue"},
    )
    assert r_220 == {}

    # 3) 305K -> crosses 300K bucket, fires again
    _write_tx([{"type": "PLANNER_RESPONSE", "promptTokenCount": 305_000}], extra_tail_kb=44)
    r_305 = agy_guard.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": cid, "cwd": str(home), "lastUserInput": "continue"},
    )
    msg_305 = (r_305.get("injectSteps") or [{}])[0].get("systemMessage", {}).get("systemMessage", "")
    assert "305K tokens (>=200K)" in msg_305

    # 4) >40% compaction drop to 90K -> increments compact_epoch_id, silent at 90K
    _write_tx([{"type": "COMPACT"}, {"type": "PLANNER_RESPONSE", "input_tokens": 10_000, "cache_read_tokens": 80_000}], extra_tail_kb=1)
    r_90 = agy_guard.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": cid, "cwd": str(home), "lastUserInput": "continue"},
    )
    assert r_90 == {}

    # 5) Grows back to 205K -> re-arms and fires!
    _write_tx([{"type": "PLANNER_RESPONSE", "input_tokens": 5_000, "cache_read_tokens": 200_000}], extra_tail_kb=2)
    r_rearm = agy_guard.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": cid, "cwd": str(home), "lastUserInput": "continue"},
    )
    msg_rearm = (r_rearm.get("injectSteps") or [{}])[0].get("systemMessage", {}).get("systemMessage", "")
    assert "205K tokens (>=200K)" in msg_rearm

    # 6) Non-AGY (claude) PostToolUse fallback also surfaces advisory
    claude_tx = w95_env["tmp"] / "claude_tx.jsonl"
    claude_tx.write_text(json.dumps({"input_tokens": 5_000, "cache_read_tokens": 205_000}) + "\n", encoding="utf-8")
    cl_post = agy_guard.evaluate_hook(
        "claude",
        "PostToolUse",
        {
            "session_id": "cl-sess-1",
            "cwd": str(home),
            "transcript_path": str(claude_tx),
            "tool_name": "Read",
            "tool_input": {"file_path": str(home / "a.txt")},
        },
    )
    assert "210K tokens (>=200K)" in cl_post["hookSpecificOutput"]["additionalContext"]
