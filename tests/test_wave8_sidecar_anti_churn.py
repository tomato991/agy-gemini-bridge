#!/usr/bin/env python3
"""Behavior tests for Wave 8 Swarm Sidecar Anti-Churn & Consumption Metadata."""
from __future__ import annotations

import hashlib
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
        "max_parallel_tabs": 4,
        "max_heavy_tabs": 2,
        "launch_pace_seconds": 3.0,
    }
    cfg.update(overrides)
    return cfg


def _healthy_pool(n: int = 1) -> Dict[str, Any]:
    return {
        "total_accounts": n,
        "healthy_accounts": n,
        "active_leases": 0,
        "active_heavy_leases": 0,
        "accounts": [
            {
                "account_index": i,
                "account_url": f"https://gemini.google.com/u/{i}/app",
                "status": "healthy",
                "consecutive_errors": 0,
                "cooldown_remaining_s": 0.0,
                "auth_quarantine_remaining_s": 0.0,
            }
            for i in range(n)
        ],
    }


def _make_git_repo(repo: Path, *, files: Dict[str, str], commit: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(repo), check=True, capture_output=True)
    for rel, content in files.items():
        fp = repo / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    if commit:
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)


def _big_py(prefix: str = "fn", count: int = 140) -> str:
    return "\n".join(f"def {prefix}_{i}(x):\n    return x + {i}" for i in range(count)) + "\n"


