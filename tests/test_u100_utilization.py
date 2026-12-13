#!/usr/bin/env python3
"""Mechanical verification gates (Gate 1..4) for 100x Web Gemini & Local-4B utilization."""
from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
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
import analytics  # noqa: E402
import pool_router  # noqa: E402
import usage_report  # noqa: E402
import web_relay  # noqa: E402


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolate HOME, telemetry, bridge_root, guard cache, and non-/tmp repo."""
    home = tmp_path / "home"
    tdir = tmp_path / "telemetry"
    broot = tmp_path / "bridge_work"
    cdir = tmp_path / "cache"
    non_tmp_base = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    repo = Path(tempfile.mkdtemp(prefix="agy_u100_repo_", dir=str(non_tmp_base)))
    for d in (home, tdir, broot, cdir):
        d.mkdir(parents=True, exist_ok=True)
    for var in agy_guard.EXEMPT_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_BRIDGE_DEFAULT_TELEMETRY_DIR", str(tdir))
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(broot))
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(cdir))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_BRIDGE_AUTO_WARM", "0")
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_MCP_ACTIVE_EPOCH_FILE", str(tmp_path / "no_epoch.json"))
    monkeypatch.setenv("AGY_GUARD_COALESCE_WINDOW_S", "0")
    monkeypatch.delenv("ANTIGRAVITY_SOURCE_METADATA", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_IN_PROGRESS_TTL_S", raising=False)
    for bucket in analytics._CACHES.values():
        bucket.clear()
    try:
        yield {"home": home, "telemetry": tdir, "bridge_root": broot, "cache": cdir, "repo": repo}
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def _write_py(path: Path, lines: int, *, wide_col: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pad = (" # " + ("x" * wide_col)) if wide_col > 0 else ""
    body = [f"def fn_{i}():{pad}" if i % 50 == 1 else f"    v_{i} = {i}{pad}" for i in range(1, lines + 1)]
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return path


def _read_funnel(tdir: Path) -> List[Dict[str, Any]]:
    fp = tdir / "guard_funnel.jsonl"
    if not fp.is_file():
        return []
    return [json.loads(ln) for ln in fp.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _session_files(cdir: Path) -> List[Path]:
    sdir = cdir / "sessions"
    if not sdir.is_dir():
        return []
    return [p for p in sdir.iterdir() if p.is_file() and p.name.endswith(".json") and not p.name.startswith(".")]


def _set_meta(monkeypatch: pytest.MonkeyPatch, cid: str, rcid: str) -> None:
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": cid, "rootConversationId": rcid}))


def _pre_read(fpath: Path, cwd: Path, *, cid: str, rcid: str, tid: str) -> Dict[str, Any]:
    return agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "cwd": str(cwd),
            "conversationId": cid,
            "rootConversationId": rcid,
            "tool_use_id": tid,
            "tool_name": "read_file",
            "tool_input": {"AbsolutePath": str(fpath)},
        },
    )


def _post_bridge(cwd: Path, *, cid: str, rcid: str, tid: str, ok: bool, bg: bool = False, err_text: str = "") -> Dict[str, Any]:
    body: Dict[str, Any] = {"ok": ok, "status": "done" if ok else "error"}
    if bg and ok:
        body = {"ok": True, "status": "running", "job": {"status": "running"}}
    if not ok and err_text:
        body["error"] = err_text
    return agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            "cwd": str(cwd),
            "conversationId": cid,
            "rootConversationId": rcid,
            "tool_use_id": tid,
            "tool_name": "mcp_agy-gemini-bridge_bridge_run",
            "tool_input": {"project": str(cwd), "background": bg, "prompt": "Analyze"},
            "tool_response": {"isError": not ok, "content": [{"type": "text", "text": json.dumps(body)}]},
        },
    )


def _swarm_add(repo: Path, name: str, brief: str, *, cid: str, tid: str, workspace: str = "inherit") -> Dict[str, Any]:
    return agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "cwd": str(repo),
            "conversationId": cid,
            "rootConversationId": cid,
            "tool_use_id": tid,
            "tool_name": "swarm",
            "tool_input": {"action": "add", "name": name, "brief": brief, "workspace": workspace},
        },
    )


# ---------------------------------------------------------------------------
# Gate 1: B8 Guard-Leak Reset + M1 State Machine + M3 Independent Child Cap
# ---------------------------------------------------------------------------


def test_gate1_b8_error_reset_zero_leaked_reads(isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, tdir, cdir = isolated_env["repo"], isolated_env["telemetry"], isolated_env["cache"]
    cid = "coord-b8-err"
    _set_meta(monkeypatch, cid, cid)

    f1 = _write_py(repo / "f1.py", 350)
    f2 = _write_py(repo / "f2.py", 350)
    assert _pre_read(f1, repo, cid=cid, rcid=cid, tid="r1")["decision"] == "allow"

    _post_bridge(repo, cid=cid, rcid=cid, tid="br-start", ok=True, bg=True)
    assert _pre_read(f2, repo, cid=cid, rcid=cid, tid="r3")["decision"] == "allow"

    _post_bridge(repo, cid=cid, rcid=cid, tid="br-err", ok=False, bg=True, err_text="timeout_waiting_for_gemini_ready")
    sfiles = _session_files(cdir)
    assert len(sfiles) == 1
    st = json.loads(sfiles[0].read_text(encoding="utf-8"))
    assert st["bridge_status"] == "idle"
    assert st["bridge_started_at"] is None
    assert st["bridge_in_flight_bg"] is False
    assert any(ev.get("event") == "b8_stale_reset" and ev.get("status") == "error_reset" for ev in _read_funnel(tdir))
    hint = _pre_read(f2, repo, cid=cid, rcid=cid, tid="r4")
    assert hint["decision"] == "allow" and "read_slices" in json.dumps(hint)


def test_gate1_b8_stale_91s_ttl_expired_and_negative_clock_jump(isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, tdir, cdir = isolated_env["repo"], isolated_env["telemetry"], isolated_env["cache"]
    cid = "coord-b8-ttl"
    _set_meta(monkeypatch, cid, cid)

    files = [_write_py(repo / f"ttl_{i}.py", 350) for i in range(3)]
    assert _pre_read(files[0], repo, cid=cid, rcid=cid, tid="t1")["decision"] == "allow"

    sfiles = _session_files(cdir)
    assert len(sfiles) == 1

    # Stale bridge_started_at = now - 91s -> resets immediately and recommends a narrower read
    st = json.loads(sfiles[0].read_text(encoding="utf-8"))
    st.update(bridge_status="in_progress", bridge_started_at=time.time() - 91.0, bridge_in_flight_bg=True)
    sfiles[0].write_text(json.dumps(st), encoding="utf-8")
    hint = _pre_read(files[1], repo, cid=cid, rcid=cid, tid="t3")
    assert hint["decision"] == "allow" and "read_slices" in json.dumps(hint)
    st_after = json.loads(sfiles[0].read_text(encoding="utf-8"))
    assert st_after["bridge_status"] == "idle"
    assert any(ev.get("event") == "b8_stale_reset" and ev.get("status") == "ttl_expired" for ev in _read_funnel(tdir))

    # Negative clock jump: bridge_started_at = now + 120s -> clamped safely, no infinite lock
    st_after.update(bridge_status="in_progress", bridge_started_at=time.time() + 120.0, bridge_in_flight_bg=True)
    sfiles[0].write_text(json.dumps(st_after), encoding="utf-8")
    hint = _pre_read(files[2], repo, cid=cid, rcid=cid, tid="t4")
    assert hint["decision"] == "allow" and "read_slices" in json.dumps(hint)
    assert json.loads(sfiles[0].read_text(encoding="utf-8"))["bridge_status"] == "idle"


def test_gate1_m1_readonly_role_redirect_and_local_exec_escape(isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, tdir = isolated_env["repo"], isolated_env["telemetry"]
    cid = "coord-m1-redir"
    _set_meta(monkeypatch, cid, cid)

    r1 = _swarm_add(repo, "planner-arch", "Analyze architecture of foo.py", cid=cid, tid="m1-r1")
    assert r1["decision"] == "deny"
    assert "mcp_agy-gemini-bridge_bridge_run" in r1["reason"]
    assert "[local-exec]" in r1["reason"]
    assert any(ev.get("event") == "readonly_role_redirected" for ev in _read_funnel(tdir))

    r2 = _swarm_add(repo, "planner-arch", "Analyze architecture of foo.py [local-exec]", cid=cid, tid="m1-r2")
    assert r2["decision"] == "allow"


def test_gate1_m1_failopen_retry_and_write_role_guards(isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, tdir = isolated_env["repo"], isolated_env["telemetry"]
    cid = "coord-m1-failopen"
    _set_meta(monkeypatch, cid, cid)

    f1 = _swarm_add(repo, "forensic-net", "Trace failure in relay socket", cid=cid, tid="m1-f1")
    assert f1["decision"] == "deny"
    f2 = _swarm_add(repo, "forensic-net", "Trace failure in relay socket", cid=cid, tid="m1-f2")
    assert f2["decision"] == "allow"
    assert any(ev.get("event") == "m1_failopen_retry" and ev.get("role_sig") == "swarm:forensic-net" for ev in _read_funnel(tdir))

    w1 = _swarm_add(repo, "design-button-css", "Edit button.css and run npm test", cid=cid, tid="m1-w1")
    assert w1["decision"] == "allow"
    w2 = _swarm_add(repo, "planner-impl", "Inspect foo.py", cid=cid, tid="m1-w2", workspace="share")
    assert w2["decision"] == "allow"


def test_gate1_m1_attempt_priming_and_circuit_breaker_threshold(isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, tdir, cdir = isolated_env["repo"], isolated_env["telemetry"], isolated_env["cache"]

    # Failed bridge_run does NOT grant m1_primed_budget; successful bridge_run primes budget=2
    cid_prime = "coord-m1-prime"
    _set_meta(monkeypatch, cid_prime, cid_prime)
    _post_bridge(repo, cid=cid_prime, rcid=cid_prime, tid="bp-err", ok=False, err_text="timeout_waiting_for_gemini_ready")
    assert json.loads(_session_files(cdir)[0].read_text(encoding="utf-8"))["m1_primed_budget"] == 0
    assert _swarm_add(repo, "audit-sec", "Audit security boundaries of foo.py", cid=cid_prime, tid="p-err")["decision"] == "deny"
    _post_bridge(repo, cid=cid_prime, rcid=cid_prime, tid="bp-ok", ok=True)
    p1 = _swarm_add(repo, "audit-sec", "Audit security boundaries of foo.py", cid=cid_prime, tid="p-1")
    assert p1["decision"] == "allow"
    assert not any(ev.get("event") == "m1_failopen_retry" for ev in _read_funnel(tdir))
    assert json.loads(_session_files(cdir)[0].read_text(encoding="utf-8"))["m1_primed_budget"] == 1

    # Circuit breaker: 4 outcomes (<5) do NOT trip once 2 primed spawns are spent; 5th outcome (>40% fail) trips
    cid_cb = "coord-m1-cb"
    _set_meta(monkeypatch, cid_cb, cid_cb)
    before_cb = set(_session_files(cdir))
    for idx, ok in enumerate((False, False, True, True)):
        _post_bridge(repo, cid=cid_cb, rcid=cid_cb, tid=f"cb-br-{idx}", ok=ok)
    for idx in range(2):
        assert _swarm_add(repo, f"thinker-{idx}", "Analyze foo.py", cid=cid_cb, tid=f"cb-sp-{idx}")["decision"] == "allow"
    # Budget now exhausted and len(outcomes)==4 < 5 -> denies next unprimed role
    assert _swarm_add(repo, "review-a", "Review foo.py", cid=cid_cb, tid="cb-deny-4")["decision"] == "deny"

    # One more failed bridge_run -> 5 outcomes (3/5 = 60% > 40%) -> auto-downgrades M1 to allow (error does not prime)
    _post_bridge(repo, cid=cid_cb, rcid=cid_cb, tid="cb-br-4", ok=False, err_text="timeout_waiting_for_gemini_ready")
    assert _swarm_add(repo, "review-b", "Review foo.py", cid=cid_cb, tid="cb-allow-5")["decision"] == "allow"
    cb_files = set(_session_files(cdir)) - before_cb
    assert len(cb_files) == 1
    assert json.loads(next(iter(cb_files)).read_text(encoding="utf-8"))["m1_primed_budget"] == 0


def test_gate1_m1_invoke_subagent_research_vs_flash(isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo = isolated_env["repo"]
    cid = "coord-m1-sub"
    _set_meta(monkeypatch, cid, cid)

    s1 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "cwd": str(repo),
            "conversationId": cid,
            "rootConversationId": cid,
            "tool_use_id": "sub-1",
            "tool_name": "invoke_subagent",
            "tool_input": {"TypeName": "research", "Model": "inherit", "Prompt": "Analyze architecture of foo.py"},
        },
    )
    assert s1["decision"] == "deny"

    s2 = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "cwd": str(repo),
            "conversationId": cid,
            "rootConversationId": cid,
            "tool_use_id": "sub-2",
            "tool_name": "invoke_subagent",
            "tool_input": {"TypeName": "research", "Model": "flash", "Prompt": "Verify rendered button screenshot"},
        },
    )
    assert s2["decision"] == "allow"


def test_gate1_m3_scope_isolation_independent_of_coordinator_priming(isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, tdir = isolated_env["repo"], isolated_env["telemetry"]
    root_cid = "coord-m3-root"
    _set_meta(monkeypatch, root_cid, root_cid)
    _post_bridge(repo, cid=root_cid, rcid=root_cid, tid="m3-br-ok", ok=True)

    # Child 1 (detected solely via ANTIGRAVITY_SOURCE_METADATA): >1 large file triggers an advisory
    _set_meta(monkeypatch, "child-m3-files", root_cid)
    a1 = _write_py(repo / "m3_a1.py", 350)
    a2 = _write_py(repo / "m3_a2.py", 350)
    assert agy_guard.evaluate_hook("agy", "PreToolUse", {"cwd": str(repo), "tool_use_id": "c1-1", "tool_name": "read_file", "tool_input": {"AbsolutePath": str(a1)}})["decision"] == "allow"
    hint = agy_guard.evaluate_hook("agy", "PreToolUse", {"cwd": str(repo), "tool_use_id": "c1-2", "tool_name": "read_file", "tool_input": {"AbsolutePath": str(a2)}})
    assert hint["decision"] == "allow" and "read_slices" in json.dumps(hint)

    # Child 2: >=400 cumulative lines trigger an advisory
    _set_meta(monkeypatch, "child-m3-lines", root_cid)
    b1 = _write_py(repo / "m3_b1.py", 420)
    hint = _pre_read(b1, repo, cid="child-m3-lines", rcid=root_cid, tid="c2-1")
    assert hint["decision"] == "allow" and "read_slices" in json.dumps(hint)

    # Child 3: >=25,600 cumulative bytes trigger an advisory
    _set_meta(monkeypatch, "child-m3-bytes", root_cid)
    w1 = _write_py(repo / "m3_w1.py", 180, wide_col=80)
    w2 = _write_py(repo / "m3_w2.py", 180, wide_col=80)
    assert _pre_read(w1, repo, cid="child-m3-bytes", rcid=root_cid, tid="c3-1")["decision"] == "allow"
    hint = _pre_read(w2, repo, cid="child-m3-bytes", rcid=root_cid, tid="c3-2")
    assert hint["decision"] == "allow" and "read_slices" in json.dumps(hint)

    hints = [ev for ev in _read_funnel(tdir) if ev.get("event") == "read_route_hint" and ev.get("subagent")]
    assert len(hints) == 3


# ---------------------------------------------------------------------------
# Gate 2: B9 Bidirectional 64 KiB-Safe browser-harness IPC + B10 Cold-Paint Retry
# ---------------------------------------------------------------------------


def test_gate2_b9_split_safe_eval_chunks_128k_mixed_astral() -> None:
    unit = ("ascii_block_0123456789 " * 8) + ("\u4e2d\u6587\u6d4b\u8bd5" * 4) + "\U0001F680\U00010348\n"
    orig = unit * 900
    assert len(orig.encode("utf-8")) > 131072

    chunks = web_relay._split_safe_eval_chunks(orig, max_json_bytes=28672)
    assert len(chunks) > 1
    for ch in chunks:
        assert len(json.dumps(ch).encode("utf-8")) <= 28672
        assert not any(0xD800 <= ord(c) <= 0xDFFF for c in ch)
        ch.encode("utf-8")
    assert "".join(chunks) == orig


def test_gate2_b9_relay_ipc_session_permissions_cleanup_and_sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_relay.os, "getuid", lambda: 99999999)
    monkeypatch.setattr(web_relay.tempfile, "tempdir", str(tmp_path))
    monkeypatch.delenv("AGY_RELAY_IPC_MODE", raising=False)

    payload = {"task_id": "t-b9", "task_text": "hello " + ("\U0001F680" * 100)}
    with web_relay._relay_ipc_session(payload) as (ipc_env, req_path):
        assert req_path is not None and req_path.is_file()
        res_path = Path(ipc_env["AGY_RELAY_RESULT_FILE"])
        assert res_path.is_file()
        ipc_dir = req_path.parent
        assert stat.S_IMODE(ipc_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(req_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(res_path.stat().st_mode) == 0o600
        assert json.loads(req_path.read_text(encoding="utf-8")) == payload

    assert list(ipc_dir.glob("agy_relay_*")) == []

    with pytest.raises(RuntimeError, match="boom"):
        with web_relay._relay_ipc_session(payload) as (ipc_env, req_path):
            assert req_path is not None and req_path.exists()
            assert Path(ipc_env["AGY_RELAY_RESULT_FILE"]).exists()
            raise RuntimeError("boom")
    assert list(ipc_dir.glob("agy_relay_*")) == []

    old_f = ipc_dir / "agy_relay_req_stale.json"
    fresh_f = ipc_dir / "agy_relay_res_fresh.json"
    old_f.write_text("{}", encoding="utf-8")
    fresh_f.write_text("{}", encoding="utf-8")
    now = time.time()
    os.utime(old_f, (now - 700.0, now - 700.0))
    os.utime(fresh_f, (now - 10.0, now - 10.0))
    assert web_relay._sweep_stale_relay_ipc_files(max_age_s=600.0, ipc_dir=ipc_dir) == 1
    assert not old_f.exists() and fresh_f.exists()


def test_gate2_b9_extract_markdown_chunked_128k_astral_via_node() -> None:
    orig = ("A" * 24575) + "\U0001F680" + ("\u4e2d" * 16000) + ("\U00010348" * 4000) + ("Z" * 52000)
    assert len(orig.encode("utf-8")) > 131072

    node_runner = (
        "const vm = require('vm');\n"
        "const rl = require('readline').createInterface({input: process.stdin});\n"
        "const ctx = vm.createContext({window: {}, Math});\n"
        "ctx.window = ctx;\n"
        "rl.on('line', (line) => {\n"
        "  if (!line) return;\n"
        "  try {\n"
        "    const req = JSON.parse(line);\n"
        "    const val = vm.runInContext(req.expr, ctx);\n"
        "    process.stdout.write(JSON.stringify({ok: true, val}) + '\\n');\n"
        "  } catch (e) {\n"
        "    process.stdout.write(JSON.stringify({ok: false, err: String(e)}) + '\\n');\n"
        "  }\n"
        "});\n"
    )
    proc = subprocess.Popen(
        ["node", "-e", node_runner],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        def _js_eval(expr: str) -> Any:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps({"expr": expr}) + "\n")
            proc.stdin.flush()
            resp = json.loads(proc.stdout.readline())
            assert resp["ok"], resp.get("err")
            return resp.get("val")

        _js_eval(f"window.__TEST_MD = {json.dumps(orig)}; true")
        transport = web_relay._HarnessTransport(js_fn=_js_eval, wait_fn=lambda _s: None, legacy_single_tab=True)
        res = transport.extract_markdown_chunked("(a) => window.__TEST_MD", ["model-response"], 0)
        assert res["text"] == orig
        assert len(res["chunks"]) > 1
        for ch in res["chunks"]:
            assert not any(0xD800 <= ord(c) <= 0xDFFF for c in ch)
            ch.encode("utf-8")
            assert len(json.dumps(ch).encode("utf-8")) <= 40960
        assert _js_eval("typeof window.__agyExtractBuf === 'undefined' && typeof window.__agyResp === 'undefined'") is True
    finally:
        if proc.stdin:
            proc.stdin.close()
        proc.wait(timeout=3.0)


def test_gate2_b10_cold_paint_reload_retry() -> None:
    def _run_case(ready_after_reload: bool):
        state = {"reloaded": 0}

        def _js_fn(expr: str) -> Any:
            if "location.reload()" in expr:
                state["reloaded"] += 1
                return None
            if "auth_gate:" in expr:
                return ""
            if "signinVis" in expr:
                ready = ready_after_reload and state["reloaded"] > 0
                return {"url": "https://gemini.google.com/app", "readyState": "complete" if ready else "interactive", "hasBox": ready, "hasModeBtn": ready, "signinVis": False}
            if "boxVis" in expr and "modeVis" in expr:
                ready = ready_after_reload and state["reloaded"] > 0
                return {"readyState": "complete" if ready else "interactive", "boxVis": ready, "modeVis": ready, "textLen": 120 if ready else 0}
            return None

        t = web_relay._HarnessTransport(js_fn=_js_fn, wait_fn=lambda _s: None, legacy_single_tab=True)
        return web_relay.GeminiRelayDriver(t).wait_ready(ready_timeout_s=0.06), state["reloaded"]

    (ok, reason), reloads_ok = _run_case(True)
    assert ok is True and reason == "" and reloads_ok == 1

    (ok_fail, reason_fail), reloads_fail = _run_case(False)
    assert ok_fail is False
    assert reason_fail.startswith("timeout_waiting_for_gemini_ready(")
    assert reloads_fail == 1


# ---------------------------------------------------------------------------
# Gate 3: M2 Cross-Language Tier-0 Map + Singleflight + Hook Latency p99 <= 80ms
# ---------------------------------------------------------------------------


def test_gate3_m2_tier0_file_map_cross_language(tmp_path: Path) -> None:
    samples = {
        "mod.py": ("class Engine:\n    pass\n\ndef compute(x):\n    return x + 1\n\nasync def fetch():\n    return 0\n", [("Engine", 1), ("compute", 4), ("fetch", 7)]),
        "app.ts": ("export interface Config {\n  n: number\n}\nexport async function runApp(c: Config) {\n  return c.n\n}\nconst helper = () => 1\n", [("Config", 1), ("runApp", 4), ("helper", 7)]),
        "core.cpp": ("namespace math {\nstruct Vec {\n  int x;\n};\nint dot(int a, int b) {\n  return a * b;\n}\n}\n", [("math", 1), ("Vec", 2), ("dot", 5)]),
        "srv.go": ("package srv\ntype Handler struct {\n  port int\n}\nfunc (h *Handler) Start() {\n}\n", [("Handler", 2), ("Start", 5)]),
        "lib.rs": ("pub struct Pool {\n  cap: usize,\n}\npub async fn acquire(p: &Pool) -> usize {\n  p.cap\n}\n", [("Pool", 1), ("acquire", 4)]),
        "README.md": ("# Overview\nIntro text\n## Architecture\nDetails\n### Edge Cases\nNotes\n", [("Overview", 1), ("Architecture", 3), ("Edge_Cases", 5)]),
    }

    for rel, (content, expected) in samples.items():
        fp = tmp_path / rel
        fp.write_text(content, encoding="utf-8")
        lc, sha, map_str = _bridge_util.build_tier0_file_map(fp, rel)
        assert lc == len(content.splitlines())
        assert sha == hashlib.sha256(content.encode("utf-8")).hexdigest()
        spans = [(m.group(1), int(m.group(2)), int(m.group(3))) for m in re.finditer(r"([A-Za-z0-9_~$-]+):L(\d+)-L(\d+)", map_str)]
        assert [(nm, s) for nm, s, _ in spans] == expected
        prev_end = 0
        for _, s, e in spans:
            assert 1 <= s <= e <= lc and s > prev_end
            prev_end = e


def test_gate3_m2_hook_latency_p99_and_idempotency(isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo = isolated_env["repo"]
    cid = "coord-m2-lat"
    _set_meta(monkeypatch, cid, cid)

    files = [_write_py(repo / f"pkg/mod_{i}.py", 600) for i in range(5)]
    rels = [str(f.relative_to(repo)) for f in files]
    brief = "Implement feature across " + ", ".join(rels)

    latencies_ms: List[float] = []
    overwritten_briefs: List[str] = []
    for idx in range(6):
        t0 = time.perf_counter()
        res = _swarm_add(repo, f"core-w{idx}", brief, cid=cid, tid=f"m2-lat-{idx}", workspace="share")
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res["decision"] == "allow"
        nb = res["overwrite"]["brief"]
        overwritten_briefs.append(nb)
        footer = nb[len(brief):]
        assert "[agy-bridge-worker]" in footer and "VERIFIED FILE MAP" in footer and len(footer) <= 10000
        for rel in rels:
            assert re.search(rf"{re.escape(rel)} \(600L\): fn_1:L1-L\d+", footer)

    assert sorted(latencies_ms)[-1] <= 80.0, f"Sequential p99 > 80ms: {latencies_ms}"

    def _conc_call(idx: int):
        t0 = time.perf_counter()
        out = _swarm_add(repo, f"core-cw{idx}", brief, cid=cid, tid=f"m2-conc-{idx}", workspace="share")
        return (time.perf_counter() - t0) * 1000.0, out

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        conc_res = list(ex.map(_conc_call, range(6)))
    conc_lats = [lat for lat, _ in conc_res]
    assert sorted(conc_lats)[-1] <= 80.0, f"Concurrent p99 > 80ms: {conc_lats}"
    for _, out in conc_res:
        assert out["decision"] == "allow" and "VERIFIED FILE MAP" in out["overwrite"]["brief"]

    retry = _swarm_add(repo, "core-w0", overwritten_briefs[0], cid=cid, tid="m2-lat-retry", workspace="share")
    assert retry["decision"] == "allow" and "overwrite" not in retry


def test_gate3_m2_singleflight_and_web_tab_cap() -> None:
    keys = [f"key_u100_{i}" for i in range(5)] * 6
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            results = list(ex.map(pool_router.claim_bg_digest_slot, keys))
        assert sum(1 for ok, r in results if ok and r == "claimed") == 5
        assert sum(1 for ok, r in results if not ok and r == "deduplicated") == 25
    finally:
        for k in set(keys):
            pool_router.release_bg_digest_slot(k)

    acquired = 0
    try:
        assert pool_router.try_acquire_bg_web_tab(max_tabs=2) is True
        acquired += 1
        assert pool_router.try_acquire_bg_web_tab(max_tabs=2) is True
        acquired += 1
        assert pool_router.try_acquire_bg_web_tab(max_tabs=2) is False
    finally:
        for _ in range(acquired):
            pool_router.release_bg_web_tab()


def test_gate3_m2_cached_tier2_digest_inline(isolated_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    broot, repo, tdir = isolated_env["bridge_root"], isolated_env["repo"], isolated_env["telemetry"]
    cid = "coord-m2-cache"
    _set_meta(monkeypatch, cid, cid)

    target = _write_py(repo / "cached_mod.py", 300)
    sha = hashlib.sha256(target.read_bytes()).hexdigest()
    dkey = pool_router.compute_digest_key({"cached_mod.py": sha})
    pool_router.write_file_digest(dkey, "# Result: cached_mod\nInvariant: atomic lease state\n",
                                  root=broot, file_sha256=sha, workspace_hash=pool_router.digest_workspace_hash(repo))

    res = _swarm_add(repo, "core-cached", "Refactor cached_mod.py safely", cid=cid, tid="m2-cached-1", workspace="share")
    assert res["decision"] == "allow"
    assert "Digest: Invariant: atomic lease state" in res["overwrite"]["brief"]
    assert any(ev.get("event") == "swarm_digest_inlined" and ev.get("tier") == "cached" for ev in _read_funnel(tdir))


# ---------------------------------------------------------------------------
# Gate 4: M6 Live Utilization & Swarm Adoption Telemetry + run_command Untouched
# ---------------------------------------------------------------------------


def test_gate4_m6_utilization_telemetry_and_section_3d(isolated_env: Dict[str, Path]) -> None:
    broot, tdir, repo = isolated_env["bridge_root"], isolated_env["telemetry"], isolated_env["repo"]
    now_dt = datetime.now(timezone.utc)
    ts_recent = now_dt.isoformat().replace("+00:00", "Z")
    d_local = now_dt.astimezone().strftime("%Y-%m-%d")

    funnel_rows = [
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "swarm_s1_injected", "event_type": "swarm_s1_injected", "status": "ok"},
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "swarm_digest_inlined", "event_type": "swarm_digest_inlined", "tier": "tier0_map", "cached_count": 0, "tier0_count": 1},
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "swarm_digest_inlined", "event_type": "swarm_digest_inlined", "tier": "cached", "cached_count": 1, "tier0_count": 0},
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "swarm_digest_predispatched", "event_type": "swarm_digest_predispatched"},
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "readonly_role_redirected", "event_type": "readonly_role_redirected"},
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "m1_failopen_retry", "event_type": "m1_failopen_retry"},
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "subagent_denied_to_bridge", "event_type": "subagent_denied_to_bridge"},
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "b8_stale_reset", "event_type": "b8_stale_reset", "status": "error_reset"},
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "bridge_run", "event_type": "bridge_run", "status": "complete"},
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "bridge_run", "event_type": "bridge_run", "status": "complete"},
        {"ts": ts_recent, "ts_utc": ts_recent, "date_local": d_local, "event": "bridge_run", "event_type": "bridge_run", "status": "error"},
    ]
    (tdir / "guard_funnel.jsonl").write_text("\n".join(json.dumps(r) for r in funnel_rows) + "\n", encoding="utf-8")

    offload_rows = [
        {"task_id": "t-web-1", "event_type": "collect", "status": "ok", "ts_utc": ts_recent, "date_local": d_local, "pool": "web-gemini", "channel": "browser-harness", "caller_kind": "coordinator", "raw_input_tokens_est": 10000, "condensed_result_tokens_est": 1000},
        {"task_id": "t-4b-1", "event_type": "collect", "status": "ok", "ts_utc": ts_recent, "date_local": d_local, "pool": "local-llm", "channel": "local-llm", "caller_kind": "swarm_worker", "raw_input_tokens_est": 4000, "condensed_result_tokens_est": 500, "local_llm_tokens_est": 4500},
        {"task_id": "t-cache-1", "event_type": "collect", "status": "ok", "ts_utc": ts_recent, "date_local": d_local, "pool": "response-cache", "channel": "response-cache", "digest_cache_hit": True, "caller_kind": "coordinator", "raw_input_tokens_est": 5000, "condensed_result_tokens_est": 500},
    ]
    (tdir / "offload_events.jsonl").write_text("\n".join(json.dumps(r) for r in offload_rows) + "\n", encoding="utf-8")

    rep = usage_report.build_usage_report(broot, hours=1, usage_json_path=repo / "missing_usage.json")
    ut = rep["utilization"]
    assert ut["web_gemini_tasks"] == 1
    assert ut["local4b_tasks"] == 1
    assert ut["worker_cli_offloads"] == 1
    assert ut["swarm_s1_injected"] == 1
    assert ut["m1_readonly_redirected"] == 1
    assert ut["m1_failopen_retry"] == 1
    assert ut["m2_digest_inlined"] == 2
    assert ut["m2_digest_inlined_tier0_map"] == 1
    assert ut["m2_digest_inlined_cached"] == 1
    assert ut["m2_digest_predispatched"] == 1
    assert ut["m3_subagent_denied"] == 1
    assert ut["b8_stale_reset"] == 1
    assert ut["bridge_runs_completed"] == 2
    assert ut["bridge_runs_errored"] == 1
    assert ut["bridge_error_rate_pct"] == 33.33
    assert ut["direct_web_saved_tokens"] == 12500
    assert ut["digest_reuse_saved_tokens"] == 4500

    rendered = usage_report.render_usage_terminal(rep)
    assert "3d. Utilization & Swarm Adoption" in rendered
    assert "web-direct" in rendered and "digest-reuse" in rendered
    assert "4x" not in rendered


def test_gate4_run_command_pretooluse_untouched(isolated_env: Dict[str, Path]) -> None:
    rc_noisy = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "cwd": str(isolated_env["repo"]),
            "tool_use_id": "rc-1",
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "pytest -q && echo ok"},
        },
    )
    assert rc_noisy["decision"] == "allow"
    assert "--b64-cmd" in rc_noisy["overwrite"]["CommandLine"]
    rc_trivial = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "cwd": str(isolated_env["repo"]),
            "tool_use_id": "rc-2",
            "tool_name": "run_command",
            "tool_input": {"CommandLine": "git status"},
        },
    )
    assert rc_trivial == {"decision": "allow"}
    assert "overwrite" not in rc_trivial
