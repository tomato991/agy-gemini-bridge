[English](README.md) | [Chinese (zh-CN)](README.zh-CN.md)

# agy-gemini-bridge

[![Release](https://img.shields.io/badge/release-v3.2.0-blue.svg)](CHANGELOG.md)
[![CI](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.8+ Zero Deps](https://img.shields.io/badge/python-3.8%2B%20stdlib%20only-3776AB.svg)](pyproject.toml)
[![Tests: 921 Offline](https://img.shields.io/badge/tests-921%20offline-brightgreen.svg)](.github/workflows/ci.yml)
[![Agents: 9 Supported](https://img.shields.io/badge/agents-9%20supported-orange.svg)](#supported-coding-agents-all-7-google-ai-ultra-pilot-hosts--agy--claude)

**Automatically slash redundant AI coding-agent context bloat & cache waste — zero API keys, zero third-party dependencies, zero config edits.**

`agy-gemini-bridge` cuts redundant AI coding-agent context bloat across **9 coding agents** — including **all 7 Google AI Ultra 30-day pilot agents** (**OpenCode**, **Pi**, **omp**, **Amp**, **Hermes**, **OpenClaw**, **Vercel fx**) plus **Antigravity (AGY)** and **Claude Code** — preserving native file-read output by default while compacting noisy build/test logs in-place, serving `<2ms` scoped Sidecar digests, and routing heavy exploration and blind code audits to your existing **Web Gemini** browser session or an optional local OpenAI-compatible LLM (`127.0.0.1:11435` on Linux or auto-discovered loopback `oMLX :9999` on macOS, zero cloud tokens).

[60-Second Install](#60-second-one-line-install) · [Benchmarks & Telemetry](#benchmarks--empirical-telemetry) · [9 Supported Agents](#supported-coding-agents-all-7-google-ai-ultra-pilot-hosts--agy--claude) · [How It Works](#how-it-works) · [Security & Privacy](#security--privacy) · [Deep Dive](docs/ARCHITECTURE_DEEP_DIVE.md)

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

## Benchmarks & Empirical Telemetry

Actual savings vary by repository size, file lengths, model mix, and session cadence. The tables below pair an **objective 100-point scoring matrix** (usable across any context-offload coding-agent tool) with our latest frozen observational runs (not causal A/B tests; a same-host paired `>=3` active workdays / `>=300` tasks evaluation is pending). Measure your own workload anytime with `agy-bridge usage --days 7 --show-cost`.

### Latest Observational Telemetry

| Summary Dimension | Post-PR #65 Soak (`3.70h`, `337f344`) | Full-Day Rollup (`22.15h`, `2026-12-13`) | `v3.2.0` Local Reference (`11.0h`) |
| :--- | :--- | :--- | :--- |
| **Sample Scope & Mix** | `2,403` AGY steps (`2,209` App + `194` CLI, `39` sess); `153` tasks (`126` Web / `23` AST / `4` loopback `oMLX`) | `11,046` AGY steps (`10,017` App + `1,029` CLI, `121` sess); `536` tasks (includes pre-fix hours) | `1,869` AGY steps (`90` sess) + `68` OpenCode V2 interceptions; `167` tasks |
| **Realized Savings (Full-Scope)** | **`-28.22%`** fresh input (`7.74M` offloaded / `19.68M` billed; `-32.84%` ex-TTL); **`-34.40%`** cache (`+300.12M`); `Read clawback 14.1K` | **`-17.52%`** fresh input (`21.20M` / `99.81M`; `-20.94%` ex-TTL); **`-25.53%`** cache (`+913.70M`); `Read clawback 67.0K` | **`-26.6%`** fresh input (`-35.8%` ex-TTL); **`-42.4%`** cache (`+193.12M`); `-90.3%` noisy OpenCode logs |
| **Latency, Cache & Reliability** | `p50 17.48s` / `p95 28.19s`; `cache_hit 96.68%`; `expired_redo=0` & `queue_wait=0`; `U_bridge 66.67%`; `sidecar_hit 79.09%`; `0` `:11435` mis-probes; `18/19` runs ok (`1` 360s Web timeout) | `p50 16.25s` / `p95 26.89s`; `cache_hit 96.39%`; `expired_redo=0` & `queue_wait=0`; `U_bridge 65.25%`; `sidecar_hit 85.96%` (`300/349`); `0` unclosed/mismatch | `0.0%` thinking-switch bust (`model_switch_guard`); `0.16%` active miss; `95.9%` autopilot done (`0` unclosed) |

### Objective 100-Point Evaluation Scoring Matrix

Designed to prevent vanity benchmarks (such as raw single-call compression ratios or dropping failed runs). Any context-offload tool can be scored on the same 5 pillars; **hard caps** prevent gaming one metric at the expense of cache stability or statistical rigor:

| Evaluation Pillar | Weight | Objective Criteria & Anti-Gaming Hard Gates | `337f344` (`3.70h`) Score |
| :--- | :---: | :--- | :---: |
| **1. Realized Context Savings** | **30 pts** | Full-scope `eta_in` after `Read clawback` (`>=30%` = 18, `>=25%` = 15, `>=18%` = 11) + `eta_cache` (`>=35%` = 12, `>=25%` = 9). Single-call compression ratios and `ex-TTL` alone score `0`. | **`24 / 30`** (`28.22%` = 15; `34.40%` = 9) |
| **2. Prompt-Cache Safety** | **25 pts** | Bridge-caused `mid_zero` (`expired_redo + queue_wait` `0%` = 12) + `eff_util` (`>=85%` = 8) + `cache_hit` (`>=95%` = 5). **Hard cap**: if bridge-caused `mid_zero > 2%`, total score caps at `<= 60`. | **`25 / 25`** (`0` / `0`; `87.21%`; `96.68%`) |
| **3. Adoption, Hit Rate & Latency** | **20 pts** | `p95 <= 30s` (8, `<=45s` = 5, `>45s` = 0) + `U_bridge >= 65%` (6) + `sidecar_hit >= 75%` (6). Exposes `guard_bypass`/`silent_heavy` leaks and idle background waste. | **`20 / 20`** (`28.19s`; `66.67%`; `79.09%`) |
| **4. Reliability & Accounting** | **15 pts** | `unclosed = 0` & `mismatches = 0` (5) + `err_rate <= 2%` (6, `<=6%` = 4, `>10%` = 0) + unified App+CLI / synthetic-excluded ledger (4). Dropping failures disqualifies the run. | **`13 / 15`** (`0/0` = 5; `5.26%` = 4; ledger = 4) |
| **5. Causal & Quality Closure** | **10 pts** | Same-host paired/holdout (`>=3` active workdays & `>=300` tasks) proving net `eta_net` (5) + `wave15a_canary_gate` quality closure (5). **Hard cap**: max `90/100` (`Provisional`) until closed. | **`0 / 10`** *(Pending: `COLLECTING`)* |
| **Total** | **100 pts** | **Operational Score (`P1-P4`: `82 / 90`) + Causal/Quality (`P5`: `0 / 10`)** | **`82 / 100` (`Provisional`)** |

> Full scoring bands, raw numerators/denominators, pre-Wave-15 `72h` Linux reference, exclusion rules, **Gemini Agent Integration 100-Point Scorecard (`A1-A4`, `agy-bridge scheduled scorecard --days 7`)**, and reproducible CLI commands live in **[docs/benchmarks/README.md](docs/benchmarks/README.md)**.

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
| **Antigravity (AGY)** | Core | `~/.gemini/config/plugins/agy-gemini-bridge` + `~/.agents/skills/` | Full 5 lifecycle hooks, non-destructive large-read nudges, in-place noisy log compaction, unified Desktop App + CLI usage tracking, Zero-Restart Hot-MCP |
| **Claude Code** | Core | `~/.claude/settings.json` (4 lifecycle hooks, `.bak` preserved) | Pre/Post tool read-budget guard, log compaction & offload nudges |

---

## How It Works

![Why agy-gemini-bridge v3.2.0](assets/why_agy_bridge_advantages.svg)

1. **Non-Destructive Read Nudges, In-Place Log Compaction & Scoped `<2ms` Sidecar Cache**:
   - By default, `agy-gemini-bridge` preserves native file-read output intact (emitting advisory offload nudges on oversized reads instead of hard denials or silent file-read overwrites) while compacting noisy `bash`/`shell` logs (`>8 KiB`) in-place to `head + failure diagnostics + tail` (raw output spilled safely to `~/.cache/agy-guard/`; valid JSON and `diff --git` patches always pass untouched).
   - **AGY, OpenCode V2, Pi, and omp** share a **4-tuple scoped Sidecar digest cache** (`workspace_hash`, `permission_scope`, `file_sha256`, `read_range`) under `bridge_work/04_SNAPSHOTS/digests/` — serving Web Gemini summaries + AST line ranges in **`<2ms`** with workspace and range isolation.
2. **Continuous Out-of-Band Swarm Sidecar (`systemd` on Linux / `launchd` on macOS)**:
   - Autostart is ON by default (opt out via `--no-autostart`) and focuses on active git worktree blind diff audits, active dirty-file digests, and offline zero-LLM failed-log compaction (`log_compactor.py`). Idle Chrome tab prefetch (`sidecar_idle_prefetch`) defaults to **OFF** (`false`) so Sidecar stays out of the way of foreground browser sessions unless explicitly enabled.
   - Controlled live by `guard.json` — running `agy-bridge guard mode off` pauses hooks across AGY, OpenCode, Pi, and omp immediately without restarting any app.
3. **Pure-Stdlib Multi-Pool Router, Hot-MCP, Unified Usage & Worktree Collaboration**:
   - Routes heavy architecture planning / blind audits to **Web Gemini (`4 Neon / XHigh`)**, fast digests & everyday queries to **Web Gemini (`4 Hydrogen / High`)**, and short triage/log-compress tasks to an optional **local OpenAI-compatible LLM** (`:11435` on Linux or auto-discovered loopback `oMLX :9999` on macOS, with per-endpoint health isolation and automatic macOS `ego-browser` relay support) — applying a `<=45s` foreground sync latency budget to keep turns under the `45-60s` prompt-cache eviction cliff (subject to natural idle TTL between turns).
   - Tracks unified **Antigravity Desktop App + CLI** consumption in `agy-bridge usage`, and includes **Zero-Restart Hot-MCP** (`mcp_shim.py` -> per-epoch UDS `mcp_worker.py` upgraded live via `agy-bridge upgrade`), **Dual-End `AGY_PATCH_V1` Patch Factory**, and **SQLite WAL `collab` worktree board** (with MIT attribution to `mingzi206-gh/GemBridge`).

![System Architecture](assets/architecture.svg)

---

## Everyday Commands

```bash
agy-bridge doctor                         # Read-only health check across all 9 hosts, Chrome, and Sidecar
agy-bridge run "Audit auth flow" --project . --files src/auth.py src/jwt.py
agy-bridge run "Review my changes" --diff --preset wish-audit
agy-bridge usage --days 7 --show-cost     # Realized savings, Wave10 CPT, and Multi-Host Saved breakdown
agy-bridge sidecar status                 # Check background Sidecar & rate-limit governor
agy-bridge guard mode hybrid|advisory|off # Switch guard behavior live across AGY, OpenCode, Pi & omp
agy-bridge upgrade                        # Zero-restart pull + pre-gate + Hot-MCP worker swap
agy-bridge collab list                    # Parallel git worktree session board (ACTIVE_SESSIONS.md)
```

---

## Security & Privacy

- **100% Local-First, Zero Phone-Home**: No remote telemetry, no cloud proxy servers, zero third-party `pip`/`npm` runtime dependencies.
- **Automatic Secret Redaction (`sanitizer.py`)**: Strips `.env`, private keys, JWT/OAuth/API tokens, proxy credentials, and personal host paths before anything touches a browser tab.
- **Airgap & Private-Repo Guardrails**: Drop `.agy-bridge-policy.toml` (`airgap = true`) in sensitive repositories to hard-block external uploads while keeping local LLM (`:11435` / macOS loopback `oMLX :9999`) and Tier-0 AST compaction active.
- **Safe, Reversible Installs**: Every config edit creates a `.bak.pre-agy-bridge` backup and `--uninstall` cleans only bridge-owned entries.

Read the full security architecture in [SECURITY.md](SECURITY.md).

---

## Documentation & Community

- **Chinese Guide**: [README.zh-CN.md](README.zh-CN.md)
- **Benchmarks & Empirical Telemetry Ledger**: [docs/benchmarks/README.md](docs/benchmarks/README.md)
- **One-Click Multi-Host Deployment & Rollback**: [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md)
- **Architecture Deep Dive, 40-Subcommand CLI & `guard.json` Reference**: [docs/ARCHITECTURE_DEEP_DIVE.md](docs/ARCHITECTURE_DEEP_DIVE.md)
- **Wave 10/11 Red-Blue Empirical CPT Research**: [docs/WAVE10_RED_BLUE_UPGRADE_PLAN.md](docs/WAVE10_RED_BLUE_UPGRADE_PLAN.md)
- **Web Gemini Setup & Playbook**: [WEB_GEMINI_SETUP_AND_PLAYBOOK.md](WEB_GEMINI_SETUP_AND_PLAYBOOK.md)
- **Pi & omp Extension Guide**: [plugins/pi-agy-bridge/README.md](plugins/pi-agy-bridge/README.md) · **OpenCode V2 Plugin**: [plugins/opencode-agy-bridge/README.md](plugins/opencode-agy-bridge/README.md)
- **Changelog**: [CHANGELOG.md](CHANGELOG.md) · **Security**: [SECURITY.md](SECURITY.md) · **Contributing**: [CONTRIBUTING.md](CONTRIBUTING.md) · **LLM Index**: [llms.txt](llms.txt)

Credits: Deterministic log compactor and SQLite WAL worktree session board (`collab`) adapted with MIT attribution from `mingzi206-gh/GemBridge` v0.8.0.

**License**: [MIT License](LICENSE) (`Copyright (c) 2026 agy-gemini-bridge contributors`).
