[English](README.md) | [Chinese (zh-CN)](README.zh-CN.md)

# agy-gemini-bridge

[![Release](https://img.shields.io/badge/release-v3.5.0-blue.svg)](CHANGELOG.md)
[![Go Binary](https://img.shields.io/badge/go%20binary-v4.0--alpha2%20(0%20deps)-00ADD8.svg)](#go-single-binary-v40-preview)
[![CI](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.8+ Zero Deps](https://img.shields.io/badge/python-3.8%2B%20stdlib%20only-3776AB.svg)](pyproject.toml)
[![Tests: 1093+ & Go Race](https://img.shields.io/badge/tests-1093%2B%20%2B%20Go%20race-brightgreen.svg)](.github/workflows/ci.yml)
[![Agents: 9 Supported](https://img.shields.io/badge/agents-9%20supported-orange.svg)](#supported-coding-agents)

**Use Web Gemini (including Deep Research, Canvas, Create Image, and `@Skills`) and local models from 9 coding agents without pasting whole repos or burning prompt cache -- zero API keys, zero third-party dependencies.**

`agy-gemini-bridge` keeps your main coding agent focused on writing code while moving heavy codebase exploration, diff audits, Deep Research, Canvas code generation, and noisy test logs out of your main context window. It serves **both solo single-chat users** (via a **6.8 MB zero-dependency Go binary** with zero AGY quota spend) and **heavy concurrent multi-agent teams** (via a 2-tab parallel warm pool, multi-account lease router, `<2ms` Sidecar cache, and optional local OpenAI-compatible models such as `oMLX :9999` on macOS or `:11435` on Linux).

- **Two tracks, one repo**:
  - **Solo / Casual Users**: Drop in the **6.8 MB Go single binary** (`v4.0-alpha2`, zero Python / zero Node / zero `pip`), toggle Chrome Remote Debugging once, and offload directly to your signed-in Web Gemini with **zero AGY quota spent**.
  - **Heavy Concurrent Power Users**: Auto-wire all **9 coding agents** (**OpenCode**, **Pi**, **omp**, **Amp**, **Hermes**, **OpenClaw**, **Vercel fx**, **Antigravity (AGY)**, **Claude Code**) with a 2-tab parallel warm pool (`relay_pool_size=2..8`), P0 foreground seat reservation, multi-account circuit breaker, and `<2ms` Sidecar digest cache.
- **Native Gemini Web Tools from CLI (`v3.6.0+`)**: Trigger `--tool-mode deep_research` (600s timeout floor + verified `## Cited Sources`), `--tool-mode canvas` (auto-exports `.html/.tsx/.py/.svg` artifacts), `--tool-mode create_image`, and SHA-256 pinned `--skill @agy-bridge-auditor` directly from terminal or agent tools.
- **Explicit safety boundaries**: Local secret/path redaction + zero-network `run --preview`, `.agy-bridge-policy.toml` (`airgap = true`) hard-block, `<7ms` Chat-surface guard, and human-approved daily relay (`pack-context -> intake --from-doc -> approve --dispatch`).

[Quick Start](#quick-start) | [Go Single Binary (v4.0)](#go-single-binary-v40-preview) | [Gemini Web Tools & Skills](#gemini-web-native-tools-and-pinned-skills) | [How It Works](#how-it-works) | [Supported Agents](#supported-coding-agents) | [Benchmarks](#benchmarks) | [Security](#security-and-privacy)

---

## Quick Start

Choose the path that fits your workflow:

| Who You Are | Recommended Path | Prerequisites | Time to First Relay |
| :--- | :--- | :--- | :--- |
| **Multi-Agent / Team Developer** *(AGY, Claude Code, OpenCode, Pi, etc.)* | One-line `install.sh` / `install.ps1` (auto-wires all 9 hosts + Sidecar + warm pool) | Python `3.8+`, `git` *(Chrome optional)* | **60 seconds** |
| **Solo / Single-Chat User** *(Minimal footprint, zero AGY quota spend)* | **Go Single Binary (`go/cmd/agy-bridge`)** -- standalone native CDP + MCP + Guard | Go `1.22+` to build *(or prebuilt static binary; 0 Python / 0 Node at runtime)* | **10 seconds** |

### Option 1: One-Line Full Multi-Host Install (Linux / macOS / Windows)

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

### Option 2: 1-Click AI Setup (Paste into Your Coding Agent)

Copy and paste this prompt into Antigravity, Claude Code, OpenCode, Pi, or Codex. It previews changes first, pauses for your confirmation before editing any host config, and verifies health with `agy-bridge doctor` (zero browser cookie or Keychain access):

```text
Install and verify agy-gemini-bridge (release v3.5.0) on my machine:
1. Clone https://github.com/tomato991/agy-gemini-bridge and run `agy-bridge setup --hosts auto --dry-run` (or `./install.sh --dry-run` on macOS/Linux; `.\install.ps1 -DryRun` on Windows) to preview the exact host config files it plans to touch.
2. Pause and wait for my explicit confirmation before writing any config file.
3. After I approve, apply from that same revision, run `agy-bridge doctor` (confirming the bundled stdio MCP server handshake and detected host hooks pass), and print the exact rollback command (`~/.local/share/agy-gemini-bridge/install.sh --uninstall` on macOS/Linux or `.\install.ps1 -Uninstall` on Windows).
```

### 3-Step Activation and First Real Workflow

1. **Reload or open a new agent session**:
   - **OpenCode V2 / Pi / omp**: Run `/reload` (zero edits to `opencode.json`) to register `agy_bridge_offload`, `agy_bridge_status`, `<2ms` Sidecar digest hits, and in-place log compaction.
   - **AGY / Claude Code / Amp / Hermes / OpenClaw / fx**: Open a fresh session -- plugins, MCP servers, hooks, and skills are already wired.
2. **Connect Web Gemini once (optional, 3 seconds)**:
   - Open `chrome://inspect/#remote-debugging` in your signed-in Chrome and toggle it **ON** to reuse your existing login, or run `agy-bridge browser start` for an isolated `:9222` profile.
3. **Verify health and run your first real tasks**:
   ```bash
   agy-bridge doctor                                                  # Check all 9 hosts, Chrome, local LLM, and Sidecar
   agy-bridge run "Audit auth edge cases" --project . --files src/auth.py src/jwt.py
   agy-bridge run "Review my uncommitted diff" --diff --preset wish-audit
   agy-bridge run --tool-mode canvas "Build a single-file latency chart"
   agy-bridge usage --days 7 --show-cost                              # Inspect your own realized token savings
   ```

Installed another agent later? Run `agy-bridge setup --hosts auto`. Want a clean rollback? Run `~/.local/share/agy-gemini-bridge/install.sh --uninstall` (preserves user configs, archives, and telemetry). See [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md).

---

## Go Single Binary (v4.0 Preview)

![Go Single Binary Quickstart and Benchmarks](assets/v400_go_quickstart_and_benchmarks.svg)

The `go/` module (`v4.0.0-alpha2`, **zero third-party Go dependencies**, pure Go stdlib) compiles into a single **`6.8 MB`** (macOS arm64) / **`7.2 MB`** (Linux amd64) binary that runs **100% standalone without Python or Node.js** for core workflows, while falling back cleanly (Strangler-Fig pattern) to the Python suite when you invoke legacy heavy presets.

### Build & Run in 10 Seconds

```bash
# Option A: One-line verified binary installer (macOS / Linux; checks SHA256SUMS.txt)
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install-go.sh | bash
# Or build locally from source with zero external dependencies (5 OS/arch targets incl. Windows .exe):
./install-go.sh --from-source

# Option B: Direct go build
cd go && go build -ldflags="-s -w" -o ~/.local/bin/agy-bridge-go ./cmd/agy-bridge

# 1. Verify environment (Chrome CDP, embedded AGY_DOM_JS v5, local LLM)
agy-bridge-go doctor
agy-bridge-go pools --json

# 2. Solo zero-AGY-quota Web Gemini relay (native Go RFC 6455 CDP + embedded DOM v5)
agy-bridge-go run --preview "Audit src/auth.py"                    # 6.29 ms local secret redaction + SHA-256
agy-bridge-go run --native "Explain the cache invalidation flow"
agy-bridge-go run --native --tool-mode canvas "Build KPI widget"
agy-bridge-go run --native --tool-mode deep_research "Compare Go vs Rust UDS IPC"

# 3. Local-only zero-cloud relay (loopback oMLX :9999 or :11435, SSRF fail-closed)
agy-bridge-go run --local-llm "Summarize these 40 lines of pytest failure output"

# 4. Power-user persistent goroutine warm-pool daemon & fast CLI tools
agy-bridge-go daemon start --pool-size 2                           # AF_UNIX 0o600 warm pool + P0 seat reserve
agy-bridge-go daemon status --json
agy-bridge-go usage --days 7 --json                                # Pure-Go JSONL telemetry aggregation
agy-bridge-go autopilot status --json                              # Atomic guard.json control
agy-bridge-go mcp-server                                           # 7.05 ms stdlib stdio JSON-RPC 2.0 (4 tools)
```

---

## Gemini Web Native Tools and Pinned `@Skills`

![Gemini Web Native CLI Powers](assets/v360_gemini_tools_and_skills_flow.svg)

Drive Gemini Web's built-in interactive tools and verified read-only `@Skills` directly from the CLI or any coding agent -- with **zero extra MCP tools** (fixed 4-tool cap `<= 8`) and strict fail-closed guards (never silently downgrading `--skill` or `--tool-mode` to `local-llm`, `http-api`, or stale response cache):

| Capability | CLI Flag | What It Does Automatically | Local Output |
| :--- | :--- | :--- | :--- |
| **Deep Research** | `--tool-mode deep_research` | Sets `>= 600s` default timeout floor, confirms the research plan once (idempotent `WeakSet`), tracks progress spinners, and extracts external links | `02_OUTBOX/<id>.result.md` with appended `## Cited Sources` |
| **Canvas Code** | `--tool-mode canvas` | Switches 2026 inline `Preview` -> `Code` view, extracts Monaco / DOM code (`<= 512 KiB` cap), and rejects stale Monaco state when no Canvas panel is open | `03_ARCHIVE/<id>/assets/canvas_artifact.{html,tsx,py,svg}` |
| **Create Image** | `--tool-mode create_image` | Opens Gemini Tools menu -> Create Image, waits for image render settle, and downloads generated visuals locally | `03_ARCHIVE/<id>/assets/*.{png,webp}` |
| **Pinned `@Skills`** | `--skill agy-bridge-auditor` | Verifies SHA-256 against `skills/web/*/manifest.json`, triggers Gemini's 2026 `@` mentions panel (`/` fallback), preserves the Skill chip DOM, and appends your prompt | Fail-closed `SKILL_NOT_FOUND` if missing; verified Markdown result |

```bash
# Preview first (zero network, verifies pinned skill SHA-256 & secret redaction)
agy-bridge run --preview --skill agy-bridge-auditor --tool-mode canvas "Audit cache layer"

# Deep Research with automatic plan confirmation and verified cited URLs
agy-bridge run --tool-mode deep_research "Benchmark SQLite WAL vs DuckDB for local agent telemetry"

# Canvas artifact generation (auto-saved under 03_ARCHIVE/<task_id>/assets/)
agy-bridge run --tool-mode canvas "Create an interactive token-budget waterfall HTML chart"

# Invoke any of the 6 bundled read-only Web Skills (accepts slug, @slug, or /slug)
agy-bridge run --skill @agy-bridge-auditor --diff "Blind audit my staged diff"
```

---

## How It Works

![Why agy-gemini-bridge](assets/why_agy_bridge_advantages.svg)

1. **In-Place Log Compaction and `<2ms` Scoped Sidecar Cache**:
   - Native file reads stay untouched so your main coding agent never loses exact code lines for editing; oversized reads emit an advisory offload nudge instead of silent truncation.
   - Noisy build/test logs (`>8 KiB`) are compacted in place to `head + failure diagnostics + tail` (full raw output is preserved under `~/.cache/agy-guard/`; valid JSON and `diff --git` patches pass untouched).
   - **AGY, OpenCode V2, Pi, and omp** share a 4-tuple scoped digest cache (`workspace_hash`, `permission_scope`, `file_sha256`, `read_range`), serving cached summaries and AST line ranges in `<2ms`.
2. **2-Tab Parallel Warm Pool and Multi-Pool Routing**:
   - Runs a persistent warm browser pool (`relay_pool_size=2` by default, configurable `1..8` in `guard.json`) with **P0 foreground seat reservation** (`POOL_RESERVED_FOR_P0`), 25-turn tab recycling, and hung-renderer quarantine so concurrent audits run in parallel without starving foreground work.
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
| **`agy-gemini-bridge`** | Solo single-chat users (6.8 MB Go binary) AND multi-agent coding teams needing context compaction, parallel background reviews, Gemini Web tools, and optional local-only fallback | Cross-platform (macOS, Linux, Windows/WSL2); zero-dep Go binary (`v4.0` preview) + pure Python 3.8+ core; uses your own Web Gemini session (not a hosted API endpoint) or a separately configured local model (`oMLX` / `:11435`). |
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
| **Go v4.0 Single Binary Hot-Path** | **`5.24 - 6.29 ms`** `run --preview` (**`22.7x`**); **`6.56 ms`** `guard` (**`8.2x`**); **`15.55 ms`** `usage` (3.3 MB JSONL); **`11.09 ms`** `pools` | Apple M5 Max (`-ldflags="-s -w"`) vs Python 3.11 stdlib (`142.59 ms` preview / `53.76 ms` guard). Static binary: **`6.8 MB`** macOS arm64 / **`7.2 MB`** Linux amd64, **`0`** third-party deps. |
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
agy-bridge run --tool-mode deep_research "Survey 2026 local LLM quantization methods"
agy-bridge run --tool-mode canvas "Build a clean interactive SVG benchmark page"
agy-bridge run --skill @agy-bridge-auditor --diff "Audit security boundaries"
agy-bridge intel sync --from-doc          # Pull, sanitize, and quarantine-scan external Gemini research into INTEL_INBOX
agy-bridge intel promote <id> --repo .    # Approve an intel card into docs/INTEL_ROADMAP.md (14-day TTL)
agy-bridge daemon status                  # Inspect 2-tab warm browser pool health (p1/p2)
agy-bridge pools --json                   # Probe Chrome CDP, warm pool daemon, and local oMLX :9999 / :11435
agy-bridge usage --days 7 --show-cost     # Realized savings, cache stability, and Multi-Host Saved breakdown
agy-bridge guard mode hybrid|advisory|off # Switch guard behavior live across AGY, OpenCode, Pi, and omp
agy-bridge scheduled pack-context --kind migration --repo .  # Build a redacted prompt for Gemini Agent
agy-bridge scheduled scorecard --days 7   # Check Chat-surface safety and 10-handoff kill-switch status
agy-bridge upgrade                        # Zero-restart pull + pre-gate + Hot-MCP worker swap
```

---

## Security and Privacy

- **Explicit Data Boundary**: Dispatching a task to Web Gemini sends the reviewed, redacted payload through your own local browser session to Google Gemini. For sensitive or private repositories that must never leave your machine, drop `.agy-bridge-policy.toml` (`airgap = true`) in the repo root to hard-block external uploads while keeping local models (`oMLX :9999` / `:11435`) and in-place log compaction active.
- **100% Local-First, Zero Phone-Home**: No remote telemetry, no third-party proxy servers, and zero third-party `pip`/`npm`/Go runtime dependencies. Loopback-only SSRF enforcement blocks non-loopback `--local-url` and CDP endpoints.
- **Automatic Secret Redaction (`sanitizer.py` & Go `cli`)**: Strips `.env`, private keys, JWT/OAuth/API tokens, proxy credentials, and personal host paths before anything touches a browser tab.
- **Safe, Reversible Installs**: Every host config edit writes a `.bak.pre-agy-bridge` backup and `--uninstall` removes only bridge-owned entries. Read the full threat model in [SECURITY.md](SECURITY.md).

---

## Documentation and Credits

- **Chinese Guide**: [README.zh-CN.md](README.zh-CN.md)
- **Benchmarks, Receipts & 100-Point Rubrics**: [docs/benchmarks/README.md](docs/benchmarks/README.md)
- **One-Click Multi-Host Deployment & Go Binary Guide**: [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md)
- **Architecture Deep Dive, CLI & `guard.json` Reference**: [docs/ARCHITECTURE_DEEP_DIVE.md](docs/ARCHITECTURE_DEEP_DIVE.md)
- **Web Gemini Setup & Playbook**: [WEB_GEMINI_SETUP_AND_PLAYBOOK.md](WEB_GEMINI_SETUP_AND_PLAYBOOK.md)
- **Host Plugins**: [Pi / omp Extension](plugins/pi-agy-bridge/README.md) | [OpenCode V2 Plugin](plugins/opencode-agy-bridge/README.md)
- **Project Docs**: [CHANGELOG.md](CHANGELOG.md) | [SECURITY.md](SECURITY.md) | [CONTRIBUTING.md](CONTRIBUTING.md) | [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | [llms.txt](llms.txt)

### Optional macOS Gemini.app Companion

An optional macOS-only AX companion and adapter (`integrations/gemini_app_ext/`, `gemini_app_backend.py`) drives native `Gemini.app` (`com.google.GeminiMacOS`) alongside Web Gemini via `agy-bridge gemini-app ...` (`mode-status`, `conversations`, `models`, `sidebar-filter`, `sidebar-toggle`, `probe-view`, `chat`, `image`, `video`, `agent`, `agent-status`, `task --preset`, `capabilities`, `route`, and `mcp`). It leaves vendored `integrations/geminidock/` untouched.

- **Silent background & honest status**: `image`, `video`, `agent`, and `agent-status` default to dry-run (`--submit` required) and silent AX mode (`--allow-focus` off; no `.activate()` or `CGEvent` without `--allow-focus`), with zero implicit fallback to `gflow-cli`. On `Gemini.app 1.159.5.1849`: `image --submit` reached `SUBMITTED`, `video --format gif --aspect 16:9 --submit` reached `RENDERED` (`local_artifact_path: null`), non-GIF `video --format video` is experimental/dry-run only, and `agent --mode readonly --submit` reached `SUBMITTED` (requires `build-helper` to verify `mounts_folder_mode`; `0700`/`0400` snapshot is not an OS sandbox, `os_sandbox: false`). `TESTED_GEMINI_APP_VERSIONS` remains `("1.153.4",)` and the 120-entry registry remains **21 `LIVE_VERIFIED`**, 38 `SCHEMA_ONLY`, 42 `GUI_CONFIRM_REQUIRED`, 6 `DELEGATED`, 8 `BLOCKED`, and 5 `UNKNOWN`.
- **Security and airgap**: `Gemini.app 1.159.5.1849` runs with `app-sandbox=false`, `automation.apple-events=true`, and `network.server=true`. Redacted `0400` snapshot mounts and external SHA-256 manifests verify only the mounted copy (`readonly_violation` on drift), not the rest of the host or cloud egress. `airgap = true` in `.agy-bridge-policy.toml` hard-blocks bridge-initiated Gemini.app cloud dispatch while keeping loopback local models active.
- **Focus, retries, and inbound MCP**: URL `open-view`/`open-conv` require `--allow-focus` because Gemini.app activates about 2s later. Upstream Task Mode can auto-continue: PR #97 discloses retry telemetry (`upstream_auto_continue`) and `--require-single-dispatch` currently fails closed (`single_dispatch_unavailable`); the PR-3 single-dispatch wrapper is planned. The optional read-only MCP pilot (`ping`, `get_capabilities` cap 50, `read_public_receipt` <=32 KiB) is not yet registered and requires manual **Settings > Connected Apps** setup with `AllowFullFileAccess: false` (abort if forced `true`).

Details: [Gemini.app Integration Roadmap](docs/GEMINI_APP_INTEGRATION_ROADMAP.md) | [`gemini_app_ext` README](integrations/gemini_app_ext/README.md).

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

### Optional Antigravity CLI status line

With the Go binary on your PATH, add this to Antigravity CLI settings:

```json
{
  "statusLine": {
    "type": "command",
    "command": "agy-bridge statusline",
    "stack_with_default": true
  }
}
```

The status line is read-only. It uses host-supplied quota and context fields,
displays locally cached bridge data when available, and never dispatches work.
`[offload]` is a hint, not a routing decision. For optional estimated savings, set
`AGY_BRIDGE_STATUSLINE_USAGE_CACHE` to a private, precomputed
`agy-bridge usage --json` snapshot. Missing data appears as `?`.

When upgrading the plugin, restart any already-running compatibility MCP worker
that reuses an explicitly configured runtime directory or epoch file. The
attachment policy runs in the worker and does not retroactively patch live processes.