def _patch_clean_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    jobs_store: Optional[Dict[str, Dict[str, Any]]] = None,
    spawn_log: Optional[List[Dict[str, Any]]] = None,
    accept_artifact_sha: bool = True,
) -> Dict[str, Dict[str, Any]]:
    store = jobs_store if jobs_store is not None else {}
    calls = spawn_log if spawn_log is not None else []
    counter = {"n": 0}

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.setattr(
        swarm_sidecar,
        "probe_chrome_devtools_fast",
        lambda timeout=0.10, check_cdp_port=True: {"reachable": True, "state": "tcp_ok"},
    )
    monkeypatch.setattr(
        autopilot,
        "get_browser_slot_summary",
        lambda bridge_root=None, max_slots=4, max_heavy_slots=2: {
            "max_slots": max_slots,
            "busy_slots": 0,
            "free_slots": max_slots,
            "legacy_lock_held": False,
            "all_busy": False,
            "heavy_busy_slots": 0,
        },
    )
    monkeypatch.setattr(
        pool_router,
        "get_account_pool_status",
        lambda bridge_root, cfg=None: _healthy_pool(1),
    )
    monkeypatch.setattr(
        pool_router,
        "probe_local_llm_cached",
        lambda **kw: (True, {"healthy": True, "reason": "ok"}),
    )

    def _fake_list_jobs(*, limit: int = 20, status_filter=None, prefix=None):
        out = [dict(v) for v in store.values()]
        if status_filter:
            out = [j for j in out if j.get("status") == status_filter]
        return out[:limit]

    def _fake_get_job(job_id: str, *, include_result: bool = True):
        rec = store.get(job_id)
        return dict(rec) if rec else None

    def _record_spawn(kwargs: Dict[str, Any]) -> Dict[str, Any]:
        counter["n"] += 1
        jid = f"bg-w8-{counter['n']}"
        calls.append(dict(kwargs))
        store[jid] = {
            "job_id": jid,
            "task_id": f"task-{counter['n']}",
            "status": "running",
            "source": kwargs.get("source"),
            "caller_kind": kwargs.get("caller_kind"),
            "mode": kwargs.get("mode"),
            "model": kwargs.get("model"),
            "thinking": kwargs.get("thinking"),
            "project": kwargs.get("project"),
        }
        return {
            "dispatched": True,
            "deduplicated": False,
            "job_id": jid,
            "status": "running",
            "model": kwargs.get("model"),
            "thinking": kwargs.get("thinking"),
            "mode": kwargs.get("mode"),
            "source": kwargs.get("source"),
        }

    def _fake_spawn_with_sha(**kwargs: Any) -> Dict[str, Any]:
        return _record_spawn(kwargs)

    def _fake_spawn_strict_legacy(
        *,
        prompt: str,
        title: str = "Background Bridge Task",
        task_type: str = "research",
        model: Optional[str] = None,
        thinking: Optional[str] = None,
        mode: str = "auto",
        transport: str = "auto",
        project: Optional[str] = None,
        files: Optional[List[str]] = None,
        diff: bool = False,
        from_brain: Optional[str] = None,
        source: str = "mcp_background",
        bridge_root: Optional[str] = None,
        reuse_existing: Optional[bool] = None,
        no_launch: Optional[bool] = None,
        compact: Optional[bool] = None,
        caller_kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        return _record_spawn(
            {
                "prompt": prompt,
                "title": title,
                "task_type": task_type,
                "model": model,
                "thinking": thinking,
                "mode": mode,
                "transport": transport,
                "project": project,
                "files": files,
                "diff": diff,
                "from_brain": from_brain,
                "source": source,
                "bridge_root": bridge_root,
                "reuse_existing": reuse_existing,
                "no_launch": no_launch,
                "compact": compact,
                "caller_kind": caller_kind,
            }
        )

    monkeypatch.setattr(autopilot, "list_jobs", _fake_list_jobs)
    monkeypatch.setattr(autopilot, "get_job", _fake_get_job)
    monkeypatch.setattr(
        autopilot,
        "spawn_background_job",
        _fake_spawn_with_sha if accept_artifact_sha else _fake_spawn_strict_legacy,
    )
    return store


def test_dynamic_state_blacklist_rejects_and_prunes_hot_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    # Create large (>250L) runtime/dynamic state files that previously caused churn.
    dyn_root = tmp_path / "ext"
    dyn_files = [
        dyn_root / ".gemini" / "antigravity-cli" / "active_sessions.json",
        dyn_root / "00_STATE" / "swarm_sidecar" / "state.json",
        dyn_root / "00_STATE" / "custom_cache.json",
        dyn_root / "02_OUTBOX" / "res.json",
        dyn_root / "03_ARCHIVE" / "old.json",
        dyn_root / "04_SNAPSHOTS" / "snap.json",
        dyn_root / ".cache" / "sess.json",
        dyn_root / ".gemini" / "antigravity-cli" / "brain" / "conv1" / "meta.json",
        dyn_root / "bridge_work" / "telemetry" / "metrics_cache.json",
        dyn_root / "telemetry" / "guard_funnel.jsonl",
        dyn_root / ".local" / "state" / "health.json",
        dyn_root / "logs" / "worker.log",
        dyn_root / "locks" / "run.lock",
        dyn_root / "repo" / "official_transcript_cache.v1.json",
        dyn_root / "repo" / "circuit_breaker.json",
        dyn_root / "repo" / "browser_slots.json",
    ]
    big_json = json.dumps({"rows": [f"entry_{i}" for i in range(300)]}, indent=1)
    t0 = time.time()
    for fp in dyn_files:
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(big_json, encoding="utf-8")
        os.utime(fp, (t0 - 120.0, t0 - 120.0))

    # Create legitimate >250L code files (including src/telemetry/metrics.py and brain/planner.py) and one stale code file.
    repo = tmp_path / "real_repo"
    _make_git_repo(
        repo,
        files={
            "pkg/real_mod.py": _big_py("real"),
            "src/telemetry/metrics.py": _big_py("metrics"),
            "brain/planner.py": _big_py("planner"),
            "pkg/ancient_mod.py": _big_py("ancient"),
        },
    )
    real_mod = repo / "pkg" / "real_mod.py"
    telem_mod = repo / "src" / "telemetry" / "metrics.py"
    brain_mod = repo / "brain" / "planner.py"
    ancient_mod = repo / "pkg" / "ancient_mod.py"
    os.utime(real_mod, (t0 - 120.0, t0 - 120.0))
    os.utime(telem_mod, (t0 - 120.0, t0 - 120.0))
    os.utime(brain_mod, (t0 - 120.0, t0 - 120.0))
    os.utime(ancient_mod, (t0 - 120.0, t0 - 120.0))

    # Pre-pollute state.json with dynamic state entries and an ancient hot_read.
    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True, exist_ok=True)
    stale_ts = t0 - (swarm_sidecar.RECENT_SESSION_MAX_AGE_S * 4.0 + 30.0)
    pre_state = {
        "version": 1,
        "hot_reads": {
            str(dyn_files[0]): {"count": 99, "last_seen_at": t0 - 5.0, "conv_id": "old"},
            str(dyn_files[2]): {"count": 50, "last_seen_at": t0 - 5.0, "conv_id": "old"},
            str(dyn_files[8]): {"count": 20, "last_seen_at": t0 - 5.0, "conv_id": "old"},
            str(ancient_mod): {"count": 10, "last_seen_at": stale_ts, "conv_id": "old"},
        },
    }
    (sdir / "state.json").write_text(json.dumps(pre_state), encoding="utf-8")

    # Transcript reads all dynamic files twice and legitimate source files twice.
    tx = brain_dir / "worker-dyn" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tool_calls: List[Dict[str, Any]] = []
    for fp in dyn_files + [real_mod, telem_mod, brain_mod]:
        tool_calls.append({"name": "read_file", "args": {"Path": str(fp)}})
        tool_calls.append({"name": "read_file", "args": {"Path": str(fp)}})
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "tool_calls": tool_calls})
        + "\n",
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    _patch_clean_env(monkeypatch, tmp_path, spawn_log=spawn_log)

    res = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert res["dispatched"] is not None
    assert res["dispatched"]["kind"] == "digest"
    assert len(spawn_log) == 1
    assert res["produced"]["p2_digest"] == 3

    persisted = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    hot = persisted["hot_reads"]
    assert set(hot.keys()) == {str(real_mod), str(telem_mod), str(brain_mod)}
    queued_files = {it["rel_path"] for it in persisted["queue"]} | set(spawn_log[0]["files"])
    assert queued_files == {"pkg/real_mod.py", "src/telemetry/metrics.py", "brain/planner.py"}

    # Defense-in-depth: dry_run with polluted pre-existing hot_reads and missing brain_dir still produces 0 digests.
    polluted_state = {
        "version": 1,
        "hot_reads": {
            str(dyn_files[0]): {"count": 99, "last_seen_at": t0, "conv_id": "x"},
            str(dyn_files[1]): {"count": 99, "last_seen_at": t0, "conv_id": "x"},
            str(dyn_files[10]): {"count": 99, "last_seen_at": t0, "conv_id": "x"},
        },
    }
    (sdir / "state.json").write_text(json.dumps(polluted_state), encoding="utf-8")
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "missing_brain"))
    dry_res = swarm_sidecar.run_once(b_root, _base_cfg(), dry_run=True, now=t0 + 1.0)
    assert dry_res["produced"]["p2_digest"] == 0
    assert dry_res["dispatched"] is None


