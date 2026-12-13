#!/usr/bin/env python3
"""Behavior tests for Wave 9.8 Sidecar breaker gate, half-open probe, and blind-audit seals."""
from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

import autopilot
import pool_router
import swarm_sidecar
import web_relay


def _make_git_repo(repo: Path, *, files: Dict[str, str], commit_age_s: float = 3600.0) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    old_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - commit_age_s))
    env = {**os.environ, "GIT_AUTHOR_DATE": old_iso, "GIT_COMMITTER_DATE": old_iso}
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), env=env, check=True, capture_output=True)


def _lines_py(count: int, prefix: str = "x") -> str:
    return "\n".join(f"{prefix}_{i} = {i}" for i in range(count)) + "\n"


def _base_cfg(**overrides: Any) -> Dict[str, Any]:
    cfg: Dict[str, Any] = {
        "mode": "advisory",
        "autopilot": True,
        "sidecar_enabled": True,
        "sidecar_idle_prefetch": True,  # Exercise the opt-in P1.5/P2 scheduler.
        "local_llm_auto": True,
        "local_llm_url": "http://127.0.0.1:11435/v1/chat/completions",
        "local_llm_model": "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M",
        "local_llm_health_ttl_s": 180,
        "max_parallel_tabs": 10,
        "max_heavy_tabs": 2,
        "launch_pace_seconds": 3.0,
    }
    cfg.update(overrides)
    return cfg


def _healthy_pool(n: int = 2) -> Dict[str, Any]:
    return {
        "total_accounts": n,
        "healthy_accounts": n,
        "active_leases": 0,
        "active_heavy_leases": 0,
        "accounts": [
            {
                "account_index": i,
                "status": "healthy",
                "consecutive_errors": 0,
                "cooldown_remaining_s": 0.0,
                "auth_quarantine_remaining_s": 0.0,
            }
            for i in range(n)
        ],
    }


def _patch_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    spawn_log: Optional[List[Dict[str, Any]]] = None,
    spawn_result_fn: Optional[Any] = None,
    chrome_ok: bool = True,
    local_ok: bool = True,
    max_slots: int = 10,
    free_slots: int = 10,
) -> Dict[str, Dict[str, Any]]:
    store: Dict[str, Dict[str, Any]] = {}
    calls = spawn_log if spawn_log is not None else []
    counter = {"n": 0}

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.setattr(
        swarm_sidecar,
        "probe_chrome_devtools_fast",
        lambda timeout=0.10, check_cdp_port=True: {
            "reachable": chrome_ok,
            "state": "tcp_ok" if chrome_ok else "unreachable",
        },
    )
    monkeypatch.setattr(
        swarm_sidecar,
        "audit_chrome_proxy_split_brain",
        lambda *a, **kw: {"split_brain": False, "reason": "ok"},
    )
    monkeypatch.setattr(
        autopilot,
        "get_browser_slot_summary",
        lambda bridge_root=None, max_slots=max_slots, max_heavy_slots=2: {
            "max_slots": max_slots,
            "busy_slots": max(0, max_slots - free_slots),
            "free_slots": free_slots,
            "legacy_lock_held": False,
            "all_busy": free_slots == 0,
            "heavy_busy_slots": 0,
        },
    )
    monkeypatch.setattr(pool_router, "get_account_pool_status", lambda bridge_root, cfg=None: _healthy_pool(2))
    monkeypatch.setattr(
        pool_router,
        "probe_local_llm_cached",
        lambda **kw: (local_ok, {"healthy": local_ok, "reason": "ok" if local_ok else "down"}),
    )
    monkeypatch.setattr(autopilot, "list_jobs", lambda **kw: [dict(v) for v in store.values()])
    monkeypatch.setattr(autopilot, "get_job", lambda jid, include_result=True: dict(store[jid]) if jid in store else None)

    def _fake_spawn(**kwargs: Any) -> Dict[str, Any]:
        calls.append(dict(kwargs))
        if spawn_result_fn is not None:
            return spawn_result_fn(kwargs)
        counter["n"] += 1
        jid = f"bg-w98-{counter['n']}"
        store[jid] = {
            "job_id": jid,
            "status": "running",
            "source": kwargs.get("source"),
            "caller_kind": kwargs.get("caller_kind"),
            "mode": kwargs.get("mode"),
            "files": list(kwargs.get("files") or ()),
        }
        return {
            "dispatched": True,
            "deduplicated": False,
            "job_id": jid,
            "status": "running",
            "mode": kwargs.get("mode"),
            "model": kwargs.get("model"),
            "thinking": kwargs.get("thinking"),
            "source": kwargs.get("source"),
        }

    monkeypatch.setattr(autopilot, "spawn_background_job", _fake_spawn)
    return store


