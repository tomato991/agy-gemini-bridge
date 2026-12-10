"""Wave 11 W11-3 local 4B triage-only scoping and Web circuit-breaker outage fallback tests."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pool_router


def test_w11_3_local_4b_triage_only_blocks_code_files_and_allows_log_triage(tmp_path):
    f = tmp_path / "mod.py"
    f.write_text("def foo():\n    return 1\n", encoding="utf-8")
    cfg = {"local_llm_auto": True, "local_4b_triage_only": True, "local_llm_max_chars": 6000}

    ok_log, rsn_log = pool_router.is_local_llm_eligible("FAILED test_x\nAssertionError", task_type="log-compress", cfg=cfg)
    assert ok_log is True
    assert rsn_log == "local_4b_triage:log-compress"

    ok_triage, rsn_tr = pool_router.is_local_llm_eligible("Extract key error lines", task_type="triage", cfg=cfg)
    assert ok_triage is True
    assert rsn_tr == "local_4b_triage:triage"

    ok_file, rsn_file = pool_router.is_local_llm_eligible("Summarize code", task_type="digest", files=[str(f)], cfg=cfg)
    assert ok_file is False
    assert rsn_file == "local_4b_triage_only_rejects_code_files"

    ok_res, rsn_res = pool_router.is_local_llm_eligible("General research question", task_type="research", cfg=cfg)
    assert ok_res is False
    assert rsn_res == "local_4b_triage_only_task:research"


def test_w11_3_web_circuit_breaker_open_routes_short_request_to_local_4b(monkeypatch, tmp_path):
    b_root = tmp_path / "bw"
    sdir = b_root / "00_STATE"
    sdir.mkdir(parents=True)
    (sdir / "web_circuit_breaker.json").write_text(
        json.dumps({"open_until_ts": time.time() + 120.0, "reason": "chrome_network_error"}),
        encoding="utf-8",
    )
    assert pool_router.is_web_circuit_breaker_open_fast(b_root) is True

    monkeypatch.setattr(pool_router, "probe_local_llm_with_fallbacks", lambda *a, **kw: (True, "ok"))
    monkeypatch.setattr(pool_router, "check_http_api_available", lambda *a, **kw: (False, {}))
    plan = pool_router.select_execution_plan(
        prompt="Short status question during proxy outage",
        task_type="research",
        mode="auto",
        bridge_root=b_root,
        cfg={"local_llm_auto": True, "local_4b_triage_only": True, "local_llm_max_chars": 6000},
        allow_live_probe=False,
    )
    assert plan.primary.pool == "local-llm"
    assert plan.reason == "auto_local_llm:web_breaker_fallback"
