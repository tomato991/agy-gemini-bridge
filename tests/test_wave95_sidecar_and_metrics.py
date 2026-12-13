#!/usr/bin/env python3
"""Behavior tests for Wave 9.5 active worktree discovery, digest_key dedup, and eta_in_ex_nonbridge_ttl."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

import analytics
import autopilot
import pool_router
import swarm_sidecar
import usage_report


def _iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lines_py(n: int, prefix: str = "x") -> str:
    return "\n".join(f"{prefix}_{i} = {i}" for i in range(n)) + "\n"


def _make_git_repo(
    repo_dir: Path,
    files: Dict[str, str],
    *,
    mtime: Optional[float] = None,
    commit_ts: Optional[float] = None,
) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo_dir), check=True, capture_output=True)
    for rel, content in files.items():
        fp = repo_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo_dir), check=True, capture_output=True)
    env = dict(os.environ)
    if commit_ts is not None:
        iso_c = f"{int(commit_ts)} +0000"
        env["GIT_AUTHOR_DATE"] = iso_c
        env["GIT_COMMITTER_DATE"] = iso_c
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo_dir), env=env, check=True, capture_output=True)
    if mtime is not None:
        _set_tree_mtime(repo_dir, mtime)


def _set_tree_mtime(root: Path, mtime: float) -> None:
    for p in [root, *root.rglob("*")]:
        with contextlib_suppress_os():
            os.utime(p, (mtime, mtime))


class contextlib_suppress_os:
    def __enter__(self) -> "contextlib_suppress_os":
        return self

    def __exit__(self, exc_type: Any, _exc: Any, _tb: Any) -> bool:
        return exc_type is not None and issubclass(exc_type, OSError)


def _base_cfg() -> Dict[str, Any]:
    return {
        "swarm_sidecar_enabled": True,
        "sidecar_idle_prefetch": True,  # Exercise the opt-in P1.5/P2 scheduler.
        "swarm_sidecar_interval_s": 5.0,
        "local_llm_model": "Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M",
        "max_parallel_tabs": 4,
        "max_heavy_tabs": 2,
        "gemini_account_indices": [0, 1],
    }


def _healthy_pool() -> Dict[str, Any]:
    return {
        "healthy_accounts": 2,
        "healthy_indices": [0, 1],
        "cooldown_accounts": 0,
        "all_in_cooldown": False,
        "accounts": [
            {"account_index": 0, "state": "healthy"},
            {"account_index": 1, "state": "healthy"},
        ],
    }


def _patch_sidecar_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    spawn_log: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Dict[str, Any]]:
    store: Dict[str, Dict[str, Any]] = {}
    calls = spawn_log if spawn_log is not None else []
    counter = {"n": 0}

    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
    monkeypatch.setattr(
        swarm_sidecar,
        "probe_chrome_devtools_fast",
        lambda timeout=0.10, check_cdp_port=True: {"reachable": True, "state": "tcp_ok"},
    )
    monkeypatch.setattr(
        swarm_sidecar,
        "audit_chrome_proxy_split_brain",
        lambda *a, **kw: {"split_brain": False, "reason": "ok", "chrome_pid": 1234, "actual_port": 7897},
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
    monkeypatch.setattr(pool_router, "get_account_pool_status", lambda bridge_root, cfg=None: _healthy_pool())
    monkeypatch.setattr(pool_router, "probe_local_llm_cached", lambda **kw: (True, {"healthy": True, "reason": "ok"}))

    def _fake_list_jobs(*, limit: int = 20, status_filter=None, prefix=None):
        return [dict(v) for v in store.values()][:limit]

    def _fake_get_job(job_id: str, *, include_result: bool = True):
        rec = store.get(job_id)
        return dict(rec) if rec else None

    def _fake_spawn(**kwargs: Any):
        counter["n"] += 1
        jid = f"bg-w95-{counter['n']}"
        calls.append(dict(kwargs))
        store[jid] = {
            "job_id": jid,
            "status": "running",
            "source": kwargs.get("source"),
            "caller_kind": kwargs.get("caller_kind"),
            "mode": kwargs.get("mode"),
            "project": kwargs.get("project"),
            "files": list(kwargs.get("files") or ()),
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

    monkeypatch.setattr(autopilot, "list_jobs", _fake_list_jobs)
    monkeypatch.setattr(autopilot, "get_job", _fake_get_job)
    monkeypatch.setattr(autopilot, "spawn_background_job", _fake_spawn)
    return store


def _pr_row(
    ts: float,
    *,
    model: str = "gemini-4-hydrogen-high",
    inp: int = 1000,
    cr: int = 9000,
    out: int = 500,
    tool_calls: Optional[List[Dict[str, Any]]] = None,
) -> str:
    row: Dict[str, Any] = {
        "type": "PLANNER_RESPONSE",
        "created_at": _iso(ts),
        "model": model,
        "input_tokens": inp,
        "cache_read_tokens": cr,
        "output_tokens": out,
    }
    if tool_calls is not None:
        row["tool_calls"] = tool_calls
    return json.dumps(row, separators=(",", ":"))


def _write_transcript(brain_dir: Path, sess_id: str, lines: List[str], *, mtime: float) -> Path:
    p = brain_dir / sess_id / ".system_generated" / "logs" / "transcript.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(p, (mtime, mtime))
    return p


def _append_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, separators=(",", ":")) + "\n")


def _offload_row(
    ts: float,
    *,
    task_id: str,
    raw_in: int,
    cond_out: int,
    channel: str = "local-llm",
    caller_kind: str = "coordinator",
    source: str = "",
    agy_session_id: str = "",
    session_hash: str = "",
    root_session_hash: str = "",
    cache_epoch_id: str = "",
    artifact_sha: str = "",
    digest_key: str = "",
    consumed_by_agy: Any = None,
    event_type: str = "collect",
) -> Dict[str, Any]:
    dt_local = datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d")
    ev: Dict[str, Any] = {
        "schema_version": "1.0.0",
        "ts_utc": _iso(ts),
        "date_local": dt_local,
        "event_type": event_type,
        "task_id": task_id,
        "task_type": "digest",
        "channel": channel,
        "web_model": "4 Hydrogen",
        "caller_kind": caller_kind,
        "raw_input_bytes": raw_in * 4,
        "raw_input_tokens_est": raw_in,
        "condensed_result_bytes": cond_out * 4,
        "condensed_result_tokens_est": cond_out,
        "latency_s": 0.8,
        "status": "ok",
        "synthetic": False,
    }
    if source:
        ev["source"] = source
    if agy_session_id:
        ev["agy_session_id"] = agy_session_id
    if session_hash:
        ev["session_hash"] = session_hash
    if root_session_hash:
        ev["root_session_hash"] = root_session_hash
    if cache_epoch_id:
        ev["cache_epoch_id"] = cache_epoch_id
    if artifact_sha:
        ev["artifact_content_sha256"] = artifact_sha
    if digest_key:
        ev["digest_key"] = digest_key
    if consumed_by_agy is not None:
        ev["consumed_by_agy"] = consumed_by_agy
    return ev


@pytest.fixture()
def w95_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Path]:
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    t_dir = tmp_path / "telemetry"
    t_dir.mkdir()
    monkeypatch.setenv("AGY_BRIDGE_TELEMETRY_DIR", str(t_dir))
    broot = tmp_path / "bridge_work"
    broot.mkdir()
    brain_dir = home_dir / ".gemini" / "antigravity-cli" / "brain"
    brain_dir.mkdir(parents=True)
    for cache_dict in (
        usage_report._MEM_TX_DISK_CACHE,
        usage_report._MEM_TX_DIR_CACHE,
        usage_report._MEM_TX_PARSED,
        usage_report._MEM_SETTLED_AGG_CACHE,
        usage_report._MEM_TL_CACHE,
        usage_report._MEM_PRICE_CACHE,
        usage_report._MEM_SNAP_CACHE,
        usage_report._MEM_SESS_ALIAS_CACHE,
        usage_report._MEM_SIDECAR_SUM_CACHE,
    ):
        cache_dict.clear()
    usage_report._MEM_W8_METRICS_CACHE.clear()
    for cache_dict in analytics._CACHES.values():
        cache_dict.clear()
    return {"home": home_dir, "telemetry": t_dir, "bridge_root": broot, "brain": brain_dir}


def test_active_worktree_discovery_filters_stale_pytest_tmp_and_caps_12(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home_dir = tmp_path / "home"
    b_root = tmp_path / "bridge_work"
    sess_dir = tmp_path / "empty_sessions"
    brain_dir = tmp_path / "empty_brain"
    tmp_scan = tmp_path / "tmp_scan"
    for d in (home_dir, sess_dir, brain_dir, tmp_scan):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(sess_dir))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(brain_dir))
    monkeypatch.setenv("AGY_TMP_WORKTREE_ROOT", str(tmp_scan))

    t0 = time.time()
    cli_wt_active = home_dir / ".gemini" / "antigravity-cli" / "worktrees" / "wt_active_cli"
    ag_wt_nested = home_dir / ".gemini" / "antigravity" / "worktrees" / "repo_grp" / "wt_nested"
    cli_wt_stale = home_dir / ".gemini" / "antigravity-cli" / "worktrees" / "wt_stale_cli"
    tmp_wt_active = tmp_scan / "myrepo-wt-1"
    tmp_wt_stale = tmp_scan / "myrepo-wt-stale"
    tmp_wt_pytest = tmp_scan / "pytest-of-alice-wt-1"
    tmp_wt_tmp = tmp_scan / "tmp1234-wt-1"

    _make_git_repo(cli_wt_active, {"mod_cli.py": _lines_py(260, "cli")}, mtime=t0 - 30.0, commit_ts=t0 - 1500.0)
    _make_git_repo(ag_wt_nested, {"mod_nest.py": _lines_py(220, "nest")}, mtime=t0 - 40.0, commit_ts=t0 - 1500.0)
    _make_git_repo(cli_wt_stale, {"mod_stale.py": _lines_py(220, "stale")}, mtime=t0 - 1200.0, commit_ts=t0 - 1500.0)
    _make_git_repo(tmp_wt_active, {"mod_tmp.py": _lines_py(220, "tmpw")}, mtime=t0 - 20.0, commit_ts=t0 - 1500.0)
    _make_git_repo(tmp_wt_stale, {"mod_old.py": _lines_py(220, "old")}, mtime=t0 - 950.0, commit_ts=t0 - 1500.0)
    _make_git_repo(tmp_wt_pytest, {"mod_pyt.py": _lines_py(220, "pyt")}, mtime=t0 - 10.0, commit_ts=t0 - 1500.0)
    _make_git_repo(tmp_wt_tmp, {"mod_tmppfx.py": _lines_py(220, "tmpp")}, mtime=t0 - 10.0, commit_ts=t0 - 1500.0)

    # Dirty edit in cli_wt_active (>200L, <60 changed lines so only P1.5 fires) with mtime >= 10s debounce.
    with (cli_wt_active / "mod_cli.py").open("a", encoding="utf-8") as fh:
        fh.write("dirty_flag = True\n")
    os.utime(cli_wt_active / "mod_cli.py", (t0 - 15.0, t0 - 15.0))
    os.utime(cli_wt_active, (t0 - 15.0, t0 - 15.0))

    # Dynamic state file inside tmp_wt_active must STILL be ignored by P1.5 anti-churn.
    dyn_state = tmp_wt_active / "00_STATE" / "state.json"
    dyn_state.parent.mkdir(parents=True, exist_ok=True)
    dyn_state.write_text('{"x": 1}\n' * 220, encoding="utf-8")
    os.utime(dyn_state, (t0 - 15.0, t0 - 15.0))

    discovered = swarm_sidecar._discover_active_worktrees(t0)
    real_disc = set(discovered)
    assert os.path.realpath(str(cli_wt_active)) in real_disc
    assert os.path.realpath(str(ag_wt_nested)) in real_disc
    assert os.path.realpath(str(tmp_wt_active)) in real_disc
    assert os.path.realpath(str(cli_wt_stale)) not in real_disc
    assert os.path.realpath(str(tmp_wt_stale)) not in real_disc
    assert os.path.realpath(str(tmp_wt_pytest)) not in real_disc
    assert os.path.realpath(str(tmp_wt_tmp)) not in real_disc

    # Verify P1.5 dispatches on the discovered active worktree while skipping stale & dynamic state.
    spawn_log: List[Dict[str, Any]] = []
    _patch_sidecar_env(monkeypatch, tmp_path, spawn_log=spawn_log)
    res = swarm_sidecar.run_once(b_root, _base_cfg(), now=t0)
    assert res["dispatched"] is not None
    assert res["dispatched"]["priority"] == "P1.5"
    assert res["dispatched"]["kind"] == "digest"
    assert res["dispatched"]["mode"] == "local-llm"
    assert spawn_log[0]["files"] == ["mod_cli.py"]
    assert all(c["files"] != ["00_STATE/state.json"] for c in spawn_log)

    # Verify cap <= 12 newest by mtime and bounded scan < 50ms when 15 active worktrees exist.
    cap_scan = tmp_path / "cap_scan"
    cap_scan.mkdir()
    created_wts: List[Path] = []
    for i in range(15):
        wt_i = cap_scan / f"proj-wt-{i:02d}"
        _make_git_repo(wt_i, {"a.py": "x = 1\n"}, mtime=t0 - 500.0 + i * 20.0)
        created_wts.append(wt_i)
    monkeypatch.setenv("AGY_WORKTREE_SCAN_ROOTS", "")
    monkeypatch.setenv("AGY_TMP_WORKTREE_ROOT", str(cap_scan))
    ts_start = time.perf_counter()
    capped = swarm_sidecar._discover_active_worktrees(t0)
    elapsed_ms = (time.perf_counter() - ts_start) * 1000.0
    assert len(capped) == 12
    assert elapsed_ms < 50.0, f"worktree scan took {elapsed_ms:.2f}ms"
    newest_expected = {os.path.realpath(str(p)) for p in created_wts[-12:]}
    assert set(capped) == newest_expected


def test_digest_key_dedup_and_bridge_result_consumed_join(w95_env: Dict[str, Path]) -> None:
    now = time.time()
    brain = w95_env["brain"]
    t_dir = w95_env["telemetry"]
    broot = w95_env["bridge_root"]

    sess_raw = "conv-w95-digest-dedup"
    sess_hash = hashlib.sha256(sess_raw.encode("utf-8")).hexdigest()[:16]
    _write_transcript(
        brain,
        sess_raw,
        [
            _pr_row(now - 600, inp=2000, cr=0, out=100),
            _pr_row(now - 500, inp=500, cr=2000, out=100),
            _pr_row(now - 300, inp=3000, cr=0, out=100),
            _pr_row(now - 250, inp=500, cr=3000, out=100),
        ],
        mtime=now - 100,
    )

    dk_shared = "dk_shared_alpha_v1"
    sha_sc = "sha256_sidecar_file_1"
    _append_jsonl(
        t_dir / "guard_funnel.jsonl",
        [
            {
                "schema_version": 2,
                "event_id": "brc_pre_1",
                "ts": _iso(now - 580),
                "ts_utc": _iso(now - 580),
                "event": "bridge_result_consumed",
                "event_type": "bridge_result_consumed",
                "source_kind": "pre_read_digest",
                "digest_key": dk_shared,
                "file_sha": sha_sc,
                "agy_session_id": sess_raw,
                "episode_id": 1,
                "status": "ok",
                "synthetic": False,
            }
        ],
    )
    _append_jsonl(
        t_dir / "offload_events.jsonl",
        [
            # 1) Unconsumed sidecar digest promoted via bridge_result_consumed (joins on sha/digest_key)
            _offload_row(
                now - 590,
                task_id="t_sc_1",
                raw_in=5000,
                cond_out=500,
                caller_kind="swarm_sidecar",
                source="swarm_sidecar_digest",
                artifact_sha=sha_sc,
                consumed_by_agy=False,
            ),
            # 2) coord_sync_digest with same digest_key in same (session, epoch) -> 0 extra S_in!
            _offload_row(
                now - 570,
                task_id="t_sync_1",
                raw_in=5000,
                cond_out=500,
                source="coord_sync_digest",
                agy_session_id=sess_raw,
                digest_key=dk_shared,
                consumed_by_agy=True,
            ),
            # 3) pre_read_digest via session_hash alias + different wrapper sha, same digest_key -> 0 extra S_in!
            _offload_row(
                now - 560,
                task_id="t_preread_1",
                raw_in=5000,
                cond_out=500,
                source="pre_read_digest",
                session_hash=sess_hash,
                artifact_sha="sha_different_wrapper",
                digest_key=dk_shared,
                consumed_by_agy=True,
            ),
            # 4) Same digest_key in NEXT epoch (e1 after mid_zero at now - 300) -> admitted!
            _offload_row(
                now - 290,
                task_id="t_sync_e1",
                raw_in=4000,
                cond_out=400,
                source="coord_sync_digest",
                agy_session_id=sess_raw,
                digest_key=dk_shared,
                consumed_by_agy=True,
            ),
        ],
    )

    rep = usage_report.build_usage_report(broot, hours=1)
    w8 = rep["wave8_metrics"]
    adm = w8["admission"]
    assert adm["consumed_events_raw"] == 4
    assert adm["consumed_events_deduped"] == 2
    assert adm["dedup_dropped"] == 2
    assert w8["input_saved"]["s_in_realized_tokens"] == 4500 + 3600
    assert w8["diagnostics"]["sidecar_consumed"] == 1


def test_eta_in_ex_nonbridge_ttl_and_zero_gaming_and_na_guard(w95_env: Dict[str, Path]) -> None:
    now = time.time()
    brain = w95_env["brain"]
    t_dir = w95_env["telemetry"]
    broot = w95_env["bridge_root"]

    sess_id = "conv-w95-ttl-diag"
    base = now - 2500.0
    tx_path = _write_transcript(
        brain,
        sess_id,
        [
            # Cold zero
            _pr_row(base + 0, inp=2000, cr=0, out=100, tool_calls=[{"name": "read_file"}]),
            # Warm cache hit
            _pr_row(base + 100, inp=500, cr=2000, out=100, tool_calls=[{"name": "swarm_wait"}]),
            # Gap 300s >= 240s after swarm_wait -> EXCLUDED (+3000)
            _pr_row(base + 400, inp=3000, cr=0, out=100, tool_calls=[{"name": "post_message"}]),
            # Gap 300s >= 240s after post_message -> EXCLUDED (+2500)
            _pr_row(base + 700, inp=2500, cr=0, out=100, tool_calls=[]),
            # Gap 300s >= 240s after idle (tool_calls=[]) -> EXCLUDED (+1500)
            _pr_row(
                base + 1000,
                inp=1500,
                cr=0,
                out=100,
                tool_calls=[{"name": "mcp_agy-gemini-bridge_bridge_run", "args": {"prompt": "hi"}}],
            ),
            # Gap 300s >= 240s after mcp_agy-gemini-bridge_bridge_run -> NOT excluded!
            _pr_row(
                base + 1300,
                inp=4000,
                cr=0,
                out=100,
                tool_calls=[{"name": "run_command", "args": {"CommandLine": "agy-bridge jobs wait j1"}}],
            ),
            # Gap 300s >= 240s after run_command calling agy-bridge -> NOT excluded!
            _pr_row(base + 1600, inp=3500, cr=0, out=100, tool_calls=[{"name": "read_file"}]),
            # Gap 60s < 240s after read_file -> NOT excluded (hot bust)!
            _pr_row(base + 1660, inp=1000, cr=0, out=100, tool_calls=[{"name": "bridge_jobs"}]),
        ],
        mtime=now - 100.0,
    )

    # S_in = 10000 - 1000 = 9000
    _append_jsonl(
        t_dir / "offload_events.jsonl",
        [
            _offload_row(
                base + 100,
                task_id="t_ttl_1",
                raw_in=10000,
                cond_out=1000,
                agy_session_id=sess_id,
                consumed_by_agy=True,
            )
        ],
    )

    rep = usage_report.build_usage_report(broot, hours=2)
    w8 = rep["wave8_metrics"]
    in_s = w8["input_saved"]
    dg = w8["diagnostics"]

    u_actual = 2000 + 500 + 3000 + 2500 + 1500 + 4000 + 3500 + 1000
    s_in = 9000
    nb_toks = 3000 + 2500 + 1500

    assert in_s["u_actual_tokens"] == u_actual
    assert in_s["s_in_realized_tokens"] == s_in
    # Headline eta_in strictly untouched: S_in / (U_actual + S_in)
    assert in_s["eta_in_pct"] == round(100.0 * s_in / (u_actual + s_in), 2)
    assert dg["nonbridge_ttl_mid_zero_steps"] == 3
    assert dg["nonbridge_ttl_mid_zero_tokens"] == nb_toks
    assert in_s["nonbridge_ttl_mid_zero_steps"] == 3
    assert in_s["nonbridge_ttl_mid_zero_tokens"] == nb_toks

    expected_ex_ttl = round(100.0 * s_in / ((u_actual - nb_toks) + s_in), 2)
    assert dg["eta_in_ex_nonbridge_ttl_pct"] == expected_ex_ttl
    assert in_s["eta_in_ex_nonbridge_ttl_pct"] == expected_ex_ttl

    rendered = usage_report.render_usage_terminal(rep)
    diag_line = [ln for ln in rendered.splitlines() if ln.startswith("Diagnostics     :")][0]
    assert f"eta_in_ex_ttl={expected_ex_ttl:.2f}%" in diag_line

    # Hot append: add another >=240s mid_zero after bridge_jobs (must NOT exclude) and one after swarm_wait (MUST exclude).
    os.utime(tx_path, (now - 1.0, now - 1.0))
    with tx_path.open("a", encoding="utf-8") as fh:
        fh.write(_pr_row(base + 1960, inp=1200, cr=0, out=100, tool_calls=[{"name": "swarm_wait"}]) + "\n")
        fh.write(_pr_row(base + 2260, inp=2000, cr=0, out=100, tool_calls=[]) + "\n")
    rep_hot = usage_report.build_usage_report(broot, hours=2)
    assert rep_hot["wave8_metrics"]["diagnostics"]["nonbridge_ttl_mid_zero_steps"] == 4
    assert rep_hot["wave8_metrics"]["diagnostics"]["nonbridge_ttl_mid_zero_tokens"] == nb_toks + 2000

    # N/A guard when (U_actual - nonbridge_ttl_mid_zero_tokens + S_in) <= 0
    zero_home = w95_env["home"] / "zero_case"
    zero_brain = zero_home / ".gemini" / "antigravity-cli" / "brain"
    zero_tdir = w95_env["home"] / "zero_tel"
    zero_broot = w95_env["home"] / "zero_broot"
    zero_brain.mkdir(parents=True)
    zero_tdir.mkdir(parents=True)
    zero_broot.mkdir(parents=True)
    # Create a transcript with only a nonbridge_ttl_mid_zero step after a zero-input step (or use negative S_in)
    _write_transcript(
        zero_brain,
        "sess_zero_denom",
        [
            _pr_row(now - 500, inp=100, cr=0, out=0, tool_calls=[{"name": "swarm_wait"}]),
            _pr_row(now - 200, inp=500, cr=0, out=0, tool_calls=[]),
        ],
        mtime=now - 100.0,
    )
    _append_jsonl(
        zero_tdir / "offload_events.jsonl",
        [
            # S_in = 100 - 200 = -100; U_actual = 600, nb_ttl = 500 => u_ex + s_in = 100 - 100 = 0 <= 0!
            _offload_row(now - 500, task_id="t_neg", raw_in=100, cond_out=200, agy_session_id="sess_zero_denom", consumed_by_agy=True),
        ],
    )
    old_tel = os.environ.get("AGY_BRIDGE_TELEMETRY_DIR")
    os.environ["AGY_BRIDGE_TELEMETRY_DIR"] = str(zero_tdir)
    try:
        rep_zero = usage_report.build_usage_report(zero_broot, hours=1, brain_dir=zero_brain)
    finally:
        if old_tel is not None:
            os.environ["AGY_BRIDGE_TELEMETRY_DIR"] = old_tel
    assert rep_zero["wave8_metrics"]["diagnostics"]["eta_in_ex_nonbridge_ttl_pct"] is None
    assert "eta_in_ex_ttl=N/A" in usage_report.render_usage_terminal(rep_zero)


def test_warm_build_usage_report_days14_latency_under_15ms(w95_env: Dict[str, Path]) -> None:
    now = time.time()
    brain = w95_env["brain"]
    t_dir = w95_env["telemetry"]
    broot = w95_env["bridge_root"]

    for i in range(20):
        _write_transcript(
            brain,
            f"sess_perf_{i:02d}",
            [
                _pr_row(now - 3600 + i * 10, inp=2000, cr=0, out=100, tool_calls=[{"name": "swarm_wait"}]),
                _pr_row(now - 3200 + i * 10, inp=3000, cr=0, out=100, tool_calls=[{"name": "read_file"}]),
                _pr_row(now - 3100 + i * 10, inp=500, cr=3000, out=100),
            ],
            mtime=now - 600.0,
        )
    _append_jsonl(
        t_dir / "offload_events.jsonl",
        [
            _offload_row(
                now - 3500 + i * 10,
                task_id=f"tp_{i:02d}",
                raw_in=4000,
                cond_out=400,
                agy_session_id=f"sess_perf_{i:02d}",
                digest_key=f"dk_perf_{i:02d}",
                consumed_by_agy=True,
            )
            for i in range(20)
        ],
    )

    # Cold build populates v3 cache with nb_ttl_mz
    cold = usage_report.build_usage_report(broot, days=14)
    assert cold["wave8_metrics"]["diagnostics"]["nonbridge_ttl_mid_zero_steps"] == 20

    samples_ms: List[float] = []
    for _ in range(25):
        t0 = time.perf_counter()
        usage_report.build_usage_report(broot, days=14)
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    samples_ms.sort()
    p95 = samples_ms[int(len(samples_ms) * 0.95)]
    assert p95 <= 15.0, f"warm build_usage_report(days=14) p95={p95:.2f}ms"


def test_auto_triggers_preserve_source_kind_on_stop_audit_and_inlined(w95_env: Dict[str, Path]) -> None:
    now = time.time()
    t_dir = w95_env["telemetry"]
    _append_jsonl(
        t_dir / "guard_funnel.jsonl",
        [
            {"schema_version": 2, "event_id": "sa_sk", "ts": _iso(now - 60), "ts_utc": _iso(now - 60), "event": "stop_audit", "event_type": "stop_audit", "result": "collected", "status": "collected", "digest_key": "dk_sa_1", "source_kind": "pre_read_digest", "episode_id": 1, "synthetic": False},
            {"schema_version": 2, "event_id": "sw_sk", "ts": _iso(now - 50), "ts_utc": _iso(now - 50), "event": "swarm_digest_inlined", "event_type": "swarm_digest_inlined", "digest_keys": ["dk_sw_1"], "source_kind": "custom_inlined_digest", "tier0_count": 0, "cached_count": 1, "episode_id": 2, "synthetic": False},
        ],
    )
    refs = {r["digest_key"]: r["source_kind"] for r in analytics.summarize_guard_funnel_auto_triggers(t_dir)["consumed_refs"]}
    assert refs == {"dk_sa_1": "pre_read_digest", "dk_sw_1": "custom_inlined_digest"}
    refs_win = {r["digest_key"]: r["source_kind"] for r in analytics.summarize_guard_funnel_auto_triggers(t_dir, since_ts=now - 120)["consumed_refs"]}
    assert refs_win == {"dk_sa_1": "pre_read_digest", "dk_sw_1": "custom_inlined_digest"}