def test_governor_breaker_blocks_web_exposes_reason_and_keeps_local_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    t0 = 1700000100.0
    web_relay.trip_web_circuit_breaker(
        b_root,
        reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED",
        ttl_s=150.0,
        detail="tunnel failed",
        now=t0,
    )

    gov = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(),
        now=t0 + 10.0,
        state={},
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 0, "free_slots": 10, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=[],
        proxy_audit={"split_brain": False},
    )
    assert gov["web_allowed"] is False
    assert gov["web_reason"] == "web_circuit_breaker"
    assert gov["web_circuit_reason"] == "chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED"
    assert gov["local_allowed"] is True
    assert gov["local_reason"] == "ok"

    # Expired breaker must NOT keep web_allowed=False.
    gov_exp = swarm_sidecar.evaluate_governor(
        b_root,
        _base_cfg(),
        now=t0 + 160.0,
        state={},
        chrome_probe={"reachable": True, "state": "tcp_ok"},
        slot_summary={"max_slots": 10, "busy_slots": 0, "free_slots": 10, "legacy_lock_held": False},
        account_pool=_healthy_pool(2),
        local_health=(True, {"healthy": True, "reason": "ok"}),
        active_jobs_list=[],
        proxy_audit={"split_brain": False},
    )
    assert gov_exp["web_allowed"] is True
    assert gov_exp["web_reason"] == "ok"
    assert gov_exp["web_circuit_reason"] == ""


def test_half_open_expired_chrome_network_breaker_probe_fail_and_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    repo = tmp_path / "probe_repo"
    _make_git_repo(repo, files={"src/mod.py": "x = 1\n"})
    (repo / "src" / "mod.py").write_text(_lines_py(70, "chg"), encoding="utf-8")
    (sess_dir / "s1.json").write_text(json.dumps({"last_git_cwd": str(repo)}), encoding="utf-8")

    t0 = 1700001000.0
    web_relay.trip_web_circuit_breaker(
        b_root,
        reason="chrome_network_error:ERR_TUNNEL_CONNECTION_FAILED",
        ttl_s=150.0,
        detail="outage",
        now=t0 - 200.0,
    )

    spawn_log: List[Dict[str, Any]] = []
    _patch_env(monkeypatch, tmp_path, spawn_log=spawn_log)

    probe_calls: List[float] = []
    reset_calls: List[Path] = []
    monkeypatch.setattr(
        web_relay,
        "probe_gemini_proxy_reachability",
        lambda timeout_s=2.5, proxy_url=None: probe_calls.append(timeout_s)
        or {"ok": False, "reason": "tunnel_connect_failed:502", "elapsed_ms": 8.0, "proxy": "http://127.0.0.1:7897"},
        raising=False,
    )
    monkeypatch.setattr(
        web_relay,
        "reset_web_circuit_breaker",
        lambda root=None: reset_calls.append(Path(root or b_root)),
        raising=False,
    )

    # Failed tunnel pre-probe re-trips breaker and dispatches ZERO Web jobs.
    r_fail = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert len(probe_calls) == 1
    assert probe_calls[0] == 2.5
    assert len(reset_calls) == 0
    assert len(spawn_log) == 0
    assert r_fail["dispatched"] is None
    assert r_fail["skipped_reason"] == "web_tunnel_probe_failed"
    assert r_fail["queue_len"] == 1
    brk_after_fail = web_relay.read_web_circuit_breaker(b_root, now=t0 + 1.0)
    assert brk_after_fail["open"] is True
    assert brk_after_fail["reason"] == "chrome_network_error:tunnel_connect_failed:502"

    # Once re-tripped breaker expires and probe succeeds, reset_web_circuit_breaker runs and Web dispatches.
    monkeypatch.setattr(
        web_relay,
        "probe_gemini_proxy_reachability",
        lambda timeout_s=2.5, proxy_url=None: probe_calls.append(timeout_s)
        or {"ok": True, "reason": "ok", "elapsed_ms": 2.0, "proxy": "http://127.0.0.1:7897"},
        raising=False,
    )
    r_ok = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 350.0)
    assert len(probe_calls) == 2
    assert len(reset_calls) == 1
    assert len(spawn_log) == 1
    assert r_ok["dispatched"] is not None
    assert r_ok["dispatched"]["kind"] == "audit"


