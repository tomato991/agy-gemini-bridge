"""Static plugin and per-conversation advisory contracts."""

import concurrent.futures
import importlib.util
import json
import os
import stat
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "agy-gemini-bridge"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, PLUGIN / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_static_plugin_contract():
    plugin, config, hooks = [
        json.loads((PLUGIN / name).read_text(encoding="utf-8"))
        for name in ("plugin.json", "mcp_config.json", "hooks.json")
    ]
    assert plugin["name"] == "agy-gemini-bridge"
    assert (PLUGIN / plugin["logo"]).is_file()
    bridge = config["mcpServers"]["bridge"]
    assert bridge["timeoutSeconds"] == 600
    assert all(0 < server.get("timeoutSeconds", 180) <= 600 for server in config["mcpServers"].values())
    assert bridge["tools"] == {"run": {"eager": True}, "jobs": {"eager": True}}
    # Antigravity auto-exports PLUGIN_DATA to every plugin server; declaring it
    # explicitly in env triggers an `agy plugin validate --strict` warning.
    assert "PLUGIN_DATA" not in bridge.get("env", {})
    assert bridge["env"]["AGY_BRIDGE_REPO_ROOT"] == "${PLUGIN_ROOT}/../.."
    import subprocess
    tracked = subprocess.check_output(
        ["git", "-C", str(ROOT), "ls-files", "plugins/agy-gemini-bridge"], text=True
    ).splitlines()
    assert tracked
    assert not [
        p for p in tracked
        if any(part.startswith(".") or part == "__pycache__" for part in Path(p).parts)
    ]
    for phase in ("PreToolUse", "PostToolUse"):
        entries = hooks["agy-gemini-bridge-guard"][phase]
        matchers = {name for entry in entries for name in entry["matcher"].split("|")}
        assert "call_mcp_tool" in matchers
        for name in ("run", "jobs"):
            assert {f"mcp_agy-gemini-bridge_bridge_{name}", f"mcp_agy-gemini-bridge_{name}",
                    f"mcp_bridge_{name}", f"bridge_{name}"} <= matchers


def test_shim_private_runtime(tmp_path, monkeypatch):
    monkeypatch.delenv("AGY_BRIDGE_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path / "plugin-data"))
    monkeypatch.setenv("PLUGIN_ROOT", str(PLUGIN))
    monkeypatch.syspath_prepend(str(PLUGIN / "scripts"))
    shim = load_script("mcp_shim")
    mode = lambda path: stat.S_IMODE(path.stat().st_mode)
    runtime = Path(shim._runtime_dir())
    assert runtime == tmp_path / "plugin-data" / "mcp-runtime"
    shim._private_dir(runtime)
    assert mode(runtime) == 0o700
    lock = runtime / "lock"
    os.close(shim._private_file_fd(lock, os.O_CREAT | os.O_RDWR))
    assert mode(lock) == 0o600
    epoch = runtime / "active_epoch.json"
    epoch.write_text('{"epoch_id":"x"}')
    epoch.chmod(0o644)
    assert shim._read_epoch(epoch) == {"epoch_id": "x"}
    assert mode(epoch) == 0o600
    alias = runtime / "alias.json"
    alias.symlink_to(epoch)
    assert shim._read_epoch(alias) == {}
    assert shim._CTX_ENV["PLUGIN_DATA"] == str(tmp_path / "plugin-data")
    assert shim._CTX_ENV["PLUGIN_ROOT"] == str(PLUGIN)
    monkeypatch.setenv("AGY_BRIDGE_RUNTIME_DIR", str(tmp_path / "explicit"))
    assert shim._runtime_dir() == str(tmp_path / "explicit")


def test_preinvocation_consecutive_content_and_concurrency(tmp_path, monkeypatch):
    guard = load_script("agy_guard")
    monkeypatch.setenv("AGY_GUARD_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("AGY_BRIDGE_GUARD_MODE", "hybrid")
    monkeypatch.setattr(guard, "_handle_prompt_submit",
                        lambda _p, payload, _m: guard._hook_msg_response("agy", "PreInvocation", payload["text"]))

    def emit(cid, text):
        return guard.evaluate_hook("agy", "PreInvocation", {"conversationId": cid, "text": text})

    assert emit("one", "first")
    assert emit("one", "first  \n") == {}
    assert emit("one", "second")
    assert emit("one", "first")  # A→B→A: last content, not an ever-seen set.
    assert emit("two", "first")
    assert emit("", "first")
    assert emit("", "first")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        assert sum(bool(r) for r in executor.map(lambda _: emit("concurrent", "same"), range(16))) == 1
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (tmp_path / "cache").rglob("*.json"))
