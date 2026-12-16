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

# Wire all 7 Google AI Ultra pilot coding agents (OpenCode, Pi, omp, Amp, Hermes, OpenClaw, fx) + AGY
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --hosts ultra

# Wire all 9 supported hosts explicitly (autostart is already ON by default on Linux systemd & macOS launchd)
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
3. **Auto-Detected Multi-Host Wiring (`--hosts auto|all|ultra|csv`)**:
   - **AGY CLI**: Symlinks `~/.gemini/config/plugins/agy-gemini-bridge` (Hot-MCP + 5 lifecycle hooks) and `~/.agents/skills/agy-gemini-bridge`.
   - **OpenCode V2** *(Google AI Ultra Pilot)*: Symlinks `~/.config/opencode/plugins/opencode-agy-bridge` (native V2 `execute.after` zero-step Sidecar digest reuse + log compaction + native `agy_bridge_offload`/`agy_bridge_status` Code Mode tools + `guard.json` sync, zero edits to `opencode.json`).
   - **Pi (`pi-coding-agent`)** *(Google AI Ultra Pilot)*: Symlinks zero-dep `plugins/pi-agy-bridge` into `~/.pi/agent/extensions/agy-gemini-bridge` (`before_agent_start`, `tool_result` Sidecar digest hit & compaction, `agy_bridge_offload`/`agy_bridge_status` tools) + skill symlink into `~/.pi/agent/skills/agy-gemini-bridge`.
   - **omp (`oh-my-pi`)** *(Google AI Ultra Pilot)*: Symlinks `plugins/pi-agy-bridge` into `~/.omp/extensions/agy-gemini-bridge` + skill symlink into `~/.omp/agent/skills/agy-gemini-bridge`.
   - **Amp** *(Google AI Ultra Pilot)*: Idempotently merges `agy-gemini-bridge` MCP server into `~/.config/amp/settings.json` (`amp.mcpServers`, with `.bak.pre-agy-bridge` backup) + skill symlink into `~/.config/amp/skills/agy-gemini-bridge`.
   - **Hermes Agent** *(Google AI Ultra Pilot)*: Idempotently merges `agy-gemini-bridge` under `mcp_servers:` in `~/.hermes/config.yaml` (marker-guarded, comment-preserving, with `.bak.pre-agy-bridge` backup) + skill symlink into `~/.hermes/skills/agy-gemini-bridge`.
   - **OpenClaw** *(Google AI Ultra Pilot)*: Symlinks skill into `~/.openclaw/skills/agy-gemini-bridge` (alongside `~/.agents/skills/agy-gemini-bridge`).
   - **fx (Vercel)** *(Google AI Ultra Pilot)*: Symlinks skill into `~/.fx/skills/agy-gemini-bridge` (alongside `~/.agents/skills/agy-gemini-bridge`).
   - **Claude Code**: Idempotently merges the 4 `agy_guard.py --platform claude` hooks into `~/.claude/settings.json` with automatic `.bak.pre-agy-bridge` backup, preserving all existing keys and hooks.
4. **Wave 10–13 Production Defaults (`--mode hybrid`)**: Initializes `~/.config/agy-gemini-bridge/guard.json` with `zero_step_read_guard`, `zero_step_ast_min_bytes=16384`, `sync_max_wait_s=45.0`, `context_handoff_soft_cap_tokens=180000`, `model_switch_guard`, `compact_hook_nudges`, `output_discipline_guard`, `local_4b_triage_only`, and `default_everyday_model="4 Hydrogen"` (opt out with `--no-wave11-defaults`).
5. **Background Autostart (ON by default, opt-out via `--no-autostart`)**:
   - **Linux**: Installs and enables `systemd --user` units `agy-bridge-sidecar.service` + `agy-bridge-telemetry.timer` (`systemctl --user disable --now agy-bridge-sidecar.service agy-bridge-telemetry.timer` to disable manually).
   - **macOS**: Renders and loads `~/Library/LaunchAgents/com.agy-bridge.{sidecar,telemetry}.plist` via `launchctl` (`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.agy-bridge.{sidecar,telemetry}.plist` to disable manually).
6. **Self-Check & Activation Guide**: Prints wired hosts + per-host activation hints and runs `agy-bridge doctor` across Python, CLI PATH, all 9 coding-agent hosts, browser channels, and Gemini reachability.

---

## 3. Clean Uninstall & Rollback

```bash
# Linux / macOS / WSL2
~/.local/share/agy-gemini-bridge/install.sh --uninstall
```

```powershell
# Windows (PowerShell)
& "$HOME\.local\share\agy-gemini-bridge\install.ps1" -Uninstall
```

- Removes repo-owned CLI wrappers, autostart services (`systemd` / `launchd`), and all bridge symlinks/hooks/MCP entries across all 9 hosts.
- Strictly preserves `bridge_work/`, `telemetry/`, `guard.json`, and all unrelated Claude Code / OpenCode / Amp / Hermes / Pi / omp settings.

---

## 4. Zero-Dependency Go Single Binary (`v4.0` Preview — Solo & Power Users)

If you want a **single `6.8 MB` static binary** with **zero Python and zero Node.js runtime dependencies** (ideal for solo single-conversation users saving AGY quota, or fast `<7ms` hooks and warm-pool daemon management):

```bash
# One-line verified binary install (SHA256SUMS.txt checked) or local source build:
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install-go.sh | bash
./install-go.sh --from-source

# Build for your current OS/arch (requires Go 1.22+, zero external dependencies)
cd go && go build -ldflags="-s -w" -o ~/.local/bin/agy-bridge-go ./cmd/agy-bridge

# Cross-compile for Linux amd64 or Windows amd64 from macOS (zero external deps)
cd go && CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags="-s -w" -o dist/agy-bridge-linux-amd64 ./cmd/agy-bridge
cd go && CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -trimpath -ldflags="-s -w" -o dist/agy-bridge-windows-amd64.exe ./cmd/agy-bridge

# Verify health and run your first native Web Gemini relay
agy-bridge-go doctor
agy-bridge-go pools --json
agy-bridge-go run --preview "Audit src/auth.py"
agy-bridge-go run --native --tool-mode canvas "Build a status dashboard"

# Power-user warm-pool daemon & telemetry
agy-bridge-go daemon start --pool-size 2
agy-bridge-go daemon status --json
agy-bridge-go usage --days 7 --json
agy-bridge-go autopilot status --json
```
