from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import autopilot
import mcp_server
import pool_router


def test_a2_v2_heavy_tier_self_contained_dirty_git_and_safety_rejects(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")

    # 1. tier="heavy" with explicit existing file dispatches
    p_file = autopilot.evaluate_predispatch_plan(
        "Audit src/app.py for race conditions",
        tier="heavy",
        cwd=str(repo),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_file["dispatch"] is True
    assert p_file["tier"] == "heavy_explicit"
    assert p_file["files"] == ["src/app.py"]

    # 2. tier="heavy" self-contained architecture/comparison question without filenames dispatches
    p_arch = autopilot.evaluate_predispatch_plan(
        "Compare Raft and Paxos consensus invariants in distributed storage",
        tier="heavy",
        cwd=str(repo),
        local_llm_healthy=False,
        chrome_ready=True,
        daemon_alive=True,
    )
    assert p_arch["dispatch"] is True
    assert p_arch["pool"] == "web-gemini"
    assert p_arch["task_type"] in ("architecture", "research", "blind-audit")

    # 3. Git repo with dirty modified source files resolves up to 3 files for heavy audit/refactor intent
    subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
    for i in range(4):
        (repo / "src" / f"m{i}.py").write_text(f"val = {i}\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    for i in range(4):
        (repo / "src" / f"m{i}.py").write_text(f"val = {i + 10}\n", encoding="utf-8")

    p_dirty = autopilot.evaluate_predispatch_plan(
        "Audit and refactor architecture boundaries across modified modules",
        tier="heavy",
        cwd=str(repo),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_dirty["dispatch"] is True
    assert 1 <= len(p_dirty["files"]) <= 3
    assert all(f.startswith("src/m") and f.endswith(".py") for f in p_dirty["files"])

    # 4. Bare continuation, inline secrets, and zero-context tiny edits remain rejected
    for bare in ("\u7ee7\u7eed", "continue"):
        p_bare = autopilot.evaluate_predispatch_plan(
            bare,
            tier="heavy",
            cwd=str(repo),
            local_llm_healthy=True,
            chrome_ready=True,
        )
        assert p_bare["dispatch"] is False

    p_sec = autopilot.evaluate_predispatch_plan(
        "Audit architecture with token AIzaSyABCDEFGHIJKLMNOPQRSTUVWX",
        tier="heavy",
        cwd=str(repo),
        local_llm_healthy=True,
        chrome_ready=True,
    )
    assert p_sec["dispatch"] is False
    assert p_sec["reason"] == "possible_inline_secret"

    p_typo = autopilot.evaluate_predispatch_plan(
        "fix typo",
        tier="heavy",
        cwd=str(repo),
        local_llm_healthy=True,
        chrome_ready=True,
    )
    assert p_typo["dispatch"] is False


def test_c2_wish_patch_routing_for_tests_refactor_and_docs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "core.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")

    assert hasattr(autopilot, "detect_wish_patch_intent")
    assert autopilot.detect_wish_patch_intent("write tests for pkg/core.py", ["pkg/core.py"]) is True
    assert autopilot.detect_wish_patch_intent("\u65b0\u589e\u5355\u6d4b pkg/core.py", ["pkg/core.py"]) is True
    assert autopilot.detect_wish_patch_intent("refactor pkg/core.py with unified diff", ["pkg/core.py"]) is True
    assert autopilot.detect_wish_patch_intent("\u751f\u6210\u6587\u6863 README.md", ["README.md"]) is True
    assert autopilot.detect_wish_patch_intent("write tests without files", []) is False

    p_test = autopilot.evaluate_predispatch_plan(
        "\u8865\u5168\u6d4b\u8bd5 for pkg/core.py",
        tier="heavy",
        cwd=str(repo),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_test["dispatch"] is True
    assert p_test["preset"] == "wish-patch"
    assert p_test["task_type"] == "architecture"
    assert p_test["model"] == "4 Neon"
    assert p_test["thinking"] == "XHigh"
    assert p_test["compact"] is True

    p_doc = autopilot.evaluate_predispatch_plan(
        "draft doc for README.md API usage",
        tier="heavy",
        cwd=str(repo),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_doc["dispatch"] is True
    assert p_doc["preset"] == "wish-patch"
    assert p_doc["task_type"] == "content-draft"
    assert p_doc["thinking"] == "XHigh"
    assert p_doc["compact"] is True


def test_e2_keepwarm_periodic_refresh_and_clean_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits: List[float] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(time.monotonic())
            body = json.dumps({"data": [{"id": pool_router.DEFAULT_LOCAL_LLM_MODEL}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    stop_ev = threading.Event()
    kw_thread = None
    try:
        home_dir = tmp_path / "home"
        cfg_dir = home_dir / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True)
        local_url = f"http://127.0.0.1:{port}/v1/chat/completions"
        (cfg_dir / "guard.json").write_text(
            json.dumps({"local_llm_auto": True, "local_llm_url": local_url}),
            encoding="utf-8",
        )
        hfile = tmp_path / "local_llm_health.json"
        monkeypatch.setenv("HOME", str(home_dir))
        monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(hfile))
        monkeypatch.delenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", raising=False)

        kw_thread = mcp_server._start_local_llm_health_keepwarm(stop_ev, interval_s=0.05)
        assert kw_thread is not None

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if len(hits) >= 2 and hfile.is_file():
                break
            time.sleep(0.02)
        assert len(hits) >= 2
        rec = json.loads(hfile.read_text(encoding="utf-8"))
        assert rec["healthy"] is True
        assert rec["ttl_s"] == 180.0

        t0 = time.monotonic()
        stop_ev.set()
        kw_thread.join(timeout=0.5)
        assert not kw_thread.is_alive()
        assert (time.monotonic() - t0) < 0.5

        monkeypatch.setenv("AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM", "1")
        stop_ev2 = threading.Event()
        assert mcp_server._start_local_llm_health_keepwarm(stop_ev2, interval_s=0.05) is None
    finally:
        stop_ev.set()
        if kw_thread is not None and kw_thread.is_alive():
            kw_thread.join(timeout=0.5)
        srv.shutdown()
        srv.server_close()


def test_x1_adaptive_sync_budget_and_mcp_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert hasattr(pool_router, "resolve_adaptive_sync_budget_s")

    # Normal uncongested call stays at 120.0s
    assert (
        pool_router.resolve_adaptive_sync_budget_s(
            120.0, task_type="research", model="4 Hydrogen", heavy_busy=0, max_heavy=4
        )
        == 120.0
    )
    # Congested heavy slots tighten to 60.0s (max_heavy=4 -> >=3, max_heavy=2 -> >=2)
    assert (
        pool_router.resolve_adaptive_sync_budget_s(
            120.0, task_type="research", model="4 Hydrogen", heavy_busy=3, max_heavy=4
        )
        == 60.0
    )
    assert (
        pool_router.resolve_adaptive_sync_budget_s(
            120.0, task_type="research", model="4 Hydrogen", heavy_busy=1, max_heavy=2
        )
        == 120.0
    )
    assert (
        pool_router.resolve_adaptive_sync_budget_s(
            120.0, task_type="research", model="4 Hydrogen", heavy_busy=2, max_heavy=2
        )
        == 60.0
    )
    # blind-audit on heavy model tightens to 60.0s even when heavy_busy == 0
    assert (
        pool_router.resolve_adaptive_sync_budget_s(
            120.0, task_type="blind-audit", model="4 Neon XHigh", heavy_busy=0, max_heavy=4
        )
        == 60.0
    )
    assert (
        pool_router.resolve_adaptive_sync_budget_s(
            120.0, task_type="blind-audit", model="4 Carbon", thinking="High", heavy_busy=0, max_heavy=4
        )
        == 60.0
    )

    # Wire check in mcp_server: Wave 9 default promotes heavy 4 Neon XHigh immediately, while AGY_BRIDGE_ALLOW_LONG_SYNC=1 honors 60s adaptive sync budget
    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(tmp_path / "broot"))
    monkeypatch.setenv("AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE", "1")
    monkeypatch.delenv("AGY_BRIDGE_MCP_SYNC_BUDGET_S", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_SYNC_BUDGET_S", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_ALLOW_LONG_SYNC", raising=False)

    wait_calls: List[Dict[str, Any]] = []

    def _fake_wait(job_id: str, timeout_s: float = 120.0, **_kw: Any) -> Dict[str, Any]:
        wait_calls.append({"job_id": job_id, "timeout_s": timeout_s})
        return {
            "ok": False,
            "timed_out": True,
            "job_id": job_id,
            "status": "running",
            "chat_url": "https://gemini.google.com/app/abc123",
        }

    with mock.patch.object(
        autopilot, "spawn_background_job", return_value={"dispatched": True, "job_id": "bg-x1-0"}
    ), mock.patch.object(autopilot, "wait_job", side_effect=_fake_wait):
        txt_w9, err_w9 = mcp_server._handle_run_tool(
            {"prompt": "Perform blind audit on router", "task_type": "blind-audit", "model": "4 Neon", "thinking": "XHigh"}
        )
    assert err_w9 is False and wait_calls == []
    assert json.loads(txt_w9)["status"] == "running_async"

    monkeypatch.setenv("AGY_BRIDGE_ALLOW_LONG_SYNC", "1")
    with mock.patch.object(
        autopilot, "spawn_background_job", return_value={"dispatched": True, "job_id": "bg-x1-1"}
    ), mock.patch.object(autopilot, "wait_job", side_effect=_fake_wait):
        txt, is_err = mcp_server._handle_run_tool(
            {
                "prompt": "Perform blind audit on router",
                "task_type": "blind-audit",
                "model": "4 Neon",
                "thinking": "XHigh",
            }
        )
    assert is_err is False
    assert len(wait_calls) == 1
    assert wait_calls[0]["timeout_s"] == 60.0
    payload = json.loads(txt)
    assert payload["status"] == "promoted_to_async"
    assert payload["job_id"] == "bg-x1-1"
    assert payload["chat_url"] == "https://gemini.google.com/app/abc123"

    # Explicit AGY_BRIDGE_SYNC_BUDGET_S override is preserved even for blind-audit on 4 Neon XHigh
    monkeypatch.setenv("AGY_BRIDGE_SYNC_BUDGET_S", "45")
    wait_calls.clear()
    with mock.patch.object(
        autopilot, "spawn_background_job", return_value={"dispatched": True, "job_id": "bg-x1-2"}
    ), mock.patch.object(autopilot, "wait_job", side_effect=_fake_wait):
        txt2, is_err2 = mcp_server._handle_run_tool(
            {
                "prompt": "Perform blind audit on router with override",
                "task_type": "blind-audit",
                "model": "4 Neon",
                "thinking": "XHigh",
            }
        )
    assert is_err2 is False
    assert wait_calls[0]["timeout_s"] == 45.0
    assert json.loads(txt2)["status"] == "promoted_to_async"
