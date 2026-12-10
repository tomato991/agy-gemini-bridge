"""Wave 12 Slice 2 E2E tests: isolated HOME install.sh dry-run, install, idempotent rerun, uninstall, and piped curl|bash bootstrap."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INSTALL_SH = REPO_ROOT / "install.sh"


def _isolated_env(tmp_path: Path, extra: dict | None = None) -> dict:
    fake_home = tmp_path / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    env["PATH"] = f"{fake_home / '.local' / 'bin'}:{env.get('PATH', '/usr/bin:/bin')}"
    env["AGY_GEMINI_BRIDGE_ROOT"] = str(tmp_path / "bridge_work")
    env["AGY_BRIDGE_TELEMETRY_DIR"] = str(tmp_path / "telemetry")
    env["AGY_BRIDGE_NO_LAUNCH"] = "1"
    if extra:
        env.update(extra)
    return env


def test_w12_install_sh_dry_run_install_idempotent_and_uninstall(tmp_path):
    env = _isolated_env(tmp_path)
    fake_home = Path(env["HOME"])
    (fake_home / ".config" / "opencode").mkdir(parents=True)
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".claude" / "settings.json").write_text(json.dumps({"model": "opus", "theme": "dark"}), encoding="utf-8")

    # 1. Dry-run creates nothing
    r_dry = subprocess.run(
        ["bash", str(INSTALL_SH), "--dry-run", "--offline", "--hosts", "all"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert "[dry-run]" in r_dry.stdout
    assert not (fake_home / ".local" / "bin" / "agy-bridge").exists()
    assert not (fake_home / ".config" / "opencode" / "plugins" / "opencode-agy-bridge").exists()

    # 2. Full one-click install (hybrid + Wave 11 defaults + AGY/OpenCode/Claude)
    r_inst = subprocess.run(
        ["bash", str(INSTALL_SH), "--offline", "--hosts", "all"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert "[linked]" in r_inst.stdout
    assert (fake_home / ".local" / "bin" / "agy-bridge").is_symlink()
    assert (fake_home / ".local" / "bin" / "bridge-usage").is_symlink()
    assert (fake_home / ".gemini" / "config" / "plugins" / "agy-gemini-bridge").is_symlink()
    assert (fake_home / ".config" / "opencode" / "plugins" / "opencode-agy-bridge").is_symlink()

    gcfg = json.loads((fake_home / ".config" / "agy-gemini-bridge" / "guard.json").read_text(encoding="utf-8"))
    assert gcfg["mode"] == "hybrid"
    assert gcfg["zero_step_read_guard"] is True
    assert gcfg["sync_max_wait_s"] == 45.0
    assert gcfg["output_discipline_guard"] is True

    claude_cfg = json.loads((fake_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert claude_cfg["model"] == "opus"
    assert len(claude_cfg["hooks"]["PreToolUse"]) == 1
    assert "agy_guard.py" in json.dumps(claude_cfg["hooks"])

    # 3. Idempotent rerun succeeds without duplicating hooks
    subprocess.run(
        ["bash", str(INSTALL_SH), "--offline", "--hosts", "all"],
        env=env, capture_output=True, text=True, check=True,
    )
    claude_cfg2 = json.loads((fake_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert len(claude_cfg2["hooks"]["PreToolUse"]) == 1

    # 4. Uninstall cleans all symlinks & bridge hooks while preserving guard.json and Claude model
    r_un = subprocess.run(
        ["bash", str(INSTALL_SH), "--uninstall"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert "Uninstall complete" in r_un.stdout
    assert not (fake_home / ".local" / "bin" / "agy-bridge").exists()
    assert not (fake_home / ".config" / "opencode" / "plugins" / "opencode-agy-bridge").exists()
    assert (fake_home / ".config" / "agy-gemini-bridge" / "guard.json").is_file()
    claude_after = json.loads((fake_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert claude_after["model"] == "opus"
    assert "agy_guard.py" not in json.dumps(claude_after)


def test_w12_piped_curl_bash_bootstrap_from_local_git_remote(tmp_path):
    # Create a tiny local bare-like git mirror of current branch to test piped `cat install.sh | bash -s -- ...`
    dest_checkout = tmp_path / "bootstrapped_repo"
    branch = subprocess.check_output(["git", "-C", str(REPO_ROOT), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
    env = _isolated_env(
        tmp_path,
        extra={
            "AGY_BRIDGE_REPO_URL": f"file://{REPO_ROOT}",
            "AGY_BRIDGE_REF": branch,
            "AGY_BRIDGE_INSTALL_DIR": str(dest_checkout),
        },
    )
    fake_home = Path(env["HOME"])
    (fake_home / ".config" / "opencode").mkdir(parents=True)

    script_bytes = INSTALL_SH.read_bytes()
    r = subprocess.run(
        ["bash", "-s", "--", "--offline", "--hosts", "agy,opencode"],
        input=script_bytes,
        env=env,
        capture_output=True,
        check=True,
    )
    out = r.stdout.decode("utf-8", errors="replace")
    assert "[bootstrap] cloning" in out
    assert (dest_checkout / "bridge.py").is_file()
    assert (fake_home / ".local" / "bin" / "agy-bridge").is_symlink()
    assert (fake_home / ".config" / "opencode" / "plugins" / "opencode-agy-bridge").is_symlink()
