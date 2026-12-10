"""Wave 10 W10-4 (<=45s sync wait cap) and W10-1 (zero-context external swarm watcher) tests."""
from __future__ import annotations

import importlib.util
import json
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import swarm_sidecar


def _load_mcp_server():
    p = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts" / "mcp_server.py"
    spec = importlib.util.spec_from_file_location("mcp_server_w10_test", p)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def test_w10_4_mcp_wait_cap_respects_sync_max_wait_s(monkeypatch, tmp_path):
    cfg_dir = tmp_path / "home" / ".config" / "agy-gemini-bridge"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "guard.json").write_text(json.dumps({"sync_max_wait_s": 45.0}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AGY_BRIDGE_MAX_WAIT_S", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_MCP_WAIT_CAP_S", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_ALLOW_LONG_SYNC", raising=False)
    ms = _load_mcp_server()
    assert ms._cap_mcp_wait_seconds(None) == 45.0
    assert ms._cap_mcp_wait_seconds(120) == 45.0
    assert ms._cap_mcp_wait_seconds(20) == 20.0

    # Explicit env override still wins
    monkeypatch.setenv("AGY_BRIDGE_ALLOW_LONG_SYNC", "1")
    assert ms._cap_mcp_wait_seconds(120) == 120.0


def test_w10_1_watch_swarm_single_wake_settled_json(tmp_path):
    board = tmp_path / "board.json"
    board.write_text(
        json.dumps({
            "workers": [
                {"id": "w1", "status": "running", "summary": "coding"},
                {"id": "w2", "status": "done", "summary": "tests green"},
            ]
        }),
        encoding="utf-8",
    )

    def _finish_soon():
        time.sleep(0.08)
        board.write_text(
            json.dumps({
                "workers": [
                    {"id": "w1", "status": "done", "summary": "patched agy_guard.py"},
                    {"id": "w2", "status": "done", "summary": "tests green"},
                ]
            }),
            encoding="utf-8",
        )

    th = threading.Thread(target=_finish_soon, daemon=True)
    th.start()
    res = swarm_sidecar.watch_swarm_until_settled(
        board_path=board,
        bridge_root=tmp_path / "bw",
        timeout_s=2.0,
        poll_interval_s=0.02,
        max_summary_chars=3600,
    )
    th.join(timeout=2.0)
    assert res["ok"] is True
    assert res["settled"] is True
    assert res["workers_total"] == 2
    assert res["workers_terminal"] == 2
    assert res["workers_pending"] == 0
    assert "SETTLED" in res["summary_text"]
    assert len(res["summary_text"]) <= 3600


def test_w10_1_watch_swarm_timeout_and_markdown_board(tmp_path):
    md = tmp_path / "ACTIVE_SESSIONS.md"
    md.write_text(
        "| Session | Branch | Status | Summary |\n"
        "| --- | --- | --- | --- |\n"
        "| w1 | feat/a | active | still building |\n"
        "| w2 | feat/b | completed | merged ok |\n",
        encoding="utf-8",
    )
    res = swarm_sidecar.watch_swarm_until_settled(
        board_path=md,
        bridge_root=tmp_path / "bw",
        timeout_s=0.08,
        poll_interval_s=0.02,
        max_summary_chars=400,
    )
    assert res["ok"] is True
    assert res["settled"] is False
    assert res["workers_total"] == 2
    assert res["workers_terminal"] == 1
    assert res["workers_pending"] == 1
    assert "TIMEOUT" in res["summary_text"]
    assert len(res["summary_text"]) <= 400


def test_w10_1_bridge_cli_sidecar_watch_swarm_dispatch(tmp_path):
    import bridge

    board = tmp_path / "board.json"
    board.write_text(json.dumps({"workers": [{"id": "w1", "status": "done", "summary": "ok"}]}), encoding="utf-8")
    parser = bridge.build_parser()
    args = parser.parse_args(["sidecar", "watch-swarm", "--board", str(board), "--timeout", "1", "--poll-interval", "0.02", "--max-chars", "1000", "--json"])
    assert bridge.cmd_sidecar(args) == 0
