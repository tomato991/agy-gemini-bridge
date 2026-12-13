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
    env.pop("XDG_CONFIG_HOME", None)
    env.pop("PI_CONFIG_DIR", None)
    env["PATH"] = f"{fake_home / '.local' / 'bin'}:{env.get('PATH', '/usr/bin:/bin')}"
    env["AGY_GEMINI_BRIDGE_ROOT"] = str(tmp_path / "bridge_work")
    env["AGY_BRIDGE_TELEMETRY_DIR"] = str(tmp_path / "telemetry")
    env["AGY_BRIDGE_NO_LAUNCH"] = "1"
    env["AGY_BRIDGE_SKIP_SERVICE_ACTIVATE"] = "1"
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
    assert gcfg["zero_step_read_guard"] is False
    assert gcfg["wave10_holdout_pct"] == 0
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
    # Create a tiny local bare-like git mirror of current commit to test piped `cat install.sh | bash -s -- ...`
    dest_checkout = tmp_path / "bootstrapped_repo"
    branch = subprocess.check_output(["git", "-C", str(REPO_ROOT), "rev-parse", "--abbrev-ref", "HEAD"], text=True).strip()
    repo_url = f"file://{REPO_ROOT}"
    if branch == "HEAD":
        # Detached/shallow checkout (e.g. GitHub Actions pull_request): materialize a clean non-shallow local remote.
        seed = tmp_path / "local_remote"
        seed.mkdir()
        tar_bytes = subprocess.check_output(["git", "-C", str(REPO_ROOT), "archive", "HEAD"])
        subprocess.run(["tar", "-xf", "-", "-C", str(seed)], input=tar_bytes, check=True)
        subprocess.run(["git", "-C", str(seed), "init", "--quiet", "-b", "ci-bootstrap"], check=True)
        subprocess.run(["git", "-C", str(seed), "config", "user.email", "ci@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(seed), "config", "user.name", "CI"], check=True)
        subprocess.run(["git", "-C", str(seed), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(seed), "commit", "--quiet", "-m", "ci bootstrap"], check=True)
        repo_url = f"file://{seed}"
        branch = "ci-bootstrap"
    env = _isolated_env(
        tmp_path,
        extra={
            "AGY_BRIDGE_REPO_URL": repo_url,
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


def test_w12_macos_launchd_autostart_plist_valid_and_uninstall(tmp_path):
    import plistlib

    env = _isolated_env(tmp_path, extra={"AGY_BRIDGE_FAKE_UNAME": "Darwin"})
    fake_home = Path(env["HOME"])

    # 1. --no-autostart skips LaunchAgents
    r_no = subprocess.run(
        ["bash", str(INSTALL_SH), "--offline", "--hosts", "agy", "--no-autostart"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert "autostart disabled via --no-autostart" in r_no.stdout
    la_dir = fake_home / "Library" / "LaunchAgents"
    assert not (la_dir / "com.agy-bridge.sidecar.plist").exists()

    # 2. Default install enables macOS launchd autostart and renders valid Apple plists
    r_on = subprocess.run(
        ["bash", str(INSTALL_SH), "--offline", "--hosts", "agy"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert "Autostart (sidecar + telemetry) is ON by default" in r_on.stdout
    assert "launchctl bootout" in r_on.stdout

    side_p = la_dir / "com.agy-bridge.sidecar.plist"
    tel_p = la_dir / "com.agy-bridge.telemetry.plist"
    assert side_p.is_file()
    assert tel_p.is_file()

    side_txt = side_p.read_text(encoding="utf-8")
    tel_txt = tel_p.read_text(encoding="utf-8")
    for placeholder in ("__BRIDGE_BIN__", "__BIN_DIR__", "__LOG_DIR__"):
        assert placeholder not in side_txt
        assert placeholder not in tel_txt

    side_obj = plistlib.loads(side_p.read_bytes())
    assert side_obj["Label"] == "com.agy-bridge.sidecar"
    assert side_obj["RunAtLoad"] is True
    assert side_obj["EnvironmentVariables"]["AGY_BRIDGE_NO_LAUNCH"] == "1"
    assert side_obj["ProgramArguments"][1:4] == ["sidecar", "start", "--foreground"]

    tel_obj = plistlib.loads(tel_p.read_bytes())
    assert tel_obj["Label"] == "com.agy-bridge.telemetry"
    assert tel_obj["StartInterval"] == 1800
    assert tel_obj["ProgramArguments"][1:3] == ["analytics", "--refresh"]

    # 3. Uninstall cleanly removes both LaunchAgent plists
    subprocess.run(
        ["bash", str(INSTALL_SH), "--uninstall"],
        env=env, capture_output=True, text=True, check=True,
    )
    assert not side_p.exists()
    assert not tel_p.exists()


def test_w12_isolated_home_never_invokes_host_systemctl_or_launchctl(tmp_path):
    """Regression: isolated HOME must NEVER mutate live host systemd/launchd even without skip env vars."""
    trap_bin = tmp_path / "trap_bin"
    trap_bin.mkdir()
    hit_log = tmp_path / "trap_hits.log"
    for cmd in ("systemctl", "launchctl"):
        p = trap_bin / cmd
        p.write_text(f"#!/bin/sh\necho \"{cmd} $*\" >> \"{hit_log}\"\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)

    for fake_os in ("Linux", "Darwin"):
        sub_tmp = tmp_path / fake_os.lower()
        sub_tmp.mkdir()
        env = _isolated_env(sub_tmp, extra={"AGY_BRIDGE_FAKE_UNAME": fake_os})
        env.pop("AGY_BRIDGE_SKIP_SERVICE_ACTIVATE", None)
        env.pop("PYTEST_CURRENT_TEST", None)
        env["PATH"] = f"{trap_bin}:{env['PATH']}"

        subprocess.run(
            ["bash", str(INSTALL_SH), "--offline", "--hosts", "agy"],
            env=env, capture_output=True, text=True, check=True,
        )
        subprocess.run(
            ["bash", str(INSTALL_SH), "--uninstall"],
            env=env, capture_output=True, text=True, check=True,
        )

    assert not hit_log.exists(), f"Host service manager was called from isolated HOME: {hit_log.read_text()}"
