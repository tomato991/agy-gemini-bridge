from __future__ import annotations

import hashlib
import http.server
import inspect
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "agy-gemini-bridge" / "scripts"
for _p in (str(REPO_ROOT), str(SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import _bridge_util
import autopilot
import bridge
import mcp_server
import pool_router


def test_a2_predispatch_composite_nonexistent_and_safety(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "mod.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")

    # 1. Composite research+mutation with existing file is unlocked as read-only scoped analysis
    p_comp = autopilot.evaluate_predispatch_plan(
        "Audit src/mod.py and fix the bug",
        tier="heavy_explicit",
        cwd=str(repo),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_comp["dispatch"] is True
    assert p_comp["tier"] == "heavy_explicit"
    assert p_comp["files"] == ["src/mod.py"]
    assert p_comp["task_type"] in ("research", "architecture", "blind-audit")
    assert p_comp.get("read_only_scoped") is True
    assert "src/mod.py" in str(p_comp.get("prompt") or "")

    # 2. Composite research+mutation without files but with strong research/architecture intent is allowed
    p_res_mut = autopilot.evaluate_predispatch_plan(
        "Compare Raft vs Paxos consensus invariants and update our design notes",
        tier="research",
        cwd=str(repo),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_res_mut["dispatch"] is True
    assert p_res_mut["tier"] == "research"

    # 3. Existing source file + non-existent planned target filename filters to existing files (>=1)
    p_mixed = autopilot.evaluate_predispatch_plan(
        "Inspect src/mod.py and write new tests in tests/test_new_feature.py",
        tier="heavy_explicit",
        cwd=str(repo),
        local_llm_healthy=False,
        chrome_ready=True,
    )
    assert p_mixed["dispatch"] is True
    assert p_mixed["tier"] == "heavy_explicit"
    assert p_mixed["files"] == ["src/mod.py"]

    # 4. Pure local-only edit with zero existing files still rejected
    p_pure_mut = autopilot.evaluate_predispatch_plan(
        "Fix the bug in this function and commit",
        tier="everyday",
        cwd=str(repo),
        local_llm_healthy=True,
        chrome_ready=True,
    )
    assert p_pure_mut["dispatch"] is False
    assert p_pure_mut["reason"] == "mutation_intent"

    # 5. Inline secret still rejected
    p_sec = autopilot.evaluate_predispatch_plan(
        "Audit src/mod.py with key AIzaSyABCDEFGHIJKLMNOPQRSTUVWX",
        tier="heavy_explicit",
        cwd=str(repo),
        local_llm_healthy=True,
        chrome_ready=True,
    )
    assert p_sec["dispatch"] is False
    assert p_sec["reason"] == "possible_inline_secret"

    # 6. Bare session-referential prompt ("\u7ee7\u7eed") still rejected
    for bare in ("\u7ee7\u7eed", "continue", "\u540c\u610f\u5408\u5165"):
        p_ref = autopilot.evaluate_predispatch_plan(
            bare,
            tier="everyday",
            cwd=str(repo),
            local_llm_healthy=True,
            chrome_ready=True,
        )
        assert p_ref["dispatch"] is False

    # 7. Default chrome probe timeout raised to 0.05s
    sig = inspect.signature(autopilot.probe_existing_chrome_ready)
    assert sig.parameters["timeout_s"].default == 0.05


def test_b2_server_digest_file_hashes_and_per_file_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    broot = tmp_path / "bridge_root"
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    f_a = repo / "alpha.py"
    f_b = repo / "beta.py"
    f_a.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    f_b.write_text("def beta():\n    return 2\n", encoding="utf-8")
    sha_a = hashlib.sha256(f_a.read_bytes()).hexdigest()
    sha_b = hashlib.sha256(f_b.read_bytes()).hexdigest()

    monkeypatch.setenv("AGY_BRIDGE_ROOT", str(broot))
    ctx: Dict[str, Any] = {
        "cwd": str(repo),
        "env": {
            "AGY_BRIDGE_ROOT": str(broot),
            "ANTIGRAVITY_SOURCE_METADATA": json.dumps(
                {"conversationId": "w1", "rootConversationId": "coord-b2-parity"}
            ),
        },
    }

    fake_md = (
        "## alpha.py\n"
        "- `alpha()` returns 1; no side effects.\n\n"
        "## beta.py\n"
        "- `beta()` returns 2; pure helper.\n"
    )

    def _fake_cmd_run(_ns: Any) -> Dict[str, Any]:
        return {
            "status": "OK",
            "task_id": "t_b2_multi",
            "channel": "browser-harness",
            "selected_model": "4 Neon",
            "result_md": fake_md,
        }

    with mock.patch.object(bridge, "cmd_run", side_effect=_fake_cmd_run):
        res = mcp_server._handle_uds_op(
            "bridge_digest",
            {"files": ["alpha.py", "beta.py"], "project": str(repo), "per_file": True},
            ctx,
        )

    assert res["ok"] is True
    comp_key = pool_router.compute_digest_key({"alpha.py": sha_a, "beta.py": sha_b})
    comp_hit = pool_router.read_file_digest(comp_key, root=broot)
    assert comp_hit is not None
    assert comp_hit["meta"].get("file_hashes") == {"alpha.py": sha_a, "beta.py": sha_b}

    # Per-file digest keys hit directly
    key_a = pool_router.compute_digest_key({"alpha.py": sha_a})
    key_b = pool_router.compute_digest_key({"beta.py": sha_b})
    hit_a = pool_router.read_file_digest(key_a, root=broot)
    hit_b = pool_router.read_file_digest(key_b, root=broot)
    assert hit_a is not None and "alpha()" in hit_a["content"]
    assert hit_a["meta"].get("file_hashes") == {"alpha.py": sha_a}
    assert hit_b is not None and "beta()" in hit_b["content"]
    assert hit_b["meta"].get("file_hashes") == {"beta.py": sha_b}

    # swarm_digests index carries exact file_sha256 and per-file digest_rel_path
    r_hash = hashlib.sha256(b"coord-b2-parity").hexdigest()[:16]
    idx_data = json.loads((broot / "00_STATE" / "swarm_digests" / f"{r_hash}.json").read_text(encoding="utf-8"))
    assert idx_data["files"]["alpha.py"]["file_sha256"] == sha_a
    assert idx_data["files"]["alpha.py"]["digest_rel_path"] == f"04_SNAPSHOTS/digests/{key_a[:16]}.md"
    assert idx_data["files"]["beta.py"]["file_sha256"] == sha_b
    assert idx_data["files"]["beta.py"]["digest_rel_path"] == f"04_SNAPSHOTS/digests/{key_b[:16]}.md"


def test_e1_account_lease_inherits_parallel_tabs_and_honors_override(tmp_path: Path) -> None:
    bus = tmp_path / "bus"
    cfg_inherit = {"gemini_account_indices": [0], "max_parallel_tabs": 6, "max_heavy_tabs": 4}
    leases = []
    for i in range(6):
        ls = pool_router.acquire_web_account_lease(bus, is_heavy=(i < 4), cfg=cfg_inherit)
        assert ls is not None
        leases.append(ls)

    st = pool_router.get_account_pool_status(bus, cfg=cfg_inherit)
    assert st["active_leases"] == 6
    assert st["active_heavy_leases"] == 4
    # Before releasing, 7th lease hits capacity; with 1 account it still returns the account (soft-rank)
    # Verify explicit per_account_max_tabs=2 / per_account_max_heavy_tabs=1 routes to healthy account 1 after 2 leases
    for i, ls in enumerate(leases):
        pool_router.release_web_account_lease(bus, ls["account_url"], is_heavy=(i < 4), lease_id=ls["lease_id"])

    bus2 = tmp_path / "bus2"
    cfg_override = {
        "gemini_account_indices": [0, 1],
        "max_parallel_tabs": 6,
        "max_heavy_tabs": 4,
        "per_account_max_tabs": 2,
        "per_account_max_heavy_tabs": 1,
    }
    a0_l1 = pool_router.acquire_web_account_lease(bus2, is_heavy=True, cfg=cfg_override)
    assert a0_l1 is not None and a0_l1["account_index"] == 0
    # Account 0 reached per_account_max_heavy_tabs=1, so next heavy lease must prefer Account 1
    a1_l1 = pool_router.acquire_web_account_lease(bus2, is_heavy=True, cfg=cfg_override)
    assert a1_l1 is not None and a1_l1["account_index"] == 1

    norm = _bridge_util.load_guard_config_normalized(tmp_path / "missing_guard.json", env={})
    assert norm["max_parallel_tabs"] == 4
    assert norm["max_heavy_tabs"] == 2
    assert norm["launch_pace_seconds"] == 3.0
    assert norm["warm_tabs_max"] == 4
    assert norm["per_account_max_tabs"] == 4
    assert norm["per_account_max_heavy_tabs"] == 2
    assert norm["max_concurrent_bg_jobs"] == 12
    assert norm["m2_max_bg_web_tabs"] == 2
    assert norm["local_llm_health_ttl_s"] == 180
    assert norm["local_llm_short_qa_max_chars"] == 3500

    # Verify warm_tabs_max survives load_guard_config_normalized and clamps to [0, 12],
    # and default 4/2/3.0s/4 clamping behaves correctly.
    gpath = tmp_path / "custom_guard.json"
    gpath.write_text(
        json.dumps(
            {
                "warm_tabs_max": 6,
                "max_parallel_tabs": 99,
                "max_heavy_tabs": 99,
                "launch_pace_seconds": 99.0,
            }
        ),
        encoding="utf-8",
    )
    norm_hi = _bridge_util.load_guard_config_normalized(gpath, env={})
    assert norm_hi["warm_tabs_max"] == 6
    assert norm_hi["max_parallel_tabs"] == 12
    assert norm_hi["max_heavy_tabs"] == 12
    assert norm_hi["launch_pace_seconds"] == 10.0

    gpath.write_text(
        json.dumps(
            {
                "warm_tabs_max": 99,
                "max_parallel_tabs": 0,
                "max_heavy_tabs": 0,
                "launch_pace_seconds": -1.0,
            }
        ),
        encoding="utf-8",
    )
    norm_clamp_hi = _bridge_util.load_guard_config_normalized(gpath, env={})
    assert norm_clamp_hi["warm_tabs_max"] == 12
    assert norm_clamp_hi["max_parallel_tabs"] == 1
    assert norm_clamp_hi["max_heavy_tabs"] == 1
    assert norm_clamp_hi["launch_pace_seconds"] == 0.0

    gpath.write_text(json.dumps({"warm_tabs_max": -3}), encoding="utf-8")
    norm_zero = _bridge_util.load_guard_config_normalized(gpath, env={})
    assert norm_zero["warm_tabs_max"] == 0
    assert _bridge_util.load_guard_config_normalized(gpath, env={"AGY_BRIDGE_WARM_TABS_MAX": "5"})["warm_tabs_max"] == 5

    # Omitted-key fallback in pool_router.acquire_web_account_lease uses 4 tabs / 2 heavy tabs:
    # Account 0 holds 2 heavy leases (a=2, h=2 >= 2), Account 1 holds 3 light leases (a=3, h=0 < 2);
    # next heavy lease must prefer Account 1 because Account 0 hit omitted-key max_heavy=2.
    bus_def = tmp_path / "bus_def"
    def_cfg = {"gemini_account_indices": [0, 1]}
    l0 = pool_router.acquire_web_account_lease(bus_def, is_heavy=True, cfg=def_cfg)
    assert l0 is not None and l0["account_index"] == 0
    for _ in range(3):
        al = pool_router.acquire_web_account_lease(bus_def, is_heavy=False, cfg=def_cfg, exclude_urls=[l0["account_url"]])
        assert al is not None and al["account_index"] == 1
    l0_second = pool_router.acquire_web_account_lease(bus_def, is_heavy=True, cfg=def_cfg, exclude_urls=[al["account_url"]])
    assert l0_second is not None and l0_second["account_index"] == 0
    nxt = pool_router.acquire_web_account_lease(bus_def, is_heavy=True, cfg=def_cfg)
    assert nxt is not None and nxt["account_index"] == 1


def test_e2_local_llm_ttl_background_refresh_and_small_file_eligibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert pool_router.DEFAULT_LOCAL_HEALTH_TTL_S == 180.0
    assert pool_router.DEFAULT_LOCAL_SHORT_QA_MAX_CHARS == 3500

    # 1. autopilot.read_local_llm_health_cached respects 180s TTL (100s-old cache stays healthy)
    hfile = tmp_path / "local_llm_health.json"
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(hfile))
    now = time.time()
    hfile.write_text(
        json.dumps(
            {
                "healthy": True,
                "llm_url": pool_router.DEFAULT_LOCAL_LLM_URL,
                "checked_at": now - 100.0,
                "expires_at": now + 80.0,
                "ttl_s": 180.0,
                "reason": "ok",
                "models": [pool_router.DEFAULT_LOCAL_LLM_MODEL],
            }
        ),
        encoding="utf-8",
    )
    ok_100, info_100 = autopilot.read_local_llm_health_cached(cfg={"local_llm_url": pool_router.DEFAULT_LOCAL_LLM_URL})
    assert ok_100 is True
    assert info_100["cached"] is True

    # 2. Hot-MCP background refresh kicks off asynchronously when cache is >150s stale and updates health file
    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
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
    try:
        cfg_dir = tmp_path / "home" / ".config" / "agy-gemini-bridge"
        cfg_dir.mkdir(parents=True)
        local_url = f"http://127.0.0.1:{port}/v1/chat/completions"
        (cfg_dir / "guard.json").write_text(
            json.dumps({"local_llm_auto": True, "local_llm_url": local_url}),
            encoding="utf-8",
        )
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        # Write 160s-stale unhealthy cache
        hfile.write_text(
            json.dumps(
                {
                    "healthy": False,
                    "llm_url": local_url,
                    "checked_at": time.time() - 160.0,
                    "expires_at": time.time() + 20.0,
                    "ttl_s": 180.0,
                    "reason": "old_stale",
                    "models": [],
                }
            ),
            encoding="utf-8",
        )
        t0 = time.monotonic()
        rep = mcp_server.handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "usage", "arguments": {"format": "json"}}}
        )
        assert rep is not None
        assert (time.monotonic() - t0) < 0.5  # Non-blocking MCP response

        deadline = time.monotonic() + 2.0
        refreshed = {}
        while time.monotonic() < deadline:
            refreshed = json.loads(hfile.read_text(encoding="utf-8"))
            if refreshed.get("healthy") is True and refreshed.get("reason") == "ok":
                break
            time.sleep(0.02)
        assert refreshed.get("healthy") is True
        assert refreshed.get("ttl_s") == 180.0
    finally:
        srv.shutdown()
        srv.server_close()

    # 3. is_local_llm_eligible: small <=8KiB text files, >8KiB/multi/binary rejection, 3500 research limit, auto=False
    small_py = tmp_path / "small.py"
    small_py.write_text("def hi():\n    return 'ok'\n", encoding="utf-8")
    big_py = tmp_path / "big.py"
    big_py.write_text("x" * 8193, encoding="utf-8")
    bin_png = tmp_path / "img.png"
    bin_png.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")

    for tt in ("digest", "log-compress", "commit-msg", "summarize"):
        ok_sf, r_sf = pool_router.is_local_llm_eligible("Summarize", task_type=tt, files=[str(small_py)])
        assert ok_sf is True, (tt, r_sf)

    ok_big, _ = pool_router.is_local_llm_eligible("Summarize", task_type="digest", files=[str(big_py)])
    assert ok_big is False

    ok_multi, _ = pool_router.is_local_llm_eligible("Summarize", task_type="digest", files=[str(small_py), str(small_py)])
    assert ok_multi is False

    ok_bin, r_bin = pool_router.is_local_llm_eligible("Summarize", task_type="digest", files=[str(bin_png)])
    assert ok_bin is False and r_bin == "binary_file"

    ok_att, _ = pool_router.is_local_llm_eligible("Summarize", task_type="digest", files=[str(small_py)], total_attachment_bytes=128)
    assert ok_att is False

    ok_3500, _ = pool_router.is_local_llm_eligible("x" * 3500, task_type="research")
    assert ok_3500 is True
    ok_3501, _ = pool_router.is_local_llm_eligible("x" * 3501, task_type="research")
    assert ok_3501 is False

    ok_off_sf, _ = pool_router.is_local_llm_eligible(
        "Summarize", task_type="digest", files=[str(small_py)], cfg={"local_llm_auto": False}
    )
    assert ok_off_sf is False
    ok_off_qa, _ = pool_router.is_local_llm_eligible(
        "What is HTTP 429?", task_type="research", cfg={"local_llm_auto": False}
    )
    assert ok_off_qa is False