def test_dispatch_sidecar_job_handles_skipped_and_missing_job_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    repo = tmp_path / "skip_repo"
    _make_git_repo(repo, files={"src/a.py": _lines_py(10, "a")})
    t0 = time.time()

    _patch_env(
        monkeypatch,
        tmp_path,
        spawn_result_fn=lambda _kw: {
            "dispatched": False,
            "skipped": True,
            "skip_reason": "web_circuit_open",
            "reason": "chrome_network_error",
        },
    )
    item = {
        "priority": 1,
        "kind": "audit",
        "dedupe_key": f"audit:{repo}:sha1",
        "worktree": str(repo),
        "diff_sha": "sha1",
        "files": ["src/a.py"],
        "prompt": "audit",
        "title": "Sidecar Blind-Audit: skip_repo",
        "created_at_ts": t0 - 5.0,
    }
    assert swarm_sidecar._dispatch_sidecar_job(b_root, item, _base_cfg(), use_local=False) is None

    # Dispatched=True without job_id also returns None safely.
    _patch_env(monkeypatch, tmp_path, spawn_result_fn=lambda _kw: {"dispatched": True, "job_id": ""})
    assert swarm_sidecar._dispatch_sidecar_job(b_root, item, _base_cfg(), use_local=False) is None

    # Full run_once tick leaves item queued, active_jobs empty, and increments skipped once.
    _patch_env(
        monkeypatch,
        tmp_path,
        spawn_result_fn=lambda _kw: {"dispatched": False, "skipped": True, "skip_reason": "web_circuit_open"},
    )
    (sdir / "state.json").write_text(
        json.dumps({"version": 1, "queue": [item]}),
        encoding="utf-8",
    )
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r1["dispatched"] is None
    assert r1["queue_len"] == 1
    assert r1["counts"]["skipped"] == 1
    saved = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    assert saved["active_jobs"] == {}
    assert len(saved["queue"]) == 1


def test_harvest_active_jobs_evicts_busy_deferred_and_unblocks_dedupe_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    b_root.mkdir(parents=True)
    t0 = 1700002000.0
    dedupe_key = "audit:/repo:deadbeef"

    monkeypatch.setattr(
        autopilot,
        "get_job",
        lambda jid, include_result=True: {"job_id": jid, "status": "busy_deferred"},
    )
    state: Dict[str, Any] = {
        "active_jobs": {
            "bg-busy-1": {
                "job_id": "bg-busy-1",
                "kind": "audit",
                "dedupe_key": dedupe_key,
                "dispatched_at": t0 - 10.0,
            }
        }
    }

    dry_res = swarm_sidecar._harvest_active_jobs(b_root, state, t0, dry_run=True)
    assert dry_res["errors"] == ["bg-busy-1"]
    assert "bg-busy-1" in state["active_jobs"]

    real_res = swarm_sidecar._harvest_active_jobs(b_root, state, t0, dry_run=False)
    assert real_res["errors"] == ["bg-busy-1"]
    assert state["active_jobs"] == {}

    new_item = {"priority": 1, "kind": "audit", "dedupe_key": dedupe_key, "created_at_ts": t0}
    merged = swarm_sidecar._merge_queue([], [new_item], state["active_jobs"], t0)
    assert len(merged) == 1
    assert merged[0]["dedupe_key"] == dedupe_key


