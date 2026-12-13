#!/usr/bin/env python3
"""Focused behavioral tests for P0 Guard Utilization (A1, B1, B2-guard, B3, A2-guard, E2-guard, D1)."""
from __future__ import annotations

import hashlib
import http.server
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import time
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
import autopilot  # noqa: E402
import pool_router  # noqa: E402


@pytest.fixture
def guard_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Isolated HOME, cache, telemetry, bridge_root, and non-/tmp workspace."""
    home = tmp_path / "home"
    tdir = tmp_path / "telemetry"
    broot = tmp_path / "bridge_work"
    cdir = tmp_path / "cache"
    non_tmp_base = Path("/dev/shm") if (Path("/dev/shm").is_dir() and os.access("/dev/shm", os.W_OK)) else Path("/var/tmp")
    repo = Path(tempfile.mkdtemp(prefix="agy_p0_guard_repo_", dir=str(non_tmp_base)))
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
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cdir / "local_llm_health.json"))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setenv("AGY_BRIDGE_AUTO_WARM", "0")
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    monkeypatch.setenv("AGY_MCP_ACTIVE_EPOCH_FILE", str(tmp_path / "no_epoch.json"))
    monkeypatch.setenv("AGY_GUARD_COALESCE_WINDOW_S", "0")
    monkeypatch.delenv("ANTIGRAVITY_SOURCE_METADATA", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("AGY_BRIDGE_IN_PROGRESS_TTL_S", raising=False)
    try:
        yield {"home": home, "telemetry": tdir, "bridge_root": broot, "cache": cdir, "repo": repo, "tmp": tmp_path}
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def _write_py(path: Path, lines: int, *, line_pad: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pad = (" # " + ("x" * line_pad)) if line_pad > 0 else ""
    body = [f"def fn_{i}():{pad}" if i % 40 == 1 else f"    v_{i} = {i}{pad}" for i in range(1, lines + 1)]
    path.write_text("\n".join(body) + "\n", encoding="utf-8")
    return path


def _read_funnel(tdir: Path) -> List[Dict[str, Any]]:
    fp = tdir / "guard_funnel.jsonl"
    if not fp.is_file():
        return []
    return [json.loads(ln) for ln in fp.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _session_state(cdir: Path, plat: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    sp = cdir / "sessions" / agy_guard._session_key_filename(plat, payload)
    return json.loads(sp.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# A1: Tightened Read Budget + Light Edit Preservation + In-Progress Accounting
# ---------------------------------------------------------------------------


def test_a1_tightened_thresholds_light_edit_exempt_and_in_progress_accounting(guard_env: Dict[str, Path]) -> None:
    assert agy_guard.WIDE_READ_THRESHOLD == 150
    assert agy_guard.LARGE_FILE_COUNT_LIMIT == 2
    assert agy_guard.CUM_LINES_SOFT_LIMIT == 600
    assert agy_guard.CUM_LINES_HARD_LIMIT == 900
    assert agy_guard.CUM_BYTES_SOFT_LIMIT == 30 * 1024
    assert agy_guard.CUM_BYTES_HARD_LIMIT == 45 * 1024
    assert agy_guard.PER_FILE_SLICE_PROMOTE_LINES == 180

    repo, home, cdir = guard_env["repo"], guard_env["home"], guard_env["cache"]
    opts = agy_guard._load_guard_config_options()
    assert opts["cum_lines_soft"] == 600
    assert opts["cum_lines_hard"] == 900
    assert opts["cum_bytes_soft"] == 30 * 1024
    assert opts["cum_bytes_hard"] == 45 * 1024
    assert opts["per_file_slice_promote_lines"] == 180

    # Explicit guard.json override stays respected
    cfg_p = home / ".config" / "agy-gemini-bridge" / "guard.json"
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    cfg_p.write_text(json.dumps({"mode": "hybrid", "cum_lines_hard": 1400}), encoding="utf-8")
    assert agy_guard._load_guard_config_options()["cum_lines_hard"] == 1400
    cfg_p.unlink()

    # Light-edit anchor exemption preserved even under high read pressure
    light = agy_guard.classify_prompt_intent(
        "Fix the typo on line 12 of agy_guard.py",
        session_ctx={"cum_read_lines": 850, "cum_read_bytes": 40000, "large_files_count": 1, "repo_planning_active": True},
    )
    assert light["would_nudge"] is False

    # Wide >150 slice recommends exploration on #2 after promotion.
    f1 = _write_py(repo / "a1_f1.py", 350)
    f2 = _write_py(repo / "a1_f2.py", 350)
    conv_w = {"conversationId": "conv-a1-wide", "cwd": str(repo)}
    assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_w, "toolCall": {"id": "w1", "name": "read_file", "args": {"Path": str(f1), "StartLine": 1, "EndLine": 150}}})["decision"] == "allow"
    assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_w, "toolCall": {"id": "w2", "name": "read_file", "args": {"Path": str(f1), "StartLine": 151, "EndLine": 250}}})["decision"] == "allow"
    third = agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_w, "toolCall": {"id": "w3", "name": "read_file", "args": {"Path": str(f2), "StartLine": 1, "EndLine": 151}}})
    assert third["decision"] == "allow" and "quick_outline" in json.dumps(third)

    # bridge_status == "in_progress": completed reads MUST still account into cum_read_lines / cum_read_bytes
    conv_ip = {"conversationId": "conv-a1-ip", "cwd": str(repo)}
    b1 = _write_py(repo / "ip_1.py", 320, line_pad=60)
    b2 = _write_py(repo / "ip_2.py", 320, line_pad=60)
    b3 = _write_py(repo / "ip_3.py", 320, line_pad=60)
    b4 = _write_py(repo / "ip_4.py", 120)
    agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            **conv_ip,
            "toolCall": {"id": "ip-start", "name": "mcp_agy-gemini-bridge_bridge_run", "args": {"background": True, "prompt": "Audit"}},
            "tool_response": {"text": json.dumps({"ok": True, "status": "running", "job": {"status": "running"}})},
        },
    )
    for idx, fp in enumerate((b1, b2, b3)):
        tid = f"ip-r{idx}"
        assert agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_ip, "toolCall": {"id": tid, "name": "read_file", "args": {"Path": str(fp)}}})["decision"] == "allow"
        agy_guard.evaluate_hook("agy", "PostToolUse", {**conv_ip, "toolCall": {"id": tid, "name": "read_file", "args": {"Path": str(fp)}}})
        # Duplicate PostToolUse with same tid must not double-count
        agy_guard.evaluate_hook("agy", "PostToolUse", {**conv_ip, "toolCall": {"id": tid, "name": "read_file", "args": {"Path": str(fp)}}})
    # Failed PostToolUse read must NOT be accounted
    agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {**conv_ip, "toolCall": {"id": "ip-r-err", "name": "read_file", "args": {"Path": str(b4)}}, "tool_response": {"isError": True}},
    )
    st = _session_state(cdir, "agy", conv_ip)
    assert st["cum_read_lines"] == 960
    assert st["cum_read_bytes"] > 45 * 1024

    # When bridge_run errors (reset to idle), accumulated lines/bytes still generate a routing hint
    agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            **conv_ip,
            "toolCall": {"id": "ip-end-err", "name": "mcp_agy-gemini-bridge_bridge_run", "args": {"background": True, "prompt": "Audit"}},
            "tool_response": {"isError": True, "text": '{"ok": false, "status": "error"}'},
        },
    )
    hint_after = agy_guard.evaluate_hook("agy", "PreToolUse", {**conv_ip, "toolCall": {"id": "ip-next", "name": "read_file", "args": {"Path": str(b4)}}})
    assert hint_after["decision"] == "allow"
    assert "Cumulative context budget" in json.dumps(hint_after)


# ---------------------------------------------------------------------------
# B1: M3 Subagent Depth Detection When rootConversationId Is Omitted
# ---------------------------------------------------------------------------


def test_b1_subagent_depth_detection_and_root_stay_root(guard_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, tdir = guard_env["repo"], guard_env["telemetry"]

    # 1) Missing rootConversationId in payload, pcid != meta.conversationId -> child!
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": "root-parent-1", "rootConversationId": "root-parent-1"}))
    rcid, ccid, is_child, pcid = agy_guard._resolve_caller_depth({"conversationId": "subagent-child-1"})
    assert is_child is True
    assert rcid == "root-parent-1"
    assert ccid == "subagent-child-1"
    assert pcid == "subagent-child-1"

    f1 = _write_py(repo / "m3_b1_1.py", 320)
    f2 = _write_py(repo / "m3_b1_2.py", 320)
    assert agy_guard.evaluate_hook("agy", "PreToolUse", {"cwd": str(repo), "conversationId": "subagent-child-1", "tool_use_id": "m3-1", "tool_name": "read_file", "tool_input": {"AbsolutePath": str(f1)}})["decision"] == "allow"
    d2 = agy_guard.evaluate_hook("agy", "PreToolUse", {"cwd": str(repo), "conversationId": "subagent-child-1", "tool_use_id": "m3-2", "tool_name": "read_file", "tool_input": {"AbsolutePath": str(f2)}})
    assert d2["decision"] == "allow" and "read_slices" in json.dumps(d2)
    assert any(ev.get("event") == "read_route_hint" and ev.get("subagent") for ev in _read_funnel(tdir))

    # 2) parentConversationId / subagent / agentType / session_map parent markers -> child!
    monkeypatch.delenv("ANTIGRAVITY_SOURCE_METADATA", raising=False)
    assert agy_guard._resolve_caller_depth({"conversationId": "c-par", "parentConversationId": "p-root"})[2] is True
    assert agy_guard._resolve_caller_depth({"conversationId": "c-sub", "subagent": True})[2] is True
    assert agy_guard._resolve_caller_depth({"conversationId": "c-atype", "agentType": "research"})[2] is True

    smap_dir = guard_env["cache"] / "session_map"
    smap_dir.mkdir(parents=True, exist_ok=True)
    (smap_dir / "99999_12345.json").write_text(json.dumps({"conversation_id": "c-smap", "parent_conversation_id": "root-smap"}), encoding="utf-8")
    assert agy_guard._resolve_caller_depth({"conversationId": "c-smap"})[2] is True

    # 3) Root / main sessions stay strictly is_child=False
    assert agy_guard._resolve_caller_depth({"conversationId": "main-only"})[2] is False
    assert agy_guard._resolve_caller_depth({"conversationId": "main-type", "agentType": "main"})[2] is False
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": "root-same", "rootConversationId": "root-same"}))
    assert agy_guard._resolve_caller_depth({"conversationId": "root-same"})[2] is False
    assert agy_guard._resolve_caller_depth({"conversationId": "root-same", "rootConversationId": "root-same"})[2] is False


# ---------------------------------------------------------------------------
# B2-guard: M2 Digest Cache Lookup (Single-File + swarm_digests + Strict SHA) + UDS + invoke_subagent
# ---------------------------------------------------------------------------


def test_b2_digest_cache_sha256_lookup_uds_per_file_and_invoke_subagent(guard_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    broot, repo, tdir = guard_env["bridge_root"], guard_env["repo"], guard_env["telemetry"]
    cid = "coord-b2-guard"
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": cid, "rootConversationId": cid}))

    src = _write_py(repo / "pkg" / "router_mod.py", 280)
    sha = hashlib.sha256(src.read_bytes()).hexdigest()

    # 0) Single-file key hit (04_SNAPSHOTS/digests/<sha256_16>.md)
    ddir = broot / "04_SNAPSHOTS" / "digests"
    ddir.mkdir(parents=True, exist_ok=True)
    sf_key = pool_router.compute_digest_key({"pkg/router_mod.py": sha})
    sf_dp = f"04_SNAPSHOTS/digests/{sf_key[:16]}.md"
    (broot / sf_dp).write_text("# Result: single\nInvariant: single-file key hit\n", encoding="utf-8")
    dp_sf, summ_sf = agy_guard._read_cached_digest_summary(broot, "pkg/router_mod.py", sha, root_cid=cid)
    assert dp_sf == sf_dp and "Invariant: single-file key hit" in summ_sf
    (broot / sf_dp).unlink()

    # 1) swarm_digests index with mismatched (stale) sha256 MUST be rejected
    composite_dp = "04_SNAPSHOTS/digests/comp000011112222.md"
    (broot / composite_dp).write_text("# Result: composite\nInvariant: stale composite digest\n", encoding="utf-8")
    sdir = broot / "00_STATE" / "swarm_digests"
    sdir.mkdir(parents=True, exist_ok=True)
    rhash = hashlib.sha256(cid.encode("utf-8")).hexdigest()[:16]
    (sdir / f"{rhash}.json").write_text(json.dumps({"version": 1, "root_cid": cid, "files": {"pkg/router_mod.py": {"digest_rel_path": composite_dp, "file_sha256": "0" * 64}}}), encoding="utf-8")
    assert agy_guard._read_cached_digest_summary(broot, "pkg/router_mod.py", sha, root_cid=cid) == (None, "")

    # 2) Matching sha256 in swarm_digests hits; also .meta.json file_hashes fallback hits when entry lacks file_sha256
    (sdir / f"{rhash}.json").write_text(json.dumps({"version": 1, "root_cid": cid, "files": {"pkg/router_mod.py": {"digest_rel_path": composite_dp, "file_sha256": sha}}}), encoding="utf-8")
    dp_hit, summ_hit = agy_guard._read_cached_digest_summary(broot, "pkg/router_mod.py", sha, root_cid=cid)
    assert dp_hit == composite_dp
    assert "Invariant: stale composite digest" in summ_hit

    # .meta.json verification path
    (sdir / f"{rhash}.json").write_text(json.dumps({"version": 1, "root_cid": cid, "files": {"pkg/router_mod.py": {"digest_rel_path": composite_dp}}}), encoding="utf-8")
    assert agy_guard._read_cached_digest_summary(broot, "pkg/router_mod.py", sha, root_cid=cid) == (None, "")
    (ddir / "comp000011112222.meta.json").write_text(json.dumps({"file_hashes": {"pkg/router_mod.py": sha}}), encoding="utf-8")
    dp_meta, _ = agy_guard._read_cached_digest_summary(broot, "pkg/router_mod.py", sha, root_cid=cid)
    assert dp_meta == composite_dp

    # 3) A real workspace must not consume a legacy pointer, even with the same SHA.
    workspace_hash = pool_router.digest_workspace_hash(repo)
    assert agy_guard._read_cached_digest_summary(
        broot, "pkg/router_mod.py", sha, root_cid=cid, workspace_hash=workspace_hash) == (None, "")
    assert pool_router.write_file_digest(sf_key, "Invariant: scoped digest", root=broot,
                                         file_sha256=sha, workspace_hash=workspace_hash)
    sub_res = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "cwd": str(repo),
            "conversationId": cid,
            "rootConversationId": cid,
            "tool_use_id": "b2-sub-1",
            "tool_name": "invoke_subagent",
            "tool_input": {"TypeName": "general", "Model": "gemini-4-hydrogen-high", "Prompt": "Refactor pkg/router_mod.py safely"},
        },
    )
    assert "VERIFIED FILE MAP" in sub_res["overwrite"]["Prompt"]
    assert "Digest: Invariant: scoped digest" in sub_res["overwrite"]["Prompt"]
    assert "stale composite digest" not in sub_res["overwrite"]["Prompt"]
    assert any(ev.get("event") == "swarm_digest_inlined" and ev.get("tier") == "cached" for ev in _read_funnel(tdir))

    flash_res = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {
            "cwd": str(repo),
            "conversationId": cid,
            "rootConversationId": cid,
            "tool_use_id": "b2-sub-flash",
            "tool_name": "invoke_subagent",
            "tool_input": {"TypeName": "general", "Model": "flash", "Prompt": "Refactor pkg/router_mod.py safely"},
        },
    )
    assert "overwrite" not in flash_res

    # 4) _fire_and_forget_uds_digest dispatches per-file frames up to m2_max_bg_web_tabs
    sock_path = guard_env["tmp"] / "m2_uds.sock"
    ep_path = guard_env["tmp"] / "active_epoch.json"
    ep_path.write_text(json.dumps({"sock_path": str(sock_path)}), encoding="utf-8")
    monkeypatch.setenv("AGY_MCP_ACTIVE_EPOCH_FILE", str(ep_path))
    received: List[Dict[str, Any]] = []
    srv_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv_sock.bind(str(sock_path))
    srv_sock.listen(8)
    srv_sock.settimeout(2.0)

    def _accept_n() -> None:
        for _ in range(2):
            conn, _ = srv_sock.accept()
            with conn:
                if (frm := _bridge_util.uds_read_frame(conn)) is not None:
                    received.append(frm)

    th = threading.Thread(target=_accept_n, daemon=True)
    th.start()
    try:
        missed = [("a.py", "1" * 64), ("b.py", "2" * 64), ("c.py", "3" * 64)]
        assert agy_guard._fire_and_forget_uds_digest(str(repo), missed, {"conversationId": cid}, max_tabs=2) is True
        th.join(timeout=2.0)
    finally:
        srv_sock.close()

    assert len(received) == 2
    assert [r["params"]["files"] for r in received] == [["a.py"], ["b.py"]]
    assert all(r["params"].get("per_file") is True for r in received)


# ---------------------------------------------------------------------------
# B3: Expanded Read-Only Roles + Error Does NOT Prime M1 + Default Budget=2
# ---------------------------------------------------------------------------


def test_b3_expanded_roles_and_error_does_not_prime_m1(guard_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, cdir, home = guard_env["repo"], guard_env["cache"], guard_env["home"]
    cid = "coord-b3"
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": cid, "rootConversationId": cid}))

    for role in ("explorer-1", "researcher-core", "analyzer_api", "scout", "investigator-net"):
        res = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"cwd": str(repo), "conversationId": cid, "rootConversationId": cid, "tool_use_id": f"r-{role}", "tool_name": "swarm", "tool_input": {"action": "add", "name": role, "brief": "Inspect foo.py"}},
        )
        assert res["decision"] == "deny", role
        # workspace="share" write author remains exempt
        ws_ok = agy_guard.evaluate_hook(
            "agy",
            "PreToolUse",
            {"cwd": str(repo), "conversationId": cid, "rootConversationId": cid, "tool_use_id": f"w-{role}", "tool_name": "swarm", "tool_input": {"action": "add", "name": role, "brief": "Inspect foo.py", "workspace": "share"}},
        )
        assert ws_ok["decision"] == "allow", role

    # [local-exec] escape hatch works
    esc = agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {"cwd": str(repo), "conversationId": cid, "rootConversationId": cid, "tool_use_id": "esc-1", "tool_name": "swarm", "tool_input": {"action": "add", "name": "scout-1", "brief": "Inspect foo.py [local-exec]"}},
    )
    assert esc["decision"] == "allow"

    # Errored bridge_run clears bridge_status="idle", records False, and does NOT prime M1
    cid_err = "coord-b3-err"
    monkeypatch.setenv("ANTIGRAVITY_SOURCE_METADATA", json.dumps({"conversationId": cid_err, "rootConversationId": cid_err}))
    agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            "cwd": str(repo),
            "conversationId": cid_err,
            "rootConversationId": cid_err,
            "tool_use_id": "br-err-1",
            "tool_name": "mcp_agy-gemini-bridge_bridge_run",
            "tool_input": {"project": str(repo), "prompt": "Audit"},
            "tool_response": {"isError": True, "text": '{"ok": false, "status": "error"}'},
        },
    )
    st_err = _session_state(cdir, "agy", {"cwd": str(repo), "conversationId": cid_err})
    assert st_err["bridge_status"] == "idle"
    assert st_err["m1_primed_at"] is None
    assert st_err["m1_primed_budget"] == 0
    assert st_err["m1_recent_bridge_outcomes"] == [False]
    assert agy_guard.evaluate_hook(
        "agy",
        "PreToolUse",
        {"cwd": str(repo), "conversationId": cid_err, "rootConversationId": cid_err, "tool_use_id": "sp-after-err", "tool_name": "swarm", "tool_input": {"action": "add", "name": "explorer-2", "brief": "Inspect foo.py"}},
    )["decision"] == "deny"

    # Successful bridge_run grants default budget=2; explicit guard.json override preserved
    agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            "cwd": str(repo),
            "conversationId": cid_err,
            "rootConversationId": cid_err,
            "tool_use_id": "br-ok-1",
            "tool_name": "mcp_agy-gemini-bridge_bridge_run",
            "tool_input": {"project": str(repo), "prompt": "Audit"},
            "tool_response": {"isError": False, "text": '{"ok": true, "status": "done"}'},
        },
    )
    assert _session_state(cdir, "agy", {"cwd": str(repo), "conversationId": cid_err})["m1_primed_budget"] == 2

    cfg_p = home / ".config" / "agy-gemini-bridge" / "guard.json"
    cfg_p.parent.mkdir(parents=True, exist_ok=True)
    cfg_p.write_text(json.dumps({"mode": "hybrid", "m1_spawns_per_bridge": 3}), encoding="utf-8")
    agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            "cwd": str(repo),
            "conversationId": cid_err,
            "rootConversationId": cid_err,
            "tool_use_id": "br-ok-2",
            "tool_name": "mcp_agy-gemini-bridge_bridge_run",
            "tool_input": {"project": str(repo), "prompt": "Audit"},
            "tool_response": {"isError": False, "text": '{"ok": true, "status": "done"}'},
        },
    )
    assert _session_state(cdir, "agy", {"cwd": str(repo), "conversationId": cid_err})["m1_primed_budget"] == 3


# ---------------------------------------------------------------------------
# A2-guard & E2-guard: Chrome Probe 0.05s + SessionStart 4B Health Refresh
# ---------------------------------------------------------------------------


def test_a2_chrome_probe_timeout_and_e2_session_start_health_refresh(guard_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, home = guard_env["repo"], guard_env["home"]
    health_p = Path(os.environ["AGY_BRIDGE_LOCAL_HEALTH_CACHE"])

    # A2-guard: _try_bg_predispatch passes timeout_s=0.05 to probe_existing_chrome_ready
    seen_timeouts: List[float] = []
    monkeypatch.setattr(autopilot, "probe_existing_chrome_ready", lambda timeout_s=0.05, cfg=None: (seen_timeouts.append(timeout_s) or False, {}))
    monkeypatch.setattr(autopilot, "evaluate_predispatch_plan", lambda *a, **kw: {"dispatch": False, "reason": "existing_chrome_not_ready"})
    agy_guard._try_bg_predispatch(
        {"autopilot": True, "background_dispatch": True, "browser_policy": "existing-first", "existing_attached_bg_dispatch": True, "local_llm_auto": False},
        "hybrid",
        {"tier": "everyday"},
        "Compare two models",
        {"cwd": str(repo)},
        "4 Hydrogen",
        "High",
        False,
    )
    assert seen_timeouts == [0.05]

    # E2-guard: SessionStart refreshes missing/expired local_llm_health.json atomically with ttl_s=180.0
    class _ModelsHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"data": [{"id": "Qwen3.5-4B-Test"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        llm_url = f"http://127.0.0.1:{srv.server_port}/v1/chat/completions"
        cfg_p = home / ".config" / "agy-gemini-bridge" / "guard.json"
        cfg_p.parent.mkdir(parents=True, exist_ok=True)
        cfg_p.write_text(json.dumps({"mode": "hybrid", "autopilot": True, "local_llm_auto": True, "local_llm_url": llm_url}), encoding="utf-8")

        assert not health_p.exists()
        agy_guard.evaluate_hook("agy", "SessionStart", {"conversationId": "e2-s1", "cwd": str(repo)})
        assert health_p.is_file()
        assert stat.S_IMODE(health_p.stat().st_mode) == 0o600
        rec = json.loads(health_p.read_text(encoding="utf-8"))
        assert rec["healthy"] is True
        assert rec["ttl_s"] == 180.0
        assert "Qwen3.5-4B-Test" in rec["models"]

        # Expired file gets refreshed too
        rec["checked_at"] = time.time() - 500.0
        rec["expires_at"] = time.time() - 320.0
        rec["healthy"] = False
        health_p.write_text(json.dumps(rec), encoding="utf-8")
        agy_guard.evaluate_hook("agy", "SessionStart", {"conversationId": "e2-s2", "cwd": str(repo)})
        rec2 = json.loads(health_p.read_text(encoding="utf-8"))
        assert rec2["healthy"] is True
        assert rec2["expires_at"] > time.time() + 100.0

        # PreToolUse stays zero-socket even if health cache is deleted
        health_p.unlink()
        small_f = _write_py(repo / "e2_small.py", 40)
        assert agy_guard.evaluate_hook("agy", "PreToolUse", {"cwd": str(repo), "conversationId": "e2-s3", "tool_use_id": "e2-r", "tool_name": "read_file", "tool_input": {"AbsolutePath": str(small_f)}})["decision"] == "allow"
        assert not health_p.exists()
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# D1: Keep (decision_id=...) on PreInvocation + Deduplicate Repetitive PostToolUse/Drift Churn
# ---------------------------------------------------------------------------


def test_d1_keep_decision_id_and_dedup_post_nudge_and_drift_hint(guard_env: Dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo = guard_env["repo"]
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "advisory")

    # 1) PreInvocation keeps (decision_id=...)
    pre_res = agy_guard.evaluate_hook(
        "agy",
        "PreInvocation",
        {"conversationId": "d1-dec", "cwd": str(repo), "lastUserInput": "Perform a comprehensive architecture audit across this codebase"},
    )
    nudge_msg = pre_res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "(decision_id=" in nudge_msg

    # 2) Advisory carryover nudges set budget_soft_nudged & deliver via PreInvocation (PostToolUse returns {})
    files = [_write_py(repo / f"d1_{i}.py", 320) for i in range(4)]
    conv = {"conversationId": "d1-post", "cwd": str(repo)}
    for idx, fp in enumerate(files):
        tid = f"d1-t{idx}"
        agy_guard.evaluate_hook("agy", "PreToolUse", {**conv, "toolCall": {"id": tid, "name": "read_file", "args": {"Path": str(fp)}}})
        post = agy_guard.evaluate_hook("agy", "PostToolUse", {**conv, "toolCall": {"id": tid, "name": "read_file", "args": {"Path": str(fp)}}})
        assert post == {}
    pre_carry = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv, "lastUserInput": "status"})
    assert "injectSteps" in pre_carry
    assert "(decision_id=" in pre_carry["injectSteps"][0]["systemMessage"]["systemMessage"]

    # 3) REMINDER_DRIFT_HINT emits once on turn 7 in episode 1, suppressed on turn 13 in same episode
    conv_d = {"conversationId": "d1-drift", "cwd": str(repo)}
    drift_turns = []
    for t in range(1, 15):
        r = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv_d, "lastUserInput": f"Check line {t} status"})
        if agy_guard.REMINDER_DRIFT_HINT in json.dumps(r):
            drift_turns.append(t)
    assert drift_turns == [7]

    # After episode reset (bridge collect), drift hint can fire again after >=6 more turns in new episode
    agy_guard.evaluate_hook(
        "agy",
        "PostToolUse",
        {
            **conv_d,
            "toolCall": {"id": "d1-col", "name": "mcp_agy-gemini-bridge_bridge_run", "args": {"project": str(repo), "prompt": "Audit"}},
            "tool_response": {"isError": False, "text": '{"ok": true, "status": "done"}'},
        },
    )
    drift_ep2 = []
    for t in range(15, 22):
        r = agy_guard.evaluate_hook("agy", "PreInvocation", {**conv_d, "lastUserInput": f"Check line {t} status"})
        if agy_guard.REMINDER_DRIFT_HINT in json.dumps(r):
            drift_ep2.append(t)
    assert drift_ep2 == [15]