def test_digest_per_file_cooldown_blocks_within_1800s_and_permits_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    repo = tmp_path / "cool_repo"
    _make_git_repo(repo, files={"src/hot_mod.py": _big_py("v1")})
    hot_mod = repo / "src" / "hot_mod.py"
    t0 = time.time()
    os.utime(hot_mod, (t0 - 120.0, t0 - 120.0))
    sha1 = hashlib.sha256(hot_mod.read_bytes()).hexdigest()

    tx = brain_dir / "worker-cool" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": str(hot_mod)}},
                {"name": "read_file", "args": {"Path": str(hot_mod)}},
            ],
        })
        + "\n",
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    store = _patch_clean_env(monkeypatch, tmp_path, spawn_log=spawn_log)

    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r1["dispatched"] is not None
    assert r1["dispatched"]["kind"] == "digest"
    jid1 = r1["dispatched"]["job_id"]
    store[jid1]["status"] = "done"
    store[jid1]["result_text"] = "# Digest v1\nSymbols: v1_0..v1_139"

    sdir = b_root / "00_STATE" / "swarm_sidecar"
    st1 = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    norm_key = Path(os.path.realpath(str(hot_mod))).as_posix()
    assert norm_key in st1["digest_history"]
    dh1 = st1["digest_history"][norm_key]
    assert dh1["last_dispatched_at"] == pytest.approx(t0)
    assert dh1["last_sha"] == sha1
    assert "first_seen_sha" in dh1 and "first_seen_at" in dh1

    # Modify file content (new sha2) and age its mtime well past 60s, but stay inside 1800s cooldown.
    hot_mod.write_text(_big_py("v2"), encoding="utf-8")
    os.utime(hot_mod, (t0 + 100.0, t0 + 100.0))
    sha2 = hashlib.sha256(hot_mod.read_bytes()).hexdigest()
    assert sha2 != sha1

    r_blocked_early = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 600.0)
    assert r_blocked_early["dispatched"] is None
    assert r_blocked_early["produced"]["p2_digest"] == 0

    r_blocked_edge = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 1799.0)
    assert r_blocked_edge["dispatched"] is None
    assert r_blocked_edge["produced"]["p2_digest"] == 0

    # Once cooldown (>= 1800s) expires, the updated sha2 is dispatched.
    r_after = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 1801.0)
    assert r_after["dispatched"] is not None
    assert r_after["dispatched"]["kind"] == "digest"
    assert len(spawn_log) == 2

    st2 = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    assert st2["digest_history"][norm_key]["last_sha"] == sha2
    assert st2["digest_history"][norm_key]["last_dispatched_at"] == pytest.approx(t0 + 1801.0)


