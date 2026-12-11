[English](README.md) | [Chinese (zh-CN)](README.zh-CN.md)

# agy-gemini-bridge

[![Release](https://img.shields.io/badge/release-v3.2.0-blue.svg)](CHANGELOG.md)
[![CI](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.8+ Zero Deps](https://img.shields.io/badge/python-3.8%2B%20stdlib%20only-3776AB.svg)](pyproject.toml)
[![Tests: 921 Offline](https://img.shields.io/badge/tests-921%20offline-brightgreen.svg)](.github/workflows/ci.yml)
[![Agents: 9 Supported](https://img.shields.io/badge/agents-9%20supported-orange.svg)](#supported-coding-agents-all-7-google-ai-ultra-pilot-hosts--agy--claude)

**Automatically slash redundant AI coding-agent context bloat & cache waste — zero API keys, zero third-party dependencies, zero config edits.**

`agy-gemini-bridge` silently intercepts oversized file reads (`10x–34x` compression), noisy build/test logs, repo-wide exploration, and blind code audits across **9 coding agents** — including **all 7 Google AI Ultra 30-day pilot agents** (**OpenCode**, **Pi**, **omp**, **Amp**, **Hermes**, **OpenClaw**, **Vercel fx**) plus **Antigravity (AGY)** and **Claude Code** — and routes heavy context work to your existing **Web Gemini** browser session or an optional local OpenAI-compatible LLM (`127.0.0.1:11435`, zero cloud tokens).

[60-Second Install](#60-second-one-line-install) · [Sample Local Benchmark](#sample-local-benchmark-statistics) · [9 Supported Agents](#supported-coding-agents-all-7-google-ai-ultra-pilot-hosts--agy--claude) · [How It Works](#how-it-works) · [Security & Privacy](#security--privacy) · [Deep Dive](docs/ARCHITECTURE_DEEP_DIVE.md)

---

## 60-Second One-Line Install

**Prerequisites**: Python `3.8+` (pure stdlib core — zero `pip` or `npm` deps), `git`, Linux / macOS / Windows (or WSL2), and Chrome `147+` (optional — zero-step compaction & AST indexing work immediately even without a browser).

```bash
# Linux / macOS / WSL2 — auto-detects & wires every installed agent + enables Sidecar autostart
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash

# Preview with zero writes, pre-wire all 7 Google AI Ultra pilot agents, or opt out of autostart:
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --dry-run
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --hosts ultra
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --no-autostart
```

```powershell
# Windows 10/11 (PowerShell 5.1+ / 7+ — zero pip/setuptools required)
irm https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.ps1 | iex
```

### 3-Step Activation

1. **Instant Zero-Touch Hooks & Tools**:
   - **OpenCode V2**: Live hot-reload (or `/reload` in open sessions) — immediately unlocks `agy_bridge_offload`, `agy_bridge_status`, `<2ms` Sidecar digest hits, and in-place log compaction with zero edits to `opencode.json`.
   - **Pi / omp**: Run `/reload` or start a new session — native zero-dep extension registers `agy_bridge_offload`, `agy_bridge_status`, Sidecar digest reuse, and `tool_result` compaction.
   - **AGY / Claude Code / Amp / Hermes / OpenClaw / fx**: Open a new session — plugins, MCP servers, hooks, and skills are already wired.
2. **Connect Free Web Gemini (3 seconds, one-time)**:
   - Open `chrome://inspect/#remote-debugging` in your signed-in Chrome and toggle it **ON** (reuses your existing Gemini login), **or** run `agy-bridge browser start` for an isolated `:9222` profile.
3. **Verify**:
   ```bash
   agy-bridge doctor
   agy-bridge run "Summarize this repository architecture" --project .
   ```

Installed another coding agent later? Run `agy-bridge setup --hosts auto`. Want a clean rollback? Run `~/.local/share/agy-gemini-bridge/install.sh --uninstall` (preserves all user configs, archives, and telemetry). See [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md).

---

## Sample Local Benchmark Statistics

Actual savings depend on repository size, file lengths, model mix, and session length. As one concrete reference point, below is a local before-vs-after benchmark snapshot recorded on a single multi-repo workstation (`Before`: `15.5h` / `6,504` steps on legacy config; `After`: `11h` continuous overnight coding run / `1,869` AGY steps + concurrent OpenCode V2 session, zero synthetic events, zero downtime). Run `agy-bridge usage --days 7 --show-cost` to measure your own workload.

| Metric | Baseline (Before) | Test Run (After) | Relative Improvement | Mechanism |
| :--- | :---: | :---: | :---: | :--- |
| **Fresh Input Savings Rate (`eta_in`)** | `10.83%` | `26.6% – 30.0%` (`35.8%` ex-TTL) | **`~2.5x – 2.8x`** (`+15.8 to +19.1 pp`) | Zero-step digest replacement + Sidecar pre-warming |
| **Cache Read Savings Rate (`eta_cache`)** | `17.64%` | `42.4% – 43.9%` | **`~2.4x – 2.5x`** (`+24.8 to +26.2 pp`) | Lean context + `<=45s` foreground sync cliff shield |
| **Effective Spend Utilization (`eff_util`)** | `77.4%` | `84.1% – 88.5%` | **`+6.7 to +11.1 pp`** | `0–30s` cache-miss rate dropped to `0.16%` |
| **Large-File Offload Compression** | `26.9x` | `34.3x` | **`+27.5%` denser** | Condensed Markdown + AST symbol line ranges |
| **OpenCode V2 Compaction & Cache Ratio** | `1.0x` (raw) | `10.4x` logs / `18.8x` Sidecar hits | **`-90% to -95%` payload** (`1.67 MiB` across `68` events) | Native `execute.after` compaction + `<2ms` Sidecar hit |
| **Mid-Session Thinking-Switch Cache Busts** | `43%` (`77%` `med->xhigh`) | `0.0%` | **`-100%` relative** | `model_switch_guard` prevents mid-session KV invalidation |
| **Hard-Deny Shell Bypass Rate** | `46.0%` | `0.0%` (`0/9`) | **`-100%` relative** | 1-shot `PostToolUse` overlays replace disruptive denies |
| **Autopilot Background Reliability** | — | `95.9%` (`162/169`, `0` unclosed) | — | Fail-closed circuit breaker & warm-tab reuse |

---

## Supported Coding Agents (All 7 Google AI Ultra Pilot Hosts + AGY + Claude)

| Host | Ultra Pilot | Auto-Wired Integration (`install.sh` / `install.ps1`) | Seamless Capabilities |
| :--- | :---: | :--- | :--- |
| **OpenCode V2** | Yes | `~/.config/opencode/plugins/opencode-agy-bridge` *(zero `opencode.json` edits)* | `<2ms` Sidecar digest hit, in-place log/file compaction, native Code Mode `agy_bridge_offload` & `agy_bridge_status`, live `guard.json` sync |
| **Pi** (`pi-coding-agent`) | Yes | `~/.pi/agent/extensions/agy-gemini-bridge` + `~/.pi/agent/skills/` | Zero-dep native TS/ESM extension: `before_agent_start`, `tool_result` Sidecar hit & compaction, strict JSON Schema `agy_bridge_offload` & `agy_bridge_status` |
| **omp** (`oh-my-pi`) | Yes | `~/.omp/extensions/agy-gemini-bridge` + `~/.omp/agent/skills/` | Shared zero-dep Pi/omp extension (no `@oh-my-pi/*` value-import traps) + skill |
| **Amp** | Yes | `~/.config/amp/settings.json` (`amp.mcpServers`) + `~/.config/amp/skills/` | Idempotent MCP merge (`.bak` preserved) + native Agent Skill |
| **Hermes Agent** | Yes | `~/.hermes/config.yaml` (`mcp_servers`) + `~/.hermes/skills/` | Comment-preserving YAML MCP block (`.bak` preserved) + native Skill |
| **OpenClaw** | Yes | `~/.openclaw/skills/agy-gemini-bridge` + `~/.agents/skills/` | Auto-discovered offload skill + CLI |
| **Vercel fx** | Yes | `~/.fx/skills/agy-gemini-bridge` + `~/.agents/skills/` | Auto-discovered offload skill + CLI |
| **Antigravity (AGY)** | Core | `~/.gemini/config/plugins/agy-gemini-bridge` + `~/.agents/skills/` | Full 5 lifecycle hooks, Zero-Step `PostToolUse` AST/digest overlays, Zero-Restart Hot-MCP |
| **Claude Code** | Core | `~/.claude/settings.json` (4 lifecycle hooks, `.bak` preserved) | Pre/Post tool read-budget guard, log compaction & offload nudges |

---

## How It Works

![Why agy-gemini-bridge v3.2.0](assets/why_agy_bridge_advantages.svg)

1. **Zero-Step In-Place Compaction & Cross-Host `<2ms` Sidecar Cache**:
   - Instead of interrupting your agent with annoying hard errors, `agy-gemini-bridge` intercepts bloated tool outputs in-place: noisy `bash`/`shell` logs (`>8 KiB`) are compacted to `head + failure diagnostics + tail` (full raw output spilled safely to `~/.cache/agy-guard/`), while valid JSON and `diff --git` patches always pass untouched.
   - When reading large files, **AGY, OpenCode V2, Pi, and omp** all share the same SHA-256 pre-warmed digest cache (`bridge_work/04_SNAPSHOTS/digests/by_sha/`) — hitting rich Web Gemini summaries + AST symbol line ranges in **`<2ms`** with zero extra tokens.
2. **Continuous Out-of-Band Swarm Sidecar (`systemd` on Linux / `launchd` on macOS)**:
   - Runs quietly in the background (ON by default; opt out via `--no-autostart`) while you code: pre-warms hot large-file digests on idle Chrome tabs, runs blind diff audits on active git worktrees, and compresses failed command logs offline (`log_compactor.py`, zero LLM calls).
   - Controlled live by `guard.json` — turning `agy-bridge guard mode off` pauses hooks across AGY, OpenCode, Pi, and omp immediately without restarting any app.
3. **Pure-Stdlib Multi-Pool Router, Hot-MCP & Worktree Collaboration**:
   - Routes heavy architecture planning / blind audits to **Web Gemini (`4 Neon / XHigh`)**, fast digests & everyday queries to **Web Gemini (`4 Hydrogen / High`)**, and short triage/log-compress tasks to an optional **local OpenAI-compatible LLM (`:11435`, zero cloud tokens)** — with automatic failover and `<=45s` foreground sync caps so your main agent never crosses the `45-60s` prompt-cache eviction cliff.
   - Includes **Zero-Restart Hot-MCP** (`mcp_shim.py` -> per-epoch UDS `mcp_worker.py` upgraded live via `agy-bridge upgrade`), **Dual-End `AGY_PATCH_V1` Patch Factory**, and **SQLite WAL `collab` worktree board** (with MIT attribution to `mingzi206-gh/GemBridge`).

![System Architecture](assets/architecture.svg)

---

## Everyday Commands

```bash
agy-bridge doctor                         # Read-only health check across all 9 hosts, Chrome, and Sidecar
agy-bridge run "Audit auth flow" --project . --files src/auth.py src/jwt.py
agy-bridge run "Review my changes" --diff --preset wish-audit
agy-bridge usage --days 7 --show-cost     # Realized savings, Wave10 CPT, and Multi-Host Saved breakdown
agy-bridge sidecar status                 # Check background pre-warmer & rate-limit governor
agy-bridge guard mode hybrid|advisory|off # Switch guard behavior live across AGY, OpenCode, Pi & omp
agy-bridge upgrade                        # Zero-restart pull + pre-gate + Hot-MCP worker swap
agy-bridge collab list                    # Parallel git worktree session board (ACTIVE_SESSIONS.md)
```

---

## Security & Privacy

- **100% Local-First, Zero Phone-Home**: No remote telemetry, no cloud proxy servers, zero third-party `pip`/`npm` runtime dependencies.
- **Automatic Secret Redaction (`sanitizer.py`)**: Strips `.env`, private keys, JWT/OAuth/API tokens, proxy credentials, and personal host paths before anything touches a browser tab.
- **Airgap & Private-Repo Guardrails**: Drop `.agy-bridge-policy.toml` (`airgap = true`) in sensitive repositories to hard-block external uploads while keeping local `:11435` LLM and Tier-0 AST compaction active.
- **Safe, Reversible Installs**: Every config edit creates a `.bak.pre-agy-bridge` backup and `--uninstall` cleans only bridge-owned entries.

Read the full security architecture in [SECURITY.md](SECURITY.md).

---

## Documentation & Community

- **Chinese Guide**: [README.zh-CN.md](README.zh-CN.md)
- **One-Click Multi-Host Deployment & Rollback**: [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md)
- **Architecture Deep Dive, 40-Subcommand CLI & `guard.json` Reference**: [docs/ARCHITECTURE_DEEP_DIVE.md](docs/ARCHITECTURE_DEEP_DIVE.md)
- **Wave 10/11 Red-Blue Empirical CPT Research**: [docs/WAVE10_RED_BLUE_UPGRADE_PLAN.md](docs/WAVE10_RED_BLUE_UPGRADE_PLAN.md)
- **Web Gemini Setup & Playbook**: [WEB_GEMINI_SETUP_AND_PLAYBOOK.md](WEB_GEMINI_SETUP_AND_PLAYBOOK.md)
- **Pi & omp Extension Guide**: [plugins/pi-agy-bridge/README.md](plugins/pi-agy-bridge/README.md) · **OpenCode V2 Plugin**: [plugins/opencode-agy-bridge/README.md](plugins/opencode-agy-bridge/README.md)
- **Changelog**: [CHANGELOG.md](CHANGELOG.md) · **Security**: [SECURITY.md](SECURITY.md) · **Contributing**: [CONTRIBUTING.md](CONTRIBUTING.md) · **LLM Index**: [llms.txt](llms.txt)

Credits: Deterministic log compactor and SQLite WAL worktree session board (`collab`) adapted with MIT attribution from `mingzi206-gh/GemBridge` v0.8.0.

**License**: [MIT License](LICENSE) (`Copyright (c) 2026 agy-gemini-bridge contributors`).
