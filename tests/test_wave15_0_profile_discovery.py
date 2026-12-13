"""Wave 15 host alignment, cold MCP discovery and producer/read correlation."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import _bridge_util
import autopilot
import dx_ops
import guard_ops
import pool_router as router
import swarm_sidecar as sidecar


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith(("AGY_", "ANTIGRAVITY_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(tmp_path / "bus"))


def test_host_profile_validates_models_preserves_overrides_and_linux_defaults():
    seen = []

    def models(url):
        seen.append(url)
        return ["embed-v1", "local-chat"]

    probes = dict(port_probe=lambda p: p == 9999, models_probe=models, ego_probe=lambda: True)
    mac = dx_ops.detect_host_capability_profile("Darwin", **probes)
    assert mac["preferred_browser"] == "ego-browser"
    assert mac["metrics_scope"] == "macos_alignment_only"
    assert mac["local_llm_url"] == router.OMLX_CHAT_URL
    assert mac["local_llm_model"] == "local-chat"
    assert mac["local_llm_fallback_urls"] == [router.DEFAULT_LOCAL_LLM_URL]
    linux = dx_ops.detect_host_capability_profile("linux", **probes)
    assert linux["browser_order"] == ["browser-harness", "cdp"]
    assert linux["local_llm_url"] == router.DEFAULT_LOCAL_LLM_URL
    assert not linux["macos_alignment_only"]
    cfg = {"local_llm_url": router.DEFAULT_LOCAL_LLM_URL, "browser_policy": "existing-only"}
    pinned = dx_ops.detect_host_capability_profile("darwin", cfg=cfg, **probes)
    assert pinned["local_llm_url"] == router.DEFAULT_LOCAL_LLM_URL
    assert "ego-browser" not in pinned["browser_order"]
    explicit = "http://127.0.0.1:7777/v1/chat/completions"
    env = {"AGY_BRIDGE_LLM_URL": explicit, "AGY_BRIDGE_LLM_MODEL": "override"}
    custom = dx_ops.detect_host_capability_profile("darwin", cfg=cfg, env=env, **probes)
    assert (custom["local_llm_url"], custom["local_llm_model"]) == (explicit, "override")
    assert seen == [router.OMLX_CHAT_URL]


@pytest.mark.parametrize("models", [[], None, ["embed-v1"], ["rerank-v1"], [""]])
def test_open_non_chat_port_is_not_omlx(models):
    profile = dx_ops.detect_host_capability_profile(
        "darwin", port_probe=lambda _: True, models_probe=lambda _: models)
    assert profile["local_llm_url"] == router.DEFAULT_LOCAL_LLM_URL


def test_mac_auto_checks_ego_and_defers_missing_or_blocked_channels(monkeypatch, tmp_path):
    opts = dict(prompt="audit", task_type="architecture", platform_name="darwin", allow_live_probe=False)
    binary = tmp_path / "ego-browser"
    monkeypatch.setenv("AGY_BRIDGE_EGO_BROWSER", str(binary))
    assert router.select_execution_plan(**opts).primary.channel == "auto"
    assert "ego-browser" not in dx_ops.detect_host_capability_profile("darwin", port_probe=lambda _: False)["browser_order"]
    binary.write_text("#!/bin/sh\nexit 1\n")
    binary.chmod(0o700)
    assert router.select_execution_plan(**opts).primary.channel == "ego-browser"
    assert router.select_execution_plan(**opts, mode="cdp").primary.channel == "cdp"
    assert router.select_execution_plan(**opts, cfg={"browser_channel": "browser-harness"}).primary.channel == "browser-harness"
    assert router.select_execution_plan(**opts, cfg={"browser_policy": "existing-only"}).primary.channel == "auto"
    assert router.select_execution_plan(**opts, cfg={"authorization_required": True}).primary.channel == "auto"
    monkeypatch.setenv("AGY_BRIDGE_NO_LAUNCH", "1")
    assert router.select_execution_plan(**opts).primary.channel == "auto"
    monkeypatch.setenv("AGY_BRIDGE_BROWSER_CHANNEL", "cdp")
    assert router.select_execution_plan(**opts).primary.channel == "cdp"


def test_darwin_doctor_does_not_ignore_pending_browser_permission(monkeypatch):
    status = {"ego_browser": {"executable": True}, "authorization_required": True}
    monkeypatch.setattr(dx_ops.web_relay, "browser_status", lambda **kw: status)
    monkeypatch.setattr(dx_ops, "_probe_tcp_loopback", lambda *a, **kw: False)
    report = dx_ops.run_doctor(platform_name="darwin", offline=True, cold_discovery=False)
    assert report["host_capability_profile"]["auto_channel"] == "auto"
    assert report["checks_by_id"]["browser_channels"]["status"] == "WARN"


def test_router_mac_cache_only_health_and_live_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(router, "_ego_executable", lambda env: True)
    monkeypatch.setattr(_bridge_util, "_probe_tcp_loopback", lambda *_: pytest.fail("unexpected socket"))
    cfg = _bridge_util.load_guard_config_normalized()
    assert cfg["local_llm_url"] == router.DEFAULT_LOCAL_LLM_URL
    cache = tmp_path / "health.json"
    monkeypatch.setenv("AGY_BRIDGE_LOCAL_HEALTH_CACHE", str(cache))
    cache.write_text(json.dumps(router._hrec(router.OMLX_CHAT_URL, True, "ok", 50, ["chat-mac"])))
    cfg = _bridge_util.load_guard_config_normalized()
    assert cfg["local_llm_model"] == "chat-mac"
    opts = {"prompt": "Summarize", "mode": "local-llm", "cfg": cfg}
    plan = router.select_execution_plan(**opts, allow_live_probe=False)
    assert (plan.primary.local_llm_url, plan.primary.model) == (router.OMLX_CHAT_URL, "chat-mac")
    assert plan.fallbacks[0].channel == "ego-browser"
    monkeypatch.setattr(_bridge_util, "_probe_tcp_loopback", lambda _: False)
    monkeypatch.setattr(router, "probe_local_llm_cached", lambda url, **kw: (True, {"llm_url": url}))
    fallback = router.select_execution_plan(**opts)
    assert fallback.primary.local_llm_url == router.DEFAULT_LOCAL_LLM_URL
    assert fallback.primary.model == router.DEFAULT_LOCAL_LLM_MODEL


@pytest.mark.parametrize("prefix", ["", "mcp_agy-fast_fast_", "agy-fast_fast:", "agy-fast:fast_",
                                    "mcp_agy-fast_", "agy-fast:", "agy-fast.", "fast_"])
def test_fast_tools_list_matches_exact_canonical_inventory(prefix):
    names = ["apply_edits", "batch_search", "quick_outline", "read_slices", "run_checks"]
    tools = [{"name": prefix + name} for name in names]
    inventory = dx_ops._tool_inventory({"result": {"tools": tools}}, dx_ops._FAST_TOOLS, "agy-fast")
    assert inventory["complete"] and inventory["matched"] == 5
    assert inventory["names"] == names
    tools[2] = {"name": prefix + "search"}
    wrong = dx_ops._tool_inventory({"result": {"tools": tools}}, dx_ops._FAST_TOOLS, "agy-fast")
    assert not wrong["complete"] and wrong["missing"] == ["quick_outline"]


def test_actual_cold_server_and_supplied_host_snapshot_are_separate(tmp_path):
    config = json.loads((ROOT / "plugins/agy-gemini-bridge/mcp_config.json").read_text())
    assert "tools" not in config["mcpServers"]["bridge"]
    snapshot = tmp_path / "cold.json"
    bridge = ["mcp_agy-gemini-bridge_bridge_" + n for n in ("autopilot", "run", "jobs", "usage")]
    fast = ["mcp_agy-fast_fast_" + n for n in ("read_slices", "batch_search", "quick_outline", "apply_edits", "run_checks")]
    snapshot.write_text(json.dumps({"cold_start": True, "bridge": bridge, "agy-fast": fast}))
    cmd = [str(ROOT / "bin/agy-bridge"), "doctor", "--offline", "--json", "--discovery-snapshot", str(snapshot)]
    res = json.loads(subprocess.check_output(cmd, cwd=ROOT, text=True))
    discovery = res["checks_by_id"]["mcp_discovery"]
    assert discovery["status"] == "PASS"
    assert discovery["data"]["production_verified"] is False
    assert discovery["data"]["cold_stdio"]["names"] == ["autopilot", "run", "jobs", "usage"]
    assert discovery["data"]["snapshot_agy_fast"]["matched"] == 5
    assert not (tmp_path / ".cache/agy-gemini-bridge/local_llm_health.json").exists()
    for bad in (fast[:-1], fast[:-1] + [fast[0]], fast + ["extra"],
                fast[:2] + ["mcp_agy-fast_fast_search"] + fast[3:],
                {"result": {"tools": fast, "nextCursor": "more"}}):
        snapshot.write_text(json.dumps({"cold_start": True, "bridge": bridge, "agy-fast": bad}))
        assert dx_ops._check_mcp_discovery(ROOT, timeout=3, snapshot=snapshot)["status"] == "FAIL"
    manifest = tmp_path / guard_ops.PLUGIN_INSTALL_REL / "mcp_config.json"
    manifest.parent.mkdir(parents=True)
    config["mcpServers"]["bridge"]["tools"] = {"run": {"eager": True}}
    manifest.write_text(json.dumps(config))
    assert dx_ops._check_mcp_discovery(ROOT, timeout=3)["status"] == "FAIL"


def test_sidecar_digest_index_tracks_original_producer_and_range(tmp_path, monkeypatch):
    path = tmp_path / "main.py"
    path.write_text("x = 5\n")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    meta = {"kind": "digest", "full_path": str(path), "rel_path": path.name, "file_sha256": sha,
            "root_cid": "root", "read_range": {"start_line": 1, "end_line": 1}}
    job = {"status": "done", "task_id": "task", "offload_id": "trace", "attempt_id": "attempt",
           "channel": "local-llm", "artifact_content_sha256": sha, "result_text": "Summary"}
    monkeypatch.setattr(autopilot, "get_job", lambda *a, **kw: job)
    sidecar._harvest_active_jobs(tmp_path, {"active_jobs": {"j": meta}}, 1)
    job.update(task_id="second", offload_id="second")
    sidecar._harvest_active_jobs(tmp_path, {"active_jobs": {"j2": meta}}, 2)
    assert router.read_file_digest_by_sha(sha, root=tmp_path) is None  # partial cannot answer full
    rec = router.read_file_digest_by_sha(sha, root=tmp_path, read_range=meta["read_range"])
    index = next((tmp_path / "00_STATE/swarm_digests/scoped").glob("*/*.json"))
    for entry in (rec["meta"], json.loads(index.read_text())["files"][path.name]):
        assert entry["file_sha256"] == entry["artifact_content_sha256"] == sha
        assert entry["file_hash"] == hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:12]
        assert entry["task_id"] == "task" and entry["trace_id"] == "trace"
        assert entry["attempt_id"] == "attempt" and entry["read_range"] == meta["read_range"]