def test_digest_hash_stability_debounce_defers_recent_edits_until_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    repo = tmp_path / "debounce_repo"
    _make_git_repo(repo, files={"src/churn.py": _big_py("c1")})
    churn_p = repo / "src" / "churn.py"
    t0 = time.time()
    os.utime(churn_p, (t0, t0))

    tx = brain_dir / "worker-deb" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": str(churn_p)}},
                {"name": "read_file", "args": {"Path": str(churn_p)}},
            ],
        })
        + "\n",
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    _patch_clean_env(monkeypatch, tmp_path, spawn_log=spawn_log)

    # First observation with mtime < 60s old -> deferred.
    r0 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r0["dispatched"] is None
    assert r0["produced"]["p2_digest"] == 0

    # At t0 + 30s, unchanged hash but < 60s -> still deferred.
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 30.0)
    assert r1["dispatched"] is None
    assert r1["produced"]["p2_digest"] == 0

    # Content changes at t0 + 40s -> resets first_seen_sha / first_seen_at; still deferred at t0 + 70s.
    churn_p.write_text(_big_py("c2"), encoding="utf-8")
    os.utime(churn_p, (t0 + 40.0, t0 + 40.0))
    sha_c2 = hashlib.sha256(churn_p.read_bytes()).hexdigest()

    r2 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 70.0)
    assert r2["dispatched"] is None
    assert r2["produced"]["p2_digest"] == 0

    # Touch mtime without changing content to test obs_age >= 60s independent of mtime_age.
    os.utime(churn_p, (t0 + 125.0, t0 + 125.0))
    r3 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 131.0)
    assert r3["dispatched"] is not None
    assert r3["dispatched"]["kind"] == "digest"
    assert len(spawn_log) == 1

    sdir = b_root / "00_STATE" / "swarm_sidecar"
    st = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    norm_key = Path(os.path.realpath(str(churn_p))).as_posix()
    assert st["digest_history"][norm_key]["last_sha"] == sha_c2
    assert st["digest_history"][norm_key]["first_seen_sha"] == sha_c2


