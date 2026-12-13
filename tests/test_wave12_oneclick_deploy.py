"""Wave 12 Slice 1 tests: multi-host auto-detection, OpenCode/Claude idempotent wiring, Wave 11 defaults, and doctor checks."""
from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import dx_ops


def test_w12_multi_host_detect_install_idempotent_and_uninstall(monkeypatch, tmp_path):
    fake_home = tmp_path / "home"
    (fake_home / ".config" / "opencode").mkdir(parents=True)
    claude_dir = fake_home / ".claude"
    claude_dir.mkdir(parents=True)
    existing_claude = {
        "model": "sonnet",
        "theme": "dark-ansi",
        "hooks": {
            "PreToolUse": [{"matcher": "CustomTool", "hooks": [{"type": "command", "command": "echo keep-me"}]}]
        },
    }
    (claude_dir / "settings.json").write_text(json.dumps(existing_claude), encoding="utf-8")
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(dx_ops.shutil, "which", lambda name: None)

    detected = dx_ops.detect_installed_hosts()
    assert "agy" in detected
    assert "opencode" in detected
    assert "claude" in detected

    # Dry-run leaves zero side effects
    dry = dx_ops.sync_host_integrations(REPO_ROOT, hosts="auto", dry_run=True)
    assert dry["results"]["opencode"]["action"] == "dry_run_link"
    assert dry["results"]["claude"]["action"] == "dry_run_hook"
    assert not (fake_home / ".config/opencode/plugins/opencode-agy-bridge").exists()
    assert "agy_guard.py" not in (claude_dir / "settings.json").read_text(encoding="utf-8")

    # Real install links OpenCode and merges Claude hooks preserving user keys
    res1 = dx_ops.sync_host_integrations(REPO_ROOT, hosts="auto", dry_run=False)
    assert res1["results"]["opencode"]["action"] == "linked"
    assert (fake_home / ".config/opencode/plugins/opencode-agy-bridge").is_symlink()
    assert res1["results"]["claude"]["action"] == "hooked"
    merged = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    assert merged["model"] == "sonnet"
    assert merged["theme"] == "dark-ansi"
    assert len(merged["hooks"]["PreToolUse"]) == 2
    assert any("keep-me" in json.dumps(e) for e in merged["hooks"]["PreToolUse"])
    assert any("agy_guard.py" in json.dumps(e) for e in merged["hooks"]["PreToolUse"])
    assert (claude_dir / "settings.json.bak.pre-agy-bridge").is_file()

    # Re-run is strictly idempotent
    res2 = dx_ops.sync_host_integrations(REPO_ROOT, hosts="auto", dry_run=False)
    assert res2["results"]["opencode"]["action"] == "ok"
    assert res2["results"]["claude"]["action"] == "ok"

    # Doctor sees both wired -> PASS
    chk = dx_ops._check_multi_host_integrations(REPO_ROOT)
    assert chk["status"] == "PASS"
    assert chk["data"]["opencode_linked"] is True
    assert chk["data"]["claude_hooked"] is True

    # Uninstall cleanly removes bridge hooks/symlink while preserving user hooks
    un = dx_ops.sync_host_integrations(REPO_ROOT, hosts="all", dry_run=False, uninstall=True)
    assert un["results"]["opencode"]["action"] == "unlinked"
    assert not (fake_home / ".config/opencode/plugins/opencode-agy-bridge").exists()
    assert un["results"]["claude"]["action"] == "unhooked"
    after = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
    assert after["model"] == "sonnet"
    assert len(after["hooks"]["PreToolUse"]) == 1
    assert "keep-me" in json.dumps(after["hooks"]["PreToolUse"])
    assert "agy_guard.py" not in json.dumps(after)


def test_w12_run_setup_hybrid_applies_wave11_defaults(monkeypatch, tmp_path):
    fake_home = tmp_path / "home"
    (fake_home / ".config" / "opencode").mkdir(parents=True)
    b_root = tmp_path / "bridge_work"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("AGY_GEMINI_BRIDGE_ROOT", str(b_root))
    monkeypatch.setattr(dx_ops, "_detect_existing_chrome_or_harness", lambda **kw: (False, "mock"))

    res = dx_ops.run_setup(
        mode="hybrid",
        browser_policy="existing-only",
        offline=True,
        hosts="agy,opencode",
        wave11_defaults=True,
        cli_root=str(b_root),
        repo_root=REPO_ROOT,
    )
    assert res["status"] == "OK"
    assert res["wave11_defaults"] is True
    assert res["hosts"]["results"]["opencode"]["action"] == "linked"
    cfg = json.loads((fake_home / ".config/agy-gemini-bridge/guard.json").read_text(encoding="utf-8"))
    assert cfg["mode"] == "hybrid"
    assert cfg["zero_step_read_guard"] is False
    assert cfg["wave10_holdout_pct"] == 0
    assert cfg["sync_max_wait_s"] == 45.0
    assert cfg["context_handoff_soft_cap_tokens"] == 180000
    assert cfg["output_discipline_guard"] is True
    assert cfg["local_4b_triage_only"] is True
    assert cfg["default_everyday_model"] == "4 Hydrogen"


def test_w12_windows_symlink_permission_error_falls_back_to_copy_and_clean_uninstall(monkeypatch, tmp_path):
    fake_home = tmp_path / "home"
    (fake_home / ".config" / "opencode").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(dx_ops.shutil, "which", lambda name: None)

    def _deny_symlink(*_a, **_kw):
        raise PermissionError("WinError 1314 symlink privilege denied")

    monkeypatch.setattr(dx_ops.os, "symlink", _deny_symlink)
    r1 = dx_ops.sync_host_integrations(REPO_ROOT, hosts="opencode", dry_run=False)
    assert r1["results"]["opencode"]["action"] == "copied_fallback"
    dst = fake_home / ".config/opencode/plugins/opencode-agy-bridge"
    assert dst.is_dir() and not dst.is_symlink()
    assert (dst / ".agy_bridge_copy_source").is_file()

    # Re-run is idempotent and doctor recognizes copied fallback as PASS
    r2 = dx_ops.sync_host_integrations(REPO_ROOT, hosts="opencode", dry_run=False)
    assert r2["results"]["opencode"]["action"] == "ok_copy"
    chk = dx_ops._check_multi_host_integrations(REPO_ROOT)
    assert chk["status"] == "PASS"
    assert chk["data"]["opencode_linked"] is True

    # Uninstall cleanly removes the marked copy
    un = dx_ops.sync_host_integrations(REPO_ROOT, hosts="opencode", uninstall=True)
    assert un["results"]["opencode"]["action"] == "removed_copy"
    assert not dst.exists()