def test_p15_local_predigest_does_not_throttle_p1_local_log_compression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True)
    sess_dir = tmp_path / "sessions"
    brain_dir = tmp_path / "brain"
    sess_dir.mkdir(parents=True)
    brain_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    repo = tmp_path / "p15_pace_repo"
    _make_git_repo(repo, files={"src/big_dirty.py": _lines_py(260, "bd")})
    with (repo / "src" / "big_dirty.py").open("a", encoding="utf-8") as fh:
        fh.write("dirty_mark = 1\n")
    t0 = time.time()
    os.utime(repo / "src" / "big_dirty.py", (t0 - 30.0, t0 - 30.0))
    (sess_dir / "s1.json").write_text(json.dumps({"last_git_cwd": str(repo)}), encoding="utf-8")

    spawn_log: List[Dict[str, Any]] = []
    store = _patch_env(monkeypatch, tmp_path, spawn_log=spawn_log, chrome_ok=False, local_ok=True)

    # Tick 1: P1.5 local pre-digest dispatches, and MUST NOT write last_p1_local_at.
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r1["dispatched"] is not None
    assert r1["dispatched"]["priority"] == "P1.5"
    assert r1["dispatched"]["kind"] == "digest"
    assert r1["dispatched"]["mode"] == "local-llm"
    st1 = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    assert st1["last_p1_local_at"] is None

    # Complete the P1.5 job and immediately trigger a P1 local log at t0 + 1.0 (< 5.0s P1_LOCAL_MIN_PACE_S).
    store[r1["dispatched"]["job_id"]]["status"] = "done"
    unique_errs = "".join(f"FAILED test_{i} - AssertionError: detail_{i}_{'x' * 25}\n" for i in range(70))
    tx = brain_dir / "worker-log-01" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({
            "type": "TOOL_RESPONSE",
            "content": f"Command exited with code 1\n{unique_errs}",
        })
        + "\n",
        encoding="utf-8",
    )

    r2 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 1.0)
    assert r2["dispatched"] is not None
    assert r2["dispatched"]["priority"] == "P1"
    assert r2["dispatched"]["kind"] == "log"
    assert r2["dispatched"]["mode"] == "local-llm"
    st2 = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    assert st2["last_p1_local_at"] == pytest.approx(t0 + 1.0, abs=0.01)


def test_dirty_file_digests_uses_utf8_char_count_for_local_routing(tmp_path: Path) -> None:
    b_root = tmp_path / "bridge_work"
    repo = tmp_path / "utf8_repo"
    # 300 lines * 10 CJK chars = 3000 CJK chars (~9600+ UTF-8 bytes > 7200 bytes, <= 7200 chars -> local-llm).
    cjk_chunk = "\u4e2d" * 10
    cjk_src = "\n".join(f"# {cjk_chunk}_{i}" for i in range(280)) + "\n"
    # 280 lines * 30 ASCII chars > 7200 chars -> Web routing.
    ascii_chunk = "a" * 30
    ascii_src = "\n".join(f"var_{i} = '{ascii_chunk}'" for i in range(280)) + "\n"

    _make_git_repo(repo, files={"src/cjk_local.py": cjk_src, "src/ascii_web.py": ascii_src})
    with (repo / "src" / "cjk_local.py").open("a", encoding="utf-8") as fh:
        fh.write("x_dirty = 1\n")
    with (repo / "src" / "ascii_web.py").open("a", encoding="utf-8") as fh:
        fh.write("x_dirty = 1\n")

    assert (repo / "src" / "cjk_local.py").stat().st_size > swarm_sidecar.LOCAL_DIGEST_MAX_CHARS
    assert len((repo / "src" / "cjk_local.py").read_text(encoding="utf-8")) <= swarm_sidecar.LOCAL_DIGEST_MAX_CHARS
    assert len((repo / "src" / "ascii_web.py").read_text(encoding="utf-8")) > swarm_sidecar.LOCAL_DIGEST_MAX_CHARS

    # Invalid UTF-8 byte sequence within <= 4 * LOCAL_DIGEST_MAX_CHARS must also decode safely with errors="replace".
    bad_utf8 = repo / "src" / "bad_utf8.py"
    bad_utf8.write_bytes((b"# \xff\xfe\n" * 260))

    t0 = time.time()
    for rel in ("src/cjk_local.py", "src/ascii_web.py", "src/bad_utf8.py"):
        os.utime(repo / rel, (t0 - 30.0, t0 - 30.0))

    items = swarm_sidecar._produce_dirty_file_digests(
        b_root,
        t0,
        digest_history={},
        worktrees=[os.path.realpath(str(repo))],
    )
    by_rel = {it["rel_path"]: it for it in items}
    assert by_rel["src/cjk_local.py"]["prefer_local"] is True
    assert by_rel["src/bad_utf8.py"]["prefer_local"] is True
    assert by_rel["src/ascii_web.py"]["prefer_local"] is False