def test_digest_history_bounded_at_256_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    repo = tmp_path / "many_repo"
    _make_git_repo(repo, files={"src/new_hot.py": _big_py("nh")})
    new_hot = repo / "src" / "new_hot.py"
    t0 = time.time()
    os.utime(new_hot, (t0, t0))

    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True, exist_ok=True)
    seed_hist = {
        f"/repo/file_{i:03d}.py": {
            "last_dispatched_at": t0 - 5000.0 + i,
            "last_sha": f"sha_{i:03d}",
            "first_seen_sha": f"sha_{i:03d}",
            "first_seen_at": t0 - 5100.0 + i,
        }
        for i in range(260)
    }
    (sdir / "state.json").write_text(
        json.dumps({"version": 1, "digest_history": seed_hist}),
        encoding="utf-8",
    )

    tx = brain_dir / "worker-cap" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": str(new_hot)}},
                {"name": "read_file", "args": {"Path": str(new_hot)}},
            ],
        })
        + "\n",
        encoding="utf-8",
    )

    _patch_clean_env(monkeypatch, tmp_path)
    swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    persisted = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    assert len(persisted["digest_history"]) <= 256
    assert Path(os.path.realpath(str(new_hot))).as_posix() in persisted["digest_history"]


@pytest.mark.parametrize("accept_artifact_sha", [False, True])
def test_consumption_attribution_metadata_for_audit_digest_and_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accept_artifact_sha: bool
) -> None:
    b_root = tmp_path / "bridge_work"
    sess_dir = tmp_path / "sessions"
    brain_dir = tmp_path / "brain"
    sess_dir.mkdir(parents=True)
    brain_dir.mkdir(parents=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    # P1 audit candidate.
    audit_repo = tmp_path / "audit_repo"
    _make_git_repo(audit_repo, files={"app.py": "x = 1\n"})
    (audit_repo / "app.py").write_text("\n".join(f"val_{i} = {i}" for i in range(70)) + "\n", encoding="utf-8")
    (sess_dir / "s1.json").write_text(json.dumps({"last_git_cwd": str(audit_repo)}), encoding="utf-8")

    # P2 digest candidate (settled mtime).
    dig_repo = tmp_path / "dig_repo"
    _make_git_repo(dig_repo, files={"pkg/mod.py": _big_py("attr")})
    mod_p = dig_repo / "pkg" / "mod.py"
    t0 = time.time()
    os.utime(mod_p, (t0 - 120.0, t0 - 120.0))
    mod_sha = hashlib.sha256(mod_p.read_bytes()).hexdigest()

    tx = brain_dir / "worker-attr" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": str(mod_p)}},
                {"name": "read_file", "args": {"Path": str(mod_p)}},
            ],
        })
        + "\n",
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    store = _patch_clean_env(
        monkeypatch,
        tmp_path,
        spawn_log=spawn_log,
        accept_artifact_sha=accept_artifact_sha,
    )

    # Tick 1: dispatches P1 audit.
    r1 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r1["dispatched"] is not None
    assert r1["dispatched"]["kind"] == "audit"
    jid_audit = r1["dispatched"]["job_id"]

    sdir = b_root / "00_STATE" / "swarm_sidecar"
    st_mid = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    audit_job_meta = st_mid["active_jobs"][jid_audit]
    expected_diff_sha = audit_job_meta["diff_sha"]
    assert audit_job_meta["artifact_content_sha256"] == expected_diff_sha

    if accept_artifact_sha:
        assert spawn_log[0]["artifact_content_sha256"] == expected_diff_sha
    else:
        assert "artifact_content_sha256" not in spawn_log[0]

    # Complete P1 audit with explicit task_id -> tick 2 harvests audit meta and dispatches P2 digest.
    store[jid_audit]["status"] = "done"
    store[jid_audit]["task_id"] = "task-audit-42"
    store[jid_audit]["result_text"] = "# Audit\nNo defects."

    r2 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 2.0)
    assert len(r2["harvested"]["audits"]) == 1
    assert r2["dispatched"] is not None
    assert r2["dispatched"]["kind"] == "digest"
    jid_dig = r2["dispatched"]["job_id"]

    if accept_artifact_sha:
        assert spawn_log[1]["artifact_content_sha256"] == mod_sha
    else:
        assert "artifact_content_sha256" not in spawn_log[1]

    audit_metas = list((sdir / "audits").glob("*.meta.json"))
    assert len(audit_metas) == 1
    ameta = json.loads(audit_metas[0].read_text(encoding="utf-8"))
    assert ameta["task_id"] == "task-audit-42"
    assert ameta["artifact_content_sha256"] == expected_diff_sha

    # Complete P2 digest with explicit task_id -> tick 3 harvests digest metadata.
    store[jid_dig]["status"] = "done"
    store[jid_dig]["task_id"] = "task-digest-99"
    store[jid_dig]["result_text"] = "# Structural Digest: pkg/mod.py\nExports attr_0..attr_139."

    r3 = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 4.0)
    assert "pkg/mod.py" in r3["harvested"]["digests"]

    dkey = pool_router.compute_digest_key({"pkg/mod.py": mod_sha}, schema_ver="v1")
    dig_rec = pool_router.read_file_digest(dkey, root=b_root, file_sha256=mod_sha,
                                           workspace_hash=pool_router.digest_workspace_hash(dig_repo))
    assert dig_rec is not None
    assert dig_rec["meta"]["task_id"] == "task-digest-99"
    assert dig_rec["meta"]["file_sha256"] == mod_sha
    assert dig_rec["meta"]["artifact_content_sha256"] == mod_sha

    # Verify log harvest metadata carries task_id and artifact_content_sha256.
    log_sha = hashlib.sha256(b"log-payload").hexdigest()
    store["bg-log-meta"] = {
        "job_id": "bg-log-meta",
        "task_id": "task-log-77",
        "status": "done",
        "result_text": "Root cause: AssertionError",
    }
    st_cur = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    st_cur.setdefault("active_jobs", {})["bg-log-meta"] = {
        "job_id": "bg-log-meta",
        "kind": "log",
        "source": "swarm_sidecar_log",
        "conv_id": "worker-attr",
        "output_sha": log_sha,
        "dispatched_at": t0,
    }
    (sdir / "state.json").write_text(json.dumps(st_cur), encoding="utf-8")
    r_log = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 6.0)
    assert len(r_log["harvested"]["logs"]) == 1
    log_metas = list((sdir / "logs").glob("*.meta.json"))
    assert len(log_metas) == 1
    lmeta = json.loads(log_metas[0].read_text(encoding="utf-8"))
    assert lmeta["task_id"] == "task-log-77"
    assert lmeta["artifact_content_sha256"] == log_sha


