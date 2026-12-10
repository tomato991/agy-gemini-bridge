# One-Click Multi-Host Deployment Guide (`agy-gemini-bridge`)

## 1. True One-Line Install

### Linux & macOS
```bash
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash
```

Pass installer flags with `bash -s --`:
```bash
# Preview without touching disk
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --dry-run

# Install without background autostart services (autostart is ON by default)
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --no-autostart

# Wire all supported hosts explicitly (autostart is already ON by default on Linux systemd & macOS launchd)
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --hosts all
```

### Windows (PowerShell 5.1+ / PowerShell 7+)
```powershell
irm https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.ps1 | iex
```

---

## 2. What One-Click Install Does Automatically

1. **Zero-Friction Bootstrap**: Clones (or safely fast-forwards clean checkouts) into `~/.local/share/agy-gemini-bridge` (override via `AGY_BRIDGE_INSTALL_DIR`, `AGY_BRIDGE_REPO_URL`, `AGY_BRIDGE_REF`).
2. **CLI Wrappers**: Symlinks `agy-bridge` and `bridge-usage` into `~/.local/bin` (override via `--prefix`).
3. **Auto-Detected Multi-Host Wiring (`--hosts auto|all|agy,opencode,claude`)**:
   - **AGY CLI**: Symlinks `~/.gemini/config/plugins/agy-gemini-bridge` (Hot-MCP + 5 lifecycle hooks) and `~/.agents/skills/agy-gemini-bridge`.
   - **OpenCode V2**: Symlinks `~/.config/opencode/plugins/opencode-agy-bridge` (native V2 `execute.after` zero-step compactor, zero edits to `opencode.json`).
   - **Claude Code**: Idempotently merges the 4 `agy_guard.py --platform claude` hooks into `~/.claude/settings.json` with automatic `.bak.pre-agy-bridge` backup, preserving all existing keys and hooks.
4. **Wave 10/11 Production Defaults (`--mode hybrid`)**: Initializes `~/.config/agy-gemini-bridge/guard.json` with `zero_step_read_guard`, `sync_max_wait_s=45.0`, `context_handoff_soft_cap_tokens=180000`, `model_switch_guard`, `compact_hook_nudges`, `output_discipline_guard`, `local_4b_triage_only`, and `default_everyday_model="4 Hydrogen"` (opt out with `--no-wave11-defaults`).
5. **Background Autostart (ON by default, opt-out via `--no-autostart`)**:
   - **Linux**: Installs and enables `systemd --user` units `agy-bridge-sidecar.service` + `agy-bridge-telemetry.timer` (`systemctl --user disable --now agy-bridge-sidecar.service agy-bridge-telemetry.timer` to disable manually).
   - **macOS**: Renders and loads `~/Library/LaunchAgents/com.agy-bridge.{sidecar,telemetry}.plist` via `launchctl` (`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.agy-bridge.{sidecar,telemetry}.plist` to disable manually).
6. **Self-Check**: Runs `agy-bridge doctor` across Python, CLI PATH, AGY/OpenCode/Claude host links, browser channels, and Gemini reachability.

---

## 3. Clean Uninstall & Rollback

```bash
~/.local/share/agy-gemini-bridge/install.sh --uninstall
```

- Removes repo-owned CLI, AGY, and OpenCode symlinks plus Claude Code `agy_guard.py` hook entries.
- Strictly preserves `bridge_work/`, `telemetry/`, `guard.json`, and all unrelated Claude Code / OpenCode settings.
