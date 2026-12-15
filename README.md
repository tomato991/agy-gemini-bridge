[English](README.md) | [Chinese (zh-CN)](README.zh-CN.md)

# agy-gemini-bridge

[![Release](https://img.shields.io/badge/release-v3.5.0-blue.svg)](CHANGELOG.md)
[![CI](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.8+ Zero Deps](https://img.shields.io/badge/python-3.8%2B%20stdlib%20only-3776AB.svg)](pyproject.toml)
[![Tests: 1084 Offline](https://img.shields.io/badge/tests-1084%20offline-brightgreen.svg)](.github/workflows/ci.yml)
[![Agents: 9 Supported](https://img.shields.io/badge/agents-9%20supported-orange.svg)](#supported-coding-agents)

**Use Web Gemini and local models from 9 coding agents without pasting whole repos or burning prompt cache -- zero API keys, zero third-party Python dependencies.**

`agy-gemini-bridge` keeps your main coding agent focused on writing code while moving heavy codebase exploration, diff audits, and noisy test logs out of your main context window. It works across **macOS, Linux, and Windows (WSL2)** using your existing signed-in Web Gemini browser session or an optional local OpenAI-compatible model (`oMLX :9999` on macOS or `:11435` on Linux) when you want traffic to stay 100% local.

- **9 coding agents, 60-second setup**: Auto-wires **OpenCode**, **Pi**, **omp**, **Amp**, **Hermes**, **OpenClaw**, **Vercel fx**, **Antigravity (AGY)**, and **Claude Code** on a pure Python 3.8+ standard-library core.
- **2-tab parallel warm browser pool**: Keeps 2 Web Gemini tabs ready by default (`relay_pool_size=2`) so independent audits run concurrently instead of queuing behind one tab.
- **Non-destructive log compaction and `<2ms` Sidecar cache**: Preserves native file reads intact, trims noisy shell/test logs (`>8 KiB`) in place, and serves workspace-scoped digests in under `2ms`.
- **Explicit safety boundaries and human-approved daily relay**: Redacts secrets and host paths locally before any browser dispatch, hard-blocks uploads in `.agy-bridge-policy.toml` (`airgap = true`) repos, runs a `<7ms` Chat-surface guard, and gates external scheduled tasks behind `pack-context -> intake --from-doc -> approve --dispatch`.

[Quick Start](#quick-start) | [How It Works](#how-it-works) | [Where It Fits](#where-it-fits) | [Supported Agents](#supported-coding-agents) | [Benchmarks](#benchmarks) | [Security](#security-and-privacy)

---

## Quick Start

**Prerequisites**: Python `3.8+` (zero `pip` or `npm` dependencies for the core), `git`, and Linux / macOS / Windows (or WSL2). Chrome `147+` is optional -- local log compaction, AST indexing, and local-model routing work immediately without a browser.

```bash
# Linux / macOS / WSL2 -- auto-detects installed agents and enables background Sidecar
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash

# Preview with zero writes, wire all 7 Google AI Ultra pilot hosts, or skip autostart:
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --dry-run
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --hosts ultra
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --no-autostart
```

```powershell
# Windows 10/11 (PowerShell 5.1+ / 7+ -- zero pip/setuptools required)
irm https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.ps1 | iex
```

### 1-Click AI Setup (Paste into Your Coding Agent)

Copy and paste this prompt into Antigravity, Claude Code, OpenCode, Pi, or Codex. It previews changes first, pauses for your confirmation before editing any host config, and verifies health with `agy-bridge doctor` (zero browser cookie or Keychain access):

```text
Install and verify agy-gemini-bridge (release v3.5.0) on my machine:
1. Clone https://github.com/tomato991/agy-gemini-bridge at tag `v3.5.0` and run `agy-bridge setup --hosts auto --dry-run` (or `./install.sh --dry-run` on macOS/Linux; `.\install.ps1 -DryRun` on Windows) to preview the exact host config files it plans to touch.
2. Pause and wait for my explicit confirmation before writing any config file.
3. After I approve, apply from that same revision, run `agy-bridge doctor` (confirming the bundled stdio MCP server handshake and detected host hooks pass), and print the exact rollback command (`~/.local/share/agy-gemini-bridge/install.sh --uninstall` on macOS/Linux or `.\install.ps1 -Uninstall` on Windows).
```

### 3-Step Activation and First Real Workflow

1. **Reload or open a new agent session**:
   - **OpenCode V2 / Pi / omp**: Run `/reload` (zero edits to `opencode.json`) to register `agy_bridge_offload`, `agy_bridge_status`, `<2ms` Sidecar digest hits, and in-place log compaction.
   - **AGY / Claude Code / Amp / Hermes / OpenClaw / fx**: Open a fresh session -- plugins, MCP servers, hooks, and skills are already wired.
2. **Connect Web Gemini once (optional, 3 seconds)**:
   - Open `chrome://inspect/#remote-debugging` in your signed-in Chrome and toggle it **ON** to reuse your existing login, or run `agy-bridge browser start` for an isolated `:9222` profile.
3. **Verify health and run a real scoped audit**:
   ```bash
   agy-bridge doctor                                                  # Check all 9 hosts, Chrome, local LLM, and Sidecar
   agy-bridge run "Audit auth edge cases" --project . --files src/auth.py src/jwt.py
   agy-bridge run "Review my uncommitted diff" --diff --preset wish-audit
   agy-bridge usage --days 7 --show-cost                              # Inspect your own realized token savings
   ```

Installed another agent later? Run `agy-bridge setup --hosts auto`. Want a clean rollback? Run `~/.local/share/agy-gemini-bridge/install.sh --uninstall` (preserves user configs, archives, and telemetry). See [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md).

---

## How It Works

![Why agy-gemini-bridge](assets/why_agy_bridge_advantages.svg)

1. **In-Place Log Compaction and `<2ms` Scoped Sidecar Cache**:
   - Native file reads stay untouched so your main coding agent never loses exact code lines for editing; oversized reads emit an advisory offload nudge instead of silent truncation.
   - Noisy build/test logs (`>8 KiB`) are compacted in place to `head + failure diagnostics + tail` (full raw output is preserved under `~/.cache/agy-guard/`; valid JSON and `diff --git` patches pass untouched).
   - **AGY, OpenCode V2, Pi, and omp** share a 4-tuple scoped digest cache (`workspace_hash`, `permission_scope`, `file_sha256`, `read_range`), serving cached summaries and AST line ranges in `<2ms`.
2. **2-Tab Parallel Warm Pool and Multi-Pool Routing**:
   - Runs a persistent warm browser pool (`relay_pool_size=2` by default, configurable `1..8` in `guard.json`) so two independent research or blind-audit jobs execute in parallel without `POOL_BUSY` serialization.
   - Routes deep architecture reviews and large diffs to Web Gemini (`4 Neon / XHigh`), routine digests to fast Web Gemini (`4 Hydrogen / High`), and short triage or log compression to an optional local OpenAI-compatible server (`oMLX :9999` on macOS or `:11435` on Linux).
3. **Gemini Agent Safety Guard and Human-Approved Daily Dev Relay**:
   - Every Web Gemini browser turn runs a `<7ms` Chat-surface preflight guard (`0` observed surface breaches) so routine bridge prompts never accidentally consume separate Gemini Agent Task quota.
   - Ships 6 pinned read-only Web Skills under `skills/web/` (`agy-bridge-auditor`, `migration-evidence-packer`, `upstream-fix-tracer`, `workspace-acceptance-extractor`, `paper-anatomy-extractor`, `tech-breakthrough-radar`), an explicit human-in-the-loop relay (`pack-context -> intake --from-doc -> approve --dispatch`) backed by a 10-handoff kill-switch scorecard (`agy-bridge scheduled scorecard --days 7`), and the proactive research-to-execution intel bus (`agy-bridge intel sync -> promote` into `docs/INTEL_ROADMAP.md`).
4. **Background Sidecar, Zero-Restart Hot-MCP, and Worktree Coordination**:
   - Optional background Sidecar (`launchd` on macOS / `systemd --user` on Linux; opt out with `--no-autostart`) refreshes active dirty-file digests and incremental worktree blind audits, and pauses live across all hosts via `agy-bridge guard mode off`.
   - Includes zero-restart Hot-MCP (`agy-bridge upgrade` swaps worker code without dropping open agent sessions) and a pure-stdlib SQLite WAL worktree session board (`agy-bridge collab list`).

![System Architecture](assets/architecture.svg)

---

## Where It Fits

Different tools solve different jobs. Here is how `agy-gemini-bridge` compares by category so you can pick the right tool for your setup:

| Category | Best Fit | Setup and Trade-offs |
| :--- | :--- | :--- |
| **`agy-gemini-bridge`** | Multi-agent coding workflows needing context compaction, parallel background reviews, and optional local-only fallback | Cross-platform (macOS, Linux, Windows/WSL2); pure Python 3.8+ core; uses your own Web Gemini session (not a hosted API endpoint) or a separately configured local model (`oMLX` / `:11435`). |
| **macOS Gemini Desktop Wrappers** | Quick background delegation from a Mac when you already use the native macOS Gemini desktop app | Lower setup friction for single-OS Mac workflows; tied to macOS and native desktop app behavior rather than cross-platform multi-agent hooks or in-place log compaction. |
| **Paid API-Key Routers / Gateways** | Production apps or teams needing a managed HTTP API endpoint, per-key metering, and SLA guarantees | Standard OpenAI/Gemini API compatibility; requires paid provider API keys and per-token billing rather than reusing a personal browser subscription. |

---

## Supported Coding Agents

Covers **all 7 Google AI Ultra pilot coding agents** plus **Antigravity (AGY)** and **Claude Code**:

| Coding Agent | Auto-Wired Integration (`install.sh` / `install.ps1`) | Included Capabilities |
| :--- | :--- | :--- |
| **OpenCode V2** | `~/.config/opencode/plugins/opencode-agy-bridge` *(zero `opencode.json` edits)* | `<2ms` Sidecar digest hit, in-place log compaction, native `agy_bridge_offload` and `agy_bridge_status`, live `guard.json` sync |
| **Pi** (`pi-coding-agent`) | `~/.pi/agent/extensions/agy-gemini-bridge` + `~/.pi/agent/skills/` | Zero-dep TS/ESM extension (`before_agent_start`, `tool_result` Sidecar hit and compaction, offload tools) |
| **omp** (`oh-my-pi`) | `~/.omp/extensions/agy-gemini-bridge` + `~/.omp/agent/skills/` | Shared zero-dep Pi/omp extension + Agent Skill |
| **Amp** | `~/.config/amp/settings.json` (`amp.mcpServers`, `.bak` preserved) + Skill | Idempotent MCP registration + native Agent Skill |
| **Hermes Agent** | `~/.hermes/config.yaml` (`mcp_servers`, comment-preserving `.bak`) + Skill | Idempotent YAML MCP block + native Agent Skill |
| **OpenClaw** | `~/.openclaw/skills/agy-gemini-bridge` + `~/.agents/skills/` | Auto-discovered offload skill + CLI |
| **Vercel fx** | `~/.fx/skills/agy-gemini-bridge` + `~/.agents/skills/` | Auto-discovered offload skill + CLI |
| **Antigravity (AGY)** | `~/.gemini/config/plugins/agy-gemini-bridge` + `~/.agents/skills/` | 5 lifecycle hooks, non-destructive read nudges, in-place log compaction, unified Desktop App + CLI usage ledger, Hot-MCP |
| **Claude Code** | `~/.claude/settings.json` (4 lifecycle hooks, `.bak` preserved) | Pre/Post tool read-budget guard, log compaction, and offload nudges |

---

## Benchmarks

Actual savings depend on repository size, file lengths, model mix, and session cadence. We report **full-scope observational metrics** (never single-call vanity multipliers and never dropping failed tasks) and publish an open **100-point anti-gaming evaluation rubric** so any context-offload tool can be audited on the same denominators:

| Observed Metric | Measured Result | Scope and Denominator |
| :--- | :--- | :--- |
| **Realized Fresh-Input Savings** | **`17.5% - 28.2%`** | Full-scope fresh input tokens saved after deducting re-read clawback across multi-session observational runs (`2,403` to `11,046` AGY steps); **not** a causal A/B test. |
| **Cache-Read Reduction & Stability** | **`25.5% - 34.4%`** avoided; **`96.4% - 96.7%`** prompt-cache hit | Cache hit rate measures prompt-cache stability (`0` bridge-caused cache resets), distinct from realized token savings. Scoped Sidecar lookups return in **`<2ms`** (`79% - 86%` hit rate). |
| **2-Tab Parallel Warm Pool** | **`32.3s`** wall time for 2 concurrent tasks | Live 2-way concurrent run: Task A (`23.6s` on `p1`, SPA reset) + Task B (`31.7s` on `p2`) overlapped cleanly with zero `POOL_BUSY` queueing (`p50 ~17s / p95 ~28s` steady-state Web relay). |
| **Chat-Surface Guard & 100-Point Rubric** | **`<7ms`** preflight (`0` breaches); **`82 / 100`** *(Provisional)* | `p50 4.0ms / p95 9.0ms` on macOS (`136` preflights) and `p50 6.1ms` on Linux (`51` preflights). Rubric caps total score at `90/100` until a multi-day paired holdout closes. |

> Full raw numerators, denominators, commit receipts, multi-day Linux reference runs, the complete **100-point Context-Offload Scoring Matrix**, the **100-point Gemini Agent Scorecard (`A1-A4`)**, and reproducible CLI commands live in **[docs/benchmarks/README.md](docs/benchmarks/README.md)**. Measure your own workload anytime with `agy-bridge usage --days 7 --show-cost`.

---

## Everyday Commands

```bash
agy-bridge doctor                         # Read-only health check across all 9 hosts, live MCP stdio handshake, Chrome, and Sidecar
agy-bridge run --preview "Audit auth" --project . --files src/auth.py  # Zero-network pre-dispatch preview (files, redactions, tokens, airgap)
agy-bridge run "Audit auth edge cases" --project . --files src/auth.py src/jwt.py
agy-bridge run "Review my uncommitted diff" --diff --preset wish-audit
agy-bridge intel sync --from-doc          # Pull, sanitize, and quarantine-scan external Gemini research into INTEL_INBOX
agy-bridge intel promote <id> --repo .    # Approve an intel card into docs/INTEL_ROADMAP.md (14-day TTL)
agy-bridge daemon status                  # Inspect 2-tab warm browser pool health (p1/p2)
agy-bridge usage --days 7 --show-cost     # Realized savings, cache stability, and Multi-Host Saved breakdown
agy-bridge guard mode hybrid|advisory|off # Switch guard behavior live across AGY, OpenCode, Pi, and omp
agy-bridge scheduled pack-context --kind migration --repo .  # Build a redacted prompt for Gemini Agent
agy-bridge scheduled scorecard --days 7   # Check Chat-surface safety and 10-handoff kill-switch status
agy-bridge upgrade                        # Zero-restart pull + pre-gate + Hot-MCP worker swap
```

---

## Security and Privacy

- **Explicit Data Boundary**: Dispatching a task to Web Gemini sends the reviewed, redacted payload through your own local browser session to Google Gemini. For sensitive or private repositories that must never leave your machine, drop `.agy-bridge-policy.toml` (`airgap = true`) in the repo root to hard-block external uploads while keeping local models (`oMLX :9999` / `:11435`) and in-place log compaction active.
- **100% Local-First, Zero Phone-Home**: No remote telemetry, no third-party proxy servers, and zero third-party `pip`/`npm` runtime dependencies.
- **Automatic Secret Redaction (`sanitizer.py`)**: Strips `.env`, private keys, JWT/OAuth/API tokens, proxy credentials, and personal host paths before anything touches a browser tab.
- **Safe, Reversible Installs**: Every host config edit writes a `.bak.pre-agy-bridge` backup and `--uninstall` removes only bridge-owned entries. Read the full threat model in [SECURITY.md](SECURITY.md).

---

## Documentation and Credits

- **Chinese Guide**: [README.zh-CN.md](README.zh-CN.md)
- **Benchmarks, Receipts & 100-Point Rubrics**: [docs/benchmarks/README.md](docs/benchmarks/README.md)
- **One-Click Multi-Host Deployment & Rollback**: [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md)
- **Architecture Deep Dive, CLI & `guard.json` Reference**: [docs/ARCHITECTURE_DEEP_DIVE.md](docs/ARCHITECTURE_DEEP_DIVE.md)
- **Web Gemini Setup & Playbook**: [WEB_GEMINI_SETUP_AND_PLAYBOOK.md](WEB_GEMINI_SETUP_AND_PLAYBOOK.md)
- **Host Plugins**: [Pi / omp Extension](plugins/pi-agy-bridge/README.md) | [OpenCode V2 Plugin](plugins/opencode-agy-bridge/README.md)
- **Project Docs**: [CHANGELOG.md](CHANGELOG.md) | [SECURITY.md](SECURITY.md) | [CONTRIBUTING.md](CONTRIBUTING.md) | [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | [llms.txt](llms.txt)

If this fits your coding workflow, a star on GitHub helps other developers discover it.

### Credits (Code Adapted)

- **[GemBridge](https://github.com/mingzi206-gh/GemBridge)** (`v0.8.0`, MIT): Deterministic log compactor (`log_compactor.py`) and SQLite WAL worktree session board (`collab_sessions.py`).
- **[GeminiDock-Win](https://github.com/zj895168-SHEEP/geminidock-win)** (`de497b7`, MIT): Gemini Web fallback selectors and composer state markers (`gemini_dom_js.py`, `web_relay.py`).
- Full upstream copyright notices and MIT license texts are preserved in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

### Related Gemini Ecosystem Projects & Design References

Thank you to the open-source Gemini developer community whose projects explore complementary designs and helped sharpen our ergonomics (none of the repositories below are dependencies of `agy-gemini-bridge`):

- **[hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock)** (MIT): Native macOS `Gemini.app` background CLI/MCP delegation and doctor diagnostics ergonomics.
- **[xsser/agx](https://github.com/xsser/agx)** (MIT): Antigravity/Gemini Web access gateway and 1-Click AI Setup onboarding ergonomics.
- **[Sword-New-New/Gemini-Bridge](https://github.com/Sword-New-New/Gemini-Bridge)** (MIT): Browser-extension cloud-to-local MCP bridge and clear pre-dispatch approval/preview UX.
- **[mingzi206-gh/GemBridge](https://github.com/mingzi206-gh/GemBridge)** (MIT): Cloud-to-local Remote MCP (`/mcp` + OAuth 2.1) gateway for Gemini Web.
- **[jamubc/gemini-mcp-tool](https://github.com/jamubc/gemini-mcp-tool)** & **[tkaufmann/claude-gemini-bridge](https://github.com/tkaufmann/claude-gemini-bridge)** (MIT): Official Gemini CLI MCP wrappers and Claude Code delegation hooks.

**License**: [MIT License](LICENSE) (`Copyright (c) 2026 agy-gemini-bridge contributors`).