def test_stale_queued_digest_replacement_dispatch_rehash_drop_and_cooldown_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    brain_dir = tmp_path / "brain"
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))

    # Case A: stale queued sha1 is replaced in queue by newer settled sha2 for same full_path.
    repo = tmp_path / "q_repo"
    _make_git_repo(repo, files={"src/target.py": _big_py("v2")})
    target_p = repo / "src" / "target.py"
    t0 = time.time()
    os.utime(target_p, (t0 - 120.0, t0 - 120.0))
    norm_target = Path(os.path.realpath(str(target_p))).as_posix()
    sha2 = hashlib.sha256(target_p.read_bytes()).hexdigest()
    stale_sha1 = "0" * 64

    tx = brain_dir / "worker-q" / ".system_generated" / "logs" / "transcript.jsonl"
    tx.parent.mkdir(parents=True)
    tx.write_text(
        json.dumps({"type": "SYSTEM_MESSAGE", "content": "<swarm_worker>w</swarm_worker>"})
        + "\n"
        + json.dumps({
            "type": "PLANNER_RESPONSE",
            "tool_calls": [
                {"name": "read_file", "args": {"Path": str(target_p)}},
                {"name": "read_file", "args": {"Path": str(target_p)}},
            ],
        })
        + "\n",
        encoding="utf-8",
    )

    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "state.json").write_text(
        json.dumps({
            "version": 1,
            "queue": [
                {
                    "priority": 2,
                    "kind": "digest",
                    "dedupe_key": f"digest:src/target.py:{stale_sha1}",
                    "project": str(repo),
                    "rel_path": "src/target.py",
                    "full_path": norm_target,
                    "file_sha256": stale_sha1,
                    "root_cid": "worker-q",
                    "files": ["src/target.py"],
                    "prompt": "stale",
                    "title": "Sidecar Digest: target.py",
                    "created_at_ts": t0 - 10.0,
                }
            ],
        }),
        encoding="utf-8",
    )

    spawn_log: List[Dict[str, Any]] = []
    _patch_clean_env(monkeypatch, tmp_path, spawn_log=spawn_log)
    r_rep = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert r_rep["dispatched"] is not None
    assert r_rep["queue_len"] == 0
    assert len(spawn_log) == 1
    assert spawn_log[0]["artifact_content_sha256"] == sha2

    # Case B: queued digest whose file mutated (and new sha is still debouncing) is dropped at dispatch.
    tx.write_text("", encoding="utf-8")
    mut_p = repo / "src" / "mutated.py"
    mut_p.write_text(_big_py("m2"), encoding="utf-8")
    os.utime(mut_p, (t0 + 40.0, t0 + 40.0))
    norm_mut = Path(os.path.realpath(str(mut_p))).as_posix()
    (sdir / "state.json").write_text(
        json.dumps({
            "version": 1,
            "queue": [
                {
                    "priority": 2,
                    "kind": "digest",
                    "dedupe_key": f"digest:src/mutated.py:{stale_sha1}",
                    "project": str(repo),
                    "rel_path": "src/mutated.py",
                    "full_path": norm_mut,
                    "file_sha256": stale_sha1,
                    "root_cid": "worker-q",
                    "files": ["src/mutated.py"],
                    "prompt": "stale",
                    "title": "Sidecar Digest: mutated.py",
                    "created_at_ts": t0 + 35.0,
                }
            ],
        }),
        encoding="utf-8",
    )
    r_drop = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 40.0)
    assert r_drop["dispatched"] is None
    assert r_drop["skipped_reason"] == "stale_digest_sha"
    assert r_drop["queue_len"] == 0
    assert len(spawn_log) == 1

    # Case C: queued digest item blocked by digest_history 1800s cooldown in _can_dispatch_item.
    mut_sha2 = hashlib.sha256(mut_p.read_bytes()).hexdigest()
    (sdir / "state.json").write_text(
        json.dumps({
            "version": 1,
            "digest_history": {
                norm_mut: {
                    "last_dispatched_at": t0 + 100.0,
                    "last_sha": stale_sha1,
                    "first_seen_sha": mut_sha2,
                    "first_seen_at": t0 + 40.0,
                }
            },
            "queue": [
                {
                    "priority": 2,
                    "kind": "digest",
                    "dedupe_key": f"digest:src/mutated.py:{mut_sha2}",
                    "project": str(repo),
                    "rel_path": "src/mutated.py",
                    "full_path": norm_mut,
                    "file_sha256": mut_sha2,
                    "root_cid": "worker-q",
                    "files": ["src/mutated.py"],
                    "prompt": "fresh",
                    "title": "Sidecar Digest: mutated.py",
                    "created_at_ts": t0 + 150.0,
                }
            ],
        }),
        encoding="utf-8",
    )
    r_cd = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0 + 200.0)
    assert r_cd["dispatched"] is None
    assert r_cd["skipped_reason"] == "digest_file_cooldown"
    assert len(spawn_log) == 1
