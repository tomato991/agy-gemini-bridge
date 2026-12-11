"""Wave 13 E2E tests: Google AI Ultra 7-host pilot auto-detection, wiring, idempotency, doctor, and clean uninstall."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import dx_ops

INSTALL_SH = REPO_ROOT / "install.sh"


def test_w13_all_seven_ultra_pilot_hosts_detect_wire_idempotent_doctor_and_uninstall(monkeypatch, tmp_path):
    fake_home = tmp_path / "home"
    (fake_home / ".config" / "opencode").mkdir(parents=True)
    (fake_home / ".pi" / "agent").mkdir(parents=True)
    (fake_home / ".omp" / "agent").mkdir(parents=True)
    amp_dir = fake_home / ".config" / "amp"
    amp_dir.mkdir(parents=True)
    amp_cfg = amp_dir / "settings.json"
    amp_cfg.write_text(
        json.dumps({"amp.theme": "dark", "amp.mcpServers": {"linear": {"url": "https://mcp.linear.app/sse"}}}),
        encoding="utf-8",
    )
    her_dir = fake_home / ".hermes"
    her_dir.mkdir(parents=True)
    her_cfg = her_dir / "config.yaml"
    her_original = (
        "# User Hermes config\n"
        "model:\n"
        "  default: google/gemini-4-neon\n"
        "mcp_servers:\n"
        "  filesystem:\n"
        "    command: npx\n"
        "    args:\n"
        "      - -y\n"
        '      - "@modelcontextprotocol/server-filesystem"\n'
    )
    her_cfg.write_text(her_original, encoding="utf-8")
    (fake_home / ".openclaw").mkdir(parents=True)
    (fake_home / ".fx").mkdir(parents=True)

    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("PI_CONFIG_DIR", raising=False)
    monkeypatch.setattr(dx_ops.shutil, "which", lambda _name: None)

    detected = dx_ops.detect_installed_hosts()
    for h in ("agy", "opencode", "pi", "omp", "amp", "hermes", "openclaw", "fx"):
        assert h in detected
    assert "claude" not in detected

    assert dx_ops._resolve_target_hosts("ultra") == ["agy", *dx_ops.ULTRA_PILOT_HOSTS]

    # 1. Dry-run leaves zero writes on disk
    dry = dx_ops.sync_host_integrations(REPO_ROOT, hosts="ultra", dry_run=True)
    assert dry["results"]["pi"]["action"] == "dry_run_link"
    assert dry["results"]["amp"]["action"] == "dry_run_mcp"
    assert dry["results"]["hermes"]["action"] == "dry_run_mcp"
    assert not (fake_home / ".pi/agent/extensions/agy-gemini-bridge").exists()
    assert "agy-gemini-bridge" not in amp_cfg.read_text(encoding="utf-8")
    assert "agy-gemini-bridge" not in her_cfg.read_text(encoding="utf-8")

    # 2. Real install wires all 7 Ultra pilot hosts
    res = dx_ops.sync_host_integrations(REPO_ROOT, hosts="auto", dry_run=False)
    assert res["results"]["opencode"]["action"] == "linked"
    assert res["results"]["pi"]["action"] == "linked"
    assert res["results"]["pi"]["skill_action"] == "linked"
    assert res["results"]["omp"]["action"] == "linked"
    assert res["results"]["amp"]["action"] == "wired"
    assert res["results"]["hermes"]["action"] == "wired"
    assert res["results"]["openclaw"]["action"] == "linked"
    assert res["results"]["fx"]["action"] == "linked"

    assert (fake_home / ".pi/agent/extensions/agy-gemini-bridge/index.ts").is_file()
    assert (fake_home / ".pi/agent/skills/agy-gemini-bridge/SKILL.md").is_file()
    assert (fake_home / ".omp/extensions/agy-gemini-bridge/index.ts").is_file()
    assert (fake_home / ".omp/agent/skills/agy-gemini-bridge/SKILL.md").is_file()
    assert (fake_home / ".config/amp/skills/agy-gemini-bridge/SKILL.md").is_file()
    assert (fake_home / ".hermes/skills/agy-gemini-bridge/SKILL.md").is_file()
    assert (fake_home / ".openclaw/skills/agy-gemini-bridge/SKILL.md").is_file()
    assert (fake_home / ".fx/skills/agy-gemini-bridge/SKILL.md").is_file()

    # Amp JSON preserves unrelated keys + existing MCP servers and creates backup
    amp_after = json.loads(amp_cfg.read_text(encoding="utf-8"))
    assert amp_after["amp.theme"] == "dark"
    assert "linear" in amp_after["amp.mcpServers"]
    assert "agy-gemini-bridge" in amp_after["amp.mcpServers"]
    assert (amp_dir / "settings.json.bak.pre-agy-bridge").is_file()

    # Hermes YAML preserves comments/servers and parses as valid YAML when PyYAML is available
    her_txt = her_cfg.read_text(encoding="utf-8")
    assert "# User Hermes config" in her_txt
    assert "filesystem:" in her_txt
    assert "agy-gemini-bridge:" in her_txt
    assert (her_dir / "config.yaml.bak.pre-agy-bridge").is_file()
    try:
        import yaml
        parsed_her = yaml.safe_load(her_txt)
        assert "filesystem" in parsed_her["mcp_servers"]
        assert "agy-gemini-bridge" in parsed_her["mcp_servers"]
    except ImportError:
        pass

    # 3. Idempotent re-run
    res2 = dx_ops.sync_host_integrations(REPO_ROOT, hosts="auto", dry_run=False)
    for h in ("opencode", "pi", "omp", "amp", "hermes", "openclaw", "fx"):
        assert res2["results"][h]["action"] == "ok"

    # 4. Doctor reports PASS across all 7 detected Ultra pilot hosts
    chk = dx_ops._check_multi_host_integrations(REPO_ROOT)
    assert chk["status"] == "PASS"
    assert chk["data"]["missing_hosts"] == []
    hs = chk["data"]["hosts_status"]
    assert hs["opencode"] == "linked"
    assert hs["pi"] == "linked"
    assert hs["omp"] == "linked"
    assert hs["amp"] == "mcp"
    assert hs["hermes"] == "mcp"
    assert hs["openclaw"] == "skill"
    assert hs["fx"] == "skill"

    # 5. Clean uninstall removes only bridge integrations and preserves user configs
    un = dx_ops.sync_host_integrations(REPO_ROOT, hosts="all", dry_run=False, uninstall=True)
    assert un["results"]["pi"]["action"] == "unlinked"
    assert un["results"]["amp"]["action"] == "unwired"
    assert un["results"]["hermes"]["action"] == "unwired"
    assert not (fake_home / ".pi/agent/extensions/agy-gemini-bridge").exists()
    assert not (fake_home / ".openclaw/skills/agy-gemini-bridge").exists()
    assert not (fake_home / ".fx/skills/agy-gemini-bridge").exists()

    amp_un = json.loads(amp_cfg.read_text(encoding="utf-8"))
    assert amp_un["amp.theme"] == "dark"
    assert "linear" in amp_un["amp.mcpServers"]
    assert "agy-gemini-bridge" not in amp_un["amp.mcpServers"]

    her_un = her_cfg.read_text(encoding="utf-8")
    assert "# User Hermes config" in her_un
    assert "filesystem:" in her_un
    assert "agy-gemini-bridge" not in her_un


@pytest.mark.skipif(os.name == "nt", reason="install.sh is POSIX-only; Windows uses install.ps1")
def test_w13_hermes_fresh_config_yaml_and_install_sh_ultra_flag(tmp_path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    env = {
        "HOME": str(fake_home),
        "PATH": f"{fake_home / '.local' / 'bin'}:/usr/local/bin:/usr/bin:/bin",
        "AGY_GEMINI_BRIDGE_ROOT": str(tmp_path / "bridge_work"),
        "AGY_BRIDGE_TELEMETRY_DIR": str(tmp_path / "telemetry"),
        "AGY_BRIDGE_NO_LAUNCH": "1",
        "AGY_BRIDGE_SKIP_SERVICE_ACTIVATE": "1",
    }
    r = subprocess.run(
        ["bash", str(INSTALL_SH), "--offline", "--hosts", "ultra", "--no-autostart"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[linked]" in r.stdout
    assert (fake_home / ".pi/agent/extensions/agy-gemini-bridge/index.ts").is_file()
    assert (fake_home / ".omp/extensions/agy-gemini-bridge/index.ts").is_file()
    assert (fake_home / ".config/opencode/plugins/opencode-agy-bridge/index.ts").is_file()
    assert (fake_home / ".config/amp/settings.json").is_file()
    assert "agy-gemini-bridge:" in (fake_home / ".hermes/config.yaml").read_text(encoding="utf-8")
    assert (fake_home / ".openclaw/skills/agy-gemini-bridge/SKILL.md").is_file()
    assert (fake_home / ".fx/skills/agy-gemini-bridge/SKILL.md").is_file()

    subprocess.run(
        ["bash", str(INSTALL_SH), "--uninstall"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert not (fake_home / ".pi/agent/extensions/agy-gemini-bridge").exists()
    assert "agy-gemini-bridge" not in (fake_home / ".hermes/config.yaml").read_text(encoding="utf-8")
