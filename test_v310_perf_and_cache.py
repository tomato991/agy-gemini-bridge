#!/usr/bin/env python3
"""Behavior-only tests for v3.1.0 hot-path performance, funnel cache, fast_cli, and lazy regex."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parent
PLUGIN_SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for p in (str(REPO_ROOT), str(PLUGIN_SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import analytics  # noqa: E402
import agy_guard  # noqa: E402
import guard_ops  # noqa: E402


def _make_event(
    idx: int,
    *,
    date_local: str = "2026-12-05",
    event: str = "guard_decision",
    action: str = "none",
    reason: str = "below_threshold",
    episode_id: int = 1,
    extra_pad: str = "",
) -> Dict[str, Any]:
    ev: Dict[str, Any] = {
        "schema_version": 2,
        "event_id": f"ev-{idx:06d}",
        "ts": f"{date_local}T10:{(idx // 60) % 60:02d}:{idx % 60:02d}Z",
        "ts_utc": f"{date_local}T10:{(idx // 60) % 60:02d}:{idx % 60:02d}Z",
        "date_local": date_local,
        "event": event,
        "event_type": event,
        "workspace_hash": "ws_perf_test",
        "session_hash": "sess_perf_test",
        "episode_id": episode_id,
        "mode": "advisory",
        "policy_version": "3.1.0-autopilot",
        "guard_version": "3.1.0",
        "synthetic": False,
        "platform": "agy",
    }
    if event == "guard_decision":
        ev.update(
            {
                "decision_id": f"dec-{idx:06d}",
                "candidate": True,
                "eligible": True,
                "unknown_width": False,
                "action": action,
                "reason": reason,
                "recommended_model": "4 Neon" if action != "none" else "",
            }
        )
    elif event == "bridge_started":
        ev["model"] = "4 Neon"
    elif event == "stop_audit":
        ev["audit_id"] = f"aud-{idx:06d}"
        ev["result"] = "collected"
        ev["status"] = "collected"
    elif event == "bridge_run":
        ev["decision_id"] = f"dec-{idx:06d}"
        ev["task_id"] = f"task-{idx:06d}"
        ev["status"] = "complete"
        ev["role"] = "4 Neon"
    if extra_pad:
        ev["note"] = extra_pad
    return ev


def _write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.write_text(
        "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows),
        encoding="utf-8",
    )


def _fresh_cold_summary(src_dir: Path, tmp_copy_dir: Path, *, days: int = 14) -> Dict[str, Any]:
    if tmp_copy_dir.exists():
        shutil.rmtree(tmp_copy_dir)
    tmp_copy_dir.mkdir(parents=True, exist_ok=True)
    for item in src_dir.glob("guard_funnel.jsonl*"):
        shutil.copy2(item, tmp_copy_dir / item.name)
    return analytics.summarize_guard_funnel(tmp_copy_dir, days=days)


def test_guard_ops_deduplicated_funnel_resolvers_and_versions() -> None:
    assert guard_ops._resolve_funnel_max_bytes is analytics._resolve_funnel_max_bytes
    assert guard_ops._resolve_funnel_max_archives is analytics._resolve_funnel_max_archives
    assert guard_ops.GUARD_OPS_VERSION == "3.1.0"
    assert agy_guard.GUARD_VERSION == "3.1.0"
    assert agy_guard.POLICY_VERSION == "3.1.0-autopilot"


def test_funnel_cache_cold_warm_append_rotation_and_truncation_bit_exact(tmp_path: Path) -> None:
    t_dir = tmp_path / "telemetry"
    ref_dir = tmp_path / "ref"
    t_dir.mkdir()

    initial_rows = [
        _make_event(1, date_local="2026-12-03"),
        _make_event(2, date_local="2026-12-03", action="nudge", reason="heavy_intent_prompt"),
        _make_event(3, date_local="2026-12-03", event="bridge_started", episode_id=1),
        _make_event(4, date_local="2026-12-04", event="bridge_collected", episode_id=1),
        _make_event(5, date_local="2026-12-04", event="stop_audit", episode_id=1),
        _make_event(2, date_local="2026-12-04", event="bridge_run", episode_id=1),
    ]
    active_path = t_dir / "guard_funnel.jsonl"
    _write_jsonl(active_path, initial_rows)

    cold = analytics.summarize_guard_funnel(t_dir, days=14)
    assert (t_dir / ".guard_funnel_cache.v1.json").is_file()
    warm = analytics.summarize_guard_funnel(t_dir, days=14)
    assert warm == cold

    # 1) Incremental append + duplicate event_id + partial tail completion
    with open(active_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_make_event(10, date_local="2026-12-05", action="would_deny", reason="heavy_intent_prompt")) + "\n")
        fh.write(json.dumps(_make_event(1, date_local="2026-12-03")) + "\n")  # duplicate event_id
        fh.write('{"schema_version":2,"event_id":"ev-partial-11"')

    inc_partial = analytics.summarize_guard_funnel(t_dir, days=14)
    assert inc_partial["ingestion"]["partial_tail"] is True
    assert inc_partial == _fresh_cold_summary(t_dir, ref_dir)

    with open(active_path, "a", encoding="utf-8") as fh:
        fh.write(',"date_local":"2026-12-05","ts":"2026-12-05T12:00:00Z","event":"soft_nudge"}\n')

    inc_completed = analytics.summarize_guard_funnel(t_dir, days=14)
    assert inc_completed["ingestion"]["partial_tail"] is False
    assert inc_completed == _fresh_cold_summary(t_dir, ref_dir)

    # 2) Log rotation (.1 rollover + brand-new active file with new inode)
    archive_1 = t_dir / "guard_funnel.jsonl.1"
    os.replace(active_path, archive_1)
    rotated_new_rows = [
        _make_event(20, date_local="2026-12-05", action="nudge", reason="everyday_intent_prompt"),
        _make_event(21, date_local="2026-12-05", event="bridge_started", episode_id=2),
    ]
    _write_jsonl(active_path, rotated_new_rows)
    rotated_summary = analytics.summarize_guard_funnel(t_dir, days=14)
    assert rotated_summary == _fresh_cold_summary(t_dir, ref_dir)

    # 3) Truncation / overwrite (smaller file size -> must invalidate & rebuild from offset 0)
    _write_jsonl(active_path, [_make_event(30, date_local="2026-12-05")])
    truncated_summary = analytics.summarize_guard_funnel(t_dir, days=14)
    assert truncated_summary == _fresh_cold_summary(t_dir, ref_dir)


def test_funnel_cache_warm_hit_at_least_10x_faster(tmp_path: Path) -> None:
    t_dir = tmp_path / "perf_telemetry"
    t_dir.mkdir()
    pad = "x" * 240
    rows = [
        _make_event(
            i,
            date_local="2026-12-05",
            action="nudge" if i % 25 == 0 else "none",
            reason="heavy_intent_prompt" if i % 25 == 0 else "below_threshold",
            episode_id=(i // 20) + 1,
            extra_pad=pad,
        )
        for i in range(6000)
    ]
    active_path = t_dir / "guard_funnel.jsonl"
    _write_jsonl(active_path, rows)
    assert active_path.stat().st_size > 2_000_000

    t0 = time.perf_counter()
    cold = analytics.summarize_guard_funnel(t_dir, days=14)
    cold_s = time.perf_counter() - t0

    t1 = time.perf_counter()
    warm = analytics.summarize_guard_funnel(t_dir, days=14)
    warm_s = time.perf_counter() - t1

    assert warm == cold
    assert cold_s / max(warm_s, 1e-6) >= 10.0, f"Expected >=10x speedup, got {cold_s:.4f}s vs {warm_s:.4f}s"


def test_fast_cli_dispatches_lightweight_subcommands_without_importing_bridge(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["HOME"] = str(tmp_path / "home")
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")

    for subcmd_args in (
        ["presets", "--json"],
        ["upgrade", "--help"],
        ["patch-apply", "--help"],
        ["pools", "--json"],
    ):
        probe = (
            "import sys, fast_cli; "
            f"argv = {subcmd_args!r}; "
            "rc = 0\n"
            "try:\n"
            "    rc = fast_cli.main(argv)\n"
            "except SystemExit as exc:\n"
            "    rc = int(exc.code or 0)\n"
            "assert 'bridge' not in sys.modules, f'bridge imported for {argv}'; "
            "raise SystemExit(rc)"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{subcmd_args} failed: rc={proc.returncode} err={proc.stderr}"
        if subcmd_args[0] == "presets":
            parsed = json.loads(proc.stdout)
            assert parsed["command"] == "presets"
            assert parsed["count"] >= 1
        elif subcmd_args[0] == "pools":
            parsed = json.loads(proc.stdout)
            assert parsed["command"] == "pools"
            assert "local_llm" in parsed

    # Global flag before subcommand cleanly falls back to bridge.main()
    fallback_probe = (
        "import sys, fast_cli; "
        "rc = fast_cli.main(['--no-sync', 'presets', '--json']); "
        "assert 'bridge' in sys.modules; "
        "raise SystemExit(rc)"
    )
    fb_proc = subprocess.run(
        [sys.executable, "-c", fallback_probe],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert fb_proc.returncode == 0, fb_proc.stderr
    assert json.loads(fb_proc.stdout)["command"] == "presets"


def test_agy_guard_lazy_regex_compilation_and_early_exit(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PLUGIN_SCRIPTS_DIR)
    env["HOME"] = str(tmp_path / "home")
    env["AGY_GUARD_CACHE_DIR"] = str(tmp_path / "cache")

    probe = (
        "import agy_guard\n"
        "lazy_objs = [v for v in vars(agy_guard).values() if isinstance(v, agy_guard._LazyRegex)]\n"
        "assert len(lazy_objs) >= 40\n"
        "assert all(not r.is_compiled for r in lazy_objs), 'compiled on bare import'\n"
        "res_tool = agy_guard.evaluate_hook('agy', 'PreToolUse', {'tool_name': 'write_to_file', 'tool_input': {'path': 'a.py'}})\n"
        "assert res_tool == {'decision': 'allow'}\n"
        "assert all(not r.is_compiled for r in lazy_objs), 'compiled on non-tracked PreToolUse'\n"
        "assert isinstance(agy_guard.STRONG_HEAVY_RE.pattern, str)\n"
        "assert isinstance(agy_guard.STRONG_HEAVY_RE.flags, int)\n"
        "assert not agy_guard.STRONG_HEAVY_RE.is_compiled\n"
        "m = agy_guard.STRONG_HEAVY_RE.search('Please blind audit the entire codebase')\n"
        "assert m is not None and agy_guard.STRONG_HEAVY_RE.is_compiled\n"
        "assert len(agy_guard.CLAUSE_SPLIT_RE.findall('a, b; c')) == 2\n"
        "assert agy_guard.ARCHIVE_RESULT_RE.match('03_ARCHIVE/t1.result.md') is not None\n"
        "assert agy_guard._EMAIL_RE.sub('[X]', 'a@b.com') == '[X]'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"LazyRegex probe failed: {proc.stderr}"
