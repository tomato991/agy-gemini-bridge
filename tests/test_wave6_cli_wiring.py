#!/usr/bin/env python3
"""Behavior-only offline tests for Wave 6 CLI wiring, sidecar deleted-worktree guard, pyproject, and docs."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import autopilot  # noqa: E402
import bridge  # noqa: E402
import fast_cli  # noqa: E402
import pool_router  # noqa: E402
import swarm_sidecar  # noqa: E402


def _make_fake_cli_module(mod_name: str, calls: List[Dict[str, Any]]) -> types.ModuleType:
    mod = types.ModuleType(mod_name)

    def _cli_main(argv: Any = None) -> int:
        args_list = list(argv or [])
        calls.append({"module": mod_name, "argv": args_list})
        if "--json" in args_list:
            print(json.dumps({"ok": True, "module": mod_name, "argv": args_list}))
        return 0

    mod.cli_main = _cli_main  # type: ignore[attr-defined]
    return mod


def test_fast_cli_and_bridge_gateway_collab_dispatch(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls: List[Dict[str, Any]] = []
    monkeypatch.setitem(sys.modules, "remote_mcp_gateway", _make_fake_cli_module("remote_mcp_gateway", calls))
    monkeypatch.setitem(sys.modules, "collab_sessions", _make_fake_cli_module("collab_sessions", calls))

    t0 = time.monotonic()
    assert fast_cli.main(["gateway", "status", "--json"]) == 0
    fast_gw_ms = (time.monotonic() - t0) * 1000.0
    gw_out = json.loads(capsys.readouterr().out)
    assert gw_out == {"ok": True, "module": "remote_mcp_gateway", "argv": ["status", "--json"]}
    assert fast_gw_ms < 5.0

    t1 = time.monotonic()
    assert fast_cli.main(["collab", "list", "--json"]) == 0
    fast_col_ms = (time.monotonic() - t1) * 1000.0
    col_out = json.loads(capsys.readouterr().out)
    assert col_out == {"ok": True, "module": "collab_sessions", "argv": ["list", "--json"]}
    assert fast_col_ms < 5.0

    assert bridge.main(["gateway", "up", "--workspace", ".", "--port", "0", "--json"]) == 0
    bridge_gw_out = json.loads(capsys.readouterr().out)
    assert bridge_gw_out == {
        "ok": True,
        "module": "remote_mcp_gateway",
        "argv": ["up", "--workspace", ".", "--port", "0", "--json"],
    }

    assert bridge.main(["collab", "wt", "create", "task-01", "--json"]) == 0
    bridge_col_out = json.loads(capsys.readouterr().out)
    assert bridge_col_out == {
        "ok": True,
        "module": "collab_sessions",
        "argv": ["wt", "create", "task-01", "--json"],
    }

    help_txt = bridge.build_parser().format_help()
    assert "agy-bridge gateway {up,stop,status,pair,pause-writes}" in help_txt
    assert "agy-bridge collab {start,report,finish,list,render,wt}" in help_txt
    assert fast_cli.main(["--help"]) == 0
    fast_help = capsys.readouterr().out
    assert "gateway" in fast_help
    assert "collab" in fast_help

    bin_wrapper = (REPO_ROOT / "bin" / "agy-bridge").read_text(encoding="utf-8")
    assert "gateway" in bin_wrapper and "collab" in bin_wrapper


def test_fast_cli_and_bridge_gateway_collab_missing_modules(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setitem(sys.modules, "remote_mcp_gateway", None)  # type: ignore[arg-type]
    monkeypatch.setitem(sys.modules, "collab_sessions", None)  # type: ignore[arg-type]

    assert fast_cli.main(["gateway", "status", "--json"]) == 2
    err_gw_fast = json.loads(capsys.readouterr().err)
    assert err_gw_fast["status"] == "ERROR"
    assert "remote_mcp_gateway" in err_gw_fast["error"]

    assert fast_cli.main(["collab", "list", "--json"]) == 2
    err_col_fast = json.loads(capsys.readouterr().err)
    assert err_col_fast["status"] == "ERROR"
    assert "collab_sessions" in err_col_fast["error"]

    assert bridge.main(["gateway", "status"]) == 1
    err_gw_bridge = json.loads(capsys.readouterr().err)
    assert err_gw_bridge["status"] == "ERROR"
    assert "remote_mcp_gateway" in err_gw_bridge["error"]

    assert bridge.main(["collab", "list"]) == 1
    err_col_bridge = json.loads(capsys.readouterr().err)
    assert err_col_bridge["status"] == "ERROR"
    assert "collab_sessions" in err_col_bridge["error"]


def test_fast_cli_gateway_and_collab_preserve_zero_bridge_import(tmp_path: Path) -> None:
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()
    stub_src = "def cli_main(argv=None):\n    import sys\n    assert 'bridge' not in sys.modules\n    return 0\n"
    (stub_dir / "remote_mcp_gateway.py").write_text(stub_src, encoding="utf-8")
    (stub_dir / "collab_sessions.py").write_text(stub_src, encoding="utf-8")

    for argv in (["gateway", "status"], ["collab", "list"]):
        code = (
            "import sys\n"
            f"sys.path.insert(0, {str(stub_dir)!r})\n"
            f"sys.path.append({str(REPO_ROOT)!r})\n"
            "import fast_cli\n"
            f"rc = fast_cli.main({argv!r})\n"
            "assert 'bridge' not in sys.modules\n"
            "raise SystemExit(rc)\n"
        )
        proc = subprocess.run(
            [sys.executable, "-S", "-B", "-c", code],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr


def test_swarm_sidecar_skips_deleted_worktree_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    b_root = tmp_path / "bridge_work"
    sdir = b_root / "00_STATE" / "swarm_sidecar"
    sdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AGY_GUARD_SESSIONS_DIR", str(tmp_path / "empty_sessions"))
    monkeypatch.setenv("AGY_BRAIN_DIR", str(tmp_path / "empty_brain"))

    wt_dir = tmp_path / "deleted_wt"
    wt_dir.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()

    state = {
        "version": 1,
        "queue": [
            {
                "priority": 1,
                "kind": "audit",
                "dedupe_key": f"audit:{wt_dir}:deadbeef1234",
                "worktree": str(wt_dir),
                "diff_sha": "deadbeef1234",
                "files": ["app.py"],
                "pass_diff": True,
                "prompt": "Blind-audit deleted worktree",
                "title": "Sidecar Blind-Audit: deleted_wt",
                "created_at_ts": now_ts,
            }
        ],
        "counts": {"p1_audit": 0, "p1_log": 0, "p1_log_offline": 0, "p2_digest": 0, "skipped": 0},
    }
    (sdir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    shutil.rmtree(wt_dir)

    spawn_calls: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        autopilot,
        "spawn_background_job",
        lambda **kwargs: (spawn_calls.append(kwargs), {"dispatched": True, "job_id": "bg-unexpected"})[1],
    )
    monkeypatch.setattr(autopilot, "list_jobs", lambda limit=100, status_filter=None, prefix=None: [])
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
        swarm_sidecar,
        "probe_chrome_devtools_fast",
        lambda timeout=0.10, check_cdp_port=True: {"reachable": True, "state": "tcp_ok"},
    )
    monkeypatch.setattr(
        pool_router,
        "get_account_pool_status",
        lambda root, cfg=None: {
            "total_accounts": 1,
            "healthy_accounts": 1,
            "active_leases": 0,
            "active_heavy_leases": 0,
            "accounts": [
                {
                    "account_index": 0,
                    "account_url": "https://gemini.google.com/u/0/app",
                    "status": "healthy",
                    "consecutive_errors": 0,
                    "cooldown_remaining_s": 0.0,
                    "auth_quarantine_remaining_s": 0.0,
                }
            ],
        },
    )
    monkeypatch.setattr(
        pool_router,
        "probe_local_llm_cached",
        lambda **kw: (False, {"healthy": False, "reason": "disabled"}),
    )

    cfg = {
        "mode": "hybrid",
        "autopilot": True,
        "sidecar_enabled": True,
        "local_llm_auto": False,
        "max_parallel_tabs": 4,
        "max_heavy_tabs": 2,
    }

    dry_res = swarm_sidecar.run_once(b_root, cfg, dry_run=True, now=now_ts + 1.0)
    assert dry_res["dispatched"] is None
    assert dry_res["skipped_reason"] == "deleted_worktree"
    assert len(spawn_calls) == 0

    res = swarm_sidecar.run_once(b_root, cfg, dry_run=False, now=now_ts + 2.0)
    assert res["dispatched"] is None
    assert res["skipped_reason"] == "deleted_worktree"
    assert res["counts"]["skipped"] == 1
    assert res["queue_len"] == 0
    assert len(spawn_calls) == 0

    persisted = json.loads((sdir / "state.json").read_text(encoding="utf-8"))
    assert persisted["queue"] == []
    assert persisted["counts"]["skipped"] == 1


def test_wave6_pyproject_and_docs_metadata() -> None:
    pp = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'version = "3.2.0"' in pp
    assert "dependencies = []" in pp
    assert '"collab_sessions"' in pp
    assert '"remote_mcp_gateway"' in pp

    manual = REPO_ROOT / "skills" / "agy-gemini-bridge" / "references" / "MANUAL.md"
    assert manual.stat().st_size <= 13500
    for doc_path in (REPO_ROOT / "README.md", REPO_ROOT / "CHANGELOG.md", manual):
        txt = doc_path.read_text(encoding="utf-8")
        assert "gateway" in txt
        assert "collab" in txt
        assert "mingzi206-gh/GemBridge" in txt
