# Architecture Deep Dive, CLI & Configuration Reference (`agy-gemini-bridge`, v3.2.0)

This document holds the full engineering reference extracted from the main [README.md](../README.md): Mermaid system diagrams, 7-folder bus specification, two-lane concurrency & streaming resilience, 40-subcommand CLI reference, `guard.json` schema, environment variables, cross-platform internals, and troubleshooting.

---

## 1. System Architecture & 7-Folder Relay Bus

![System Architecture](../assets/architecture.svg)

```mermaid
flowchart LR
    subgraph HOSTS["9 Supported Coding Agents"]
        H1["AGY CLI (5 Hooks + Hot-MCP)"]
        H2["OpenCode V2 (Native Server Plugin + Code Mode Tools)"]
        H3["Pi & omp (Zero-Dep Native Extension)"]
        H4["Claude Code (4 Hooks) / Amp & Hermes (MCP) / OpenClaw & fx (Skills)"]
    end

    subgraph ENGINE["Core Python 3.8+ Engine (Pure Stdlib)"]
        GUARD["Trigger Engine, Zero-Step Read Guard & AST Ranges"]
        SIDECAR["Swarm Sidecar Co-Processor (P1 Diff/Log + P2 Hot Digest)"]
        AUTO["Autopilot, Two-Lane Pool & 3-Tier Routing"]
        SAN["sanitizer.py (Secret Redaction & Airgap Policy)"]
        ANA["analytics.py & usage_report.py (CPT + Multi-Host Telemetry)"]
    end

    subgraph BUS["7-Folder Relay Bus (~/.local/share/agy-gemini-bridge/bridge_work)"]
        B0["00_STATE, 01_INBOX, 02_OUTBOX, 03_ARCHIVE, 04_SNAPSHOTS, 05_SCHEDULED, 06_GEM_SLOTS"]
    end

    subgraph CHAN["Execution Channels (--mode auto)"]
        CH1["1. Web Gemini Existing Chrome (browser-harness / CDP)"]
        CH2["2. Local OpenAI-Compatible Sentinel (:11435, 0 cloud tokens)"]
        CH3["3. Tier-0 Local AST & Zero-LLM Log Compactor (<5ms)"]
        CH4["4. Optional HTTP API / Offline Bundle / github-mcp / rclone Drive"]
    end

    HOSTS --> GUARD --> AUTO --> SAN --> B0 --> CHAN
    SIDECAR --> B0
    SIDECAR --> CHAN
    AUTO --> ANA
```

| Folder / Transport | Contents & Purpose |
| :--- | :--- |
| `00_STATE/` | `PROTOCOL.md`, `LEASE.json`, `LEASES/<taskId>.json`, `MANIFEST.json`, `sync_queue.jsonl`, `swarm_sidecar/state.json`, `collab_sessions.db` |
| `01_INBOX/` | `<taskId>.md` sanitized task briefs (read-only for Web Gemini) |
| `02_OUTBOX/` | `<taskId>.result.md` (atomic `.tmp` -> rename) or `<taskId>.partial.md`, plus `<taskId>_assets/` |
| `03_ARCHIVE/` | `<taskId>/<taskId>.result.md` archived by `collect` / `run` / `watch` |
| `04_SNAPSHOTS/` | `digests/by_sha/<sha16>.json` shared across AGY, OpenCode, Pi & omp (`<2ms` hit), plus isolated `_tasks/<taskId>/<repo>/` snapshots |
| `05_SCHEDULED/` | `SCHEDULED_TEMPLATES.md` for Web Gemini cloud Scheduled Actions |
| `06_GEM_SLOTS/` | 5 fixed-ID `.txt` slots for optional `rclone copyto` Gem binding |
| Data-Plane Transports | `--transport inline` (`<= 48 KiB`), `hybrid-single-bundle` (`<= 16 KiB` small files inlined + single merged upload), `github-mcp` |

---

## 2. Zero-Restart Hot-MCP, Parallel Streaming & Patch Factory

![Zero-Restart Hot-MCP and Dual-End AGY_PATCH_V1 Factory](../assets/hot_mcp_and_patch_factory.svg)

- **Zero-Restart Hot-MCP (`mcp_shim.py` -> `mcp_worker.py` -> `agy-bridge upgrade`)**: A frozen `118`-line stdio shim keeps the MCP handshake alive across upgrades over `0o600` per-epoch Unix sockets (`<=103`-byte macOS safe). `agy-bridge upgrade` validates code (`py_compile` + `<1 ms` ping pre-gate), flips `active_epoch.json`, drains old workers via `SIGUSR1`, and rolls back automatically on failure (`PREV_HEAD`).
- **Dual-End Git Co-Maintenance (`patch_factory.py` + `patch_applier.py`)**: Routes disjoint leaf work (`<=90 KB` AST stubs, `--preset wish-patch`) via `AGY_PATCH_V1` anchored diffs applied deterministically across 3 tiers (`Exact` -> `AST symbol` -> `git merge-file`) with anti-lazy-elision checks (`LAZY_ELISION_REJECTED`), CRLF/BOM preservation, symlink-parent containment, and `.agy-bridge-policy.toml` private-remote / RFC1918 / `airgap` hard-blocks.
- **Parallel Worktree Collaboration (`collab_sessions.py`)**: Pure stdlib SQLite WAL session board (`ACTIVE_SESSIONS.md`) and `.worktrees/<task>` manager (MIT attribution to `mingzi206-gh/GemBridge` v0.8.0).

![Multi-Tab Parallel Relay and Mid-Stream Grace](../assets/parallel_streaming_flow.svg)

![Two-Lane Model Routing and Quota Separation](../assets/routing_quota_matrix.svg)

| Lane / Tier | Model & Thinking | Default Timeout | Scope & Concurrency |
| :--- | :--- | ---: | :--- |
| **Heavy Lane** | `4 Neon` / `XHigh` | `360s`–`900s` | `repo_planning`, `architecture`, `blind-audit` (`>=400L`), `--files`, `--diff` (`max_heavy_tabs=2` / account) |
| **Fast Lane** | `4 Hydrogen` / `High` | `240s` | `digest`, `read-digest`, `log-compress`, Sidecar `p1_audit` / `p2_digest`, everyday Q&A (elastic slots) |
| **Local Sentinel** | `127.0.0.1:11435` OpenAI-compatible | `30s`–`60s` | Zero-cloud triage/extract/log-compress (`local_4b_triage_only=true`) + instant Web outage fallback |
| **Tier-0 Local** | Pure Python AST + `log_compactor.py` | `<1s` | Zero-LLM symbol-to-line-range indexes & framework-aware failure log compaction |

---

## 3. Full CLI Reference

Global flags before or after subcommands: `--bridge-root <dir>`, `--remote <rclone_remote>`, `--no-sync`. Standalone telemetry alias: `bridge-usage`.

| Command | Category | Purpose & Key Flags |
| :--- | :--- | :--- |
| `setup` | Setup | Wire hosts, write `guard.json`, init bus, run `doctor` (`--mode`, `--hosts auto\|all\|ultra\|csv`, `--wave11-defaults`, `--browser-policy`, `--offline`, `--dry-run`, `--force`) |
| `doctor` | Diagnostics | Strictly read-only checks: Python, `PATH`, version lockstep, stale MCPs, multi-host hooks, `guard.json`, browser channels, Gemini HTTPS (`--offline`, `--json`) |
| `run` / `ask` | Offload | Offload prompt/files/diff (`--project`, `--files`, `--diff`, `--type`, `--preset`, `--model`, `--thinking`, `--mode`, `--compact`, `--bg`, `--source`, `--timeout`) |
| `usage` | Telemetry | Pure-token & CPT ledger (`--days`, `--hours`, `--since`, `--until`, `--today`, `--show-cost`, `--format json`) including `Wave10 CPT` and `Multi-Host Saved` |
| `sidecar` | Background | Out-of-band Swarm Sidecar co-processor (`start`, `stop`, `status`, `once`, `watch-swarm`) |
| `guard` | Guard Ops | Manage `agy-guard` (`status`, `funnel`, `mode`, `browser-policy`, `sensitivity`, `everyday`, `install`, `uninstall`, `test-prompt`, `reset-env`) |
| `browser` | Browser | Inspect/authorize Chrome 147+ (`status`, `connect --wait-allow 60`, `start`, `stop`) |
| `upgrade` | Hot-MCP | Staged `git pull --ff-only`, pre-gate checks, zero-restart epoch worker swap (`--dry-run`, `--skip-pull`, `--json`) |
| `jobs` / `autopilot` | Async Jobs | Manage async jobs (`list`, `status`, `wait`, `cancel`, `handoff`) and toggle autopilot (`on`, `off`, `status`) |
| `pools` / `presets` | Routing | Inspect multi-pool readiness (`pools`) and list 6 wish-driven prompt presets (`presets`) |
| `collab` | Worktrees | SQLite WAL `ACTIVE_SESSIONS.md` board & `.worktrees/<task>` manager (`start`, `report`, `finish`, `list`, `render`, `wt`) |
| `patch-apply` / `factory` / `land` | Patches | Deterministic `AGY_PATCH_V1` apply (`--verify`), parallel worktree factory (`--spec`), and sequential landing |
| `analytics` / `stats` / `gc` | Reports & GC | Generate Zero-CDN HTML dashboards & X-thread drafts (`analytics`), cumulative stats, and archive/telemetry pruning (`gc`) |
| `lint` / `eval-context` | Quality | Enforce 11 structural invariants (`lint`) and run blinded context ablation (`eval-context`) |
| `daemon` / `fanout` / `handoff` | Advanced | Manage `WarmPoolDaemon` (`daemon`), parallel batch execution (`fanout`), and structured `HANDOFF.md` export |
| `pack` / `relay` / `submit` / `pull-doc` / `collect` / `watch` | Low-Level Bus | Manual 7-folder bus operations, clipboard/Docs recovery, and optional `rclone` Drive `sync-worker` / `mount` / `umount` |

---

## 4. Configuration Reference (`guard.json` & Environment Variables)

Recommended production `~/.config/agy-gemini-bridge/guard.json` (applied automatically by `install.sh` / `--wave11-defaults`):

```json
{
  "autopilot": true,
  "mode": "hybrid",
  "browser_policy": "existing-first",
  "trigger_sensitivity": "balanced",
  "zero_step_read_guard": true,
  "zero_step_ast_min_bytes": 16384,
  "zero_step_extreme_deny_bytes": 122880,
  "sync_max_wait_s": 45.0,
  "context_handoff_soft_cap_tokens": 180000,
  "model_switch_guard": true,
  "compact_hook_nudges": true,
  "output_discipline_guard": true,
  "local_4b_triage_only": true,
  "default_everyday_model": "4 Hydrogen",
  "wave10_holdout_pct": 15,
  "local_llm_auto": true,
  "local_llm_url": "http://127.0.0.1:11435/v1/chat/completions",
  "max_parallel_tabs": 4,
  "max_heavy_tabs": 2,
  "launch_pace_seconds": 3.0,
  "warm_tabs_max": 4
}
```

| Environment Variable | Effect |
| :--- | :--- |
| `AGY_GEMINI_BRIDGE_ROOT` / `AGY_BRIDGE_REPO_ROOT` | Override `bridge_work` root or repository checkout path |
| `AGY_BRIDGE_TELEMETRY_DIR` | Override local telemetry directory |
| `AGY_BRIDGE_GUARD_MODE` / `AGY_BRIDGE_BROWSER_POLICY` | Override `guard.json` mode or browser policy |
| `AGY_BRIDGE_MAX_PARALLEL_TABS` / `AGY_BRIDGE_MAX_HEAVY_TABS` | Override Web Gemini tab concurrency (`1..12`, default `4` / `2` heavy) |
| `AGY_BRIDGE_NO_LAUNCH` | Force `existing-only` with zero browser spawns (`1`) |
| `AGY_BRIDGE_SKIP_SERVICE_ACTIVATE` | Stage systemd/launchd files without calling `systemctl`/`launchctl` (`1`) |
| `AGY_DISABLE_BRIDGE_GUARD_HOOK` | Temporarily bypass `agy_guard.py` hook evaluation (`1`) |
| `AGY_BRIDGE_SYNTHETIC` | Tag test runs as synthetic so real telemetry stays clean (`1`) |

---

## 5. Cross-Platform Notes & Troubleshooting

- **Linux & WSL2**: Full feature parity including Hot-MCP UDS worker, `WarmPoolDaemon`, and default-ON `systemd --user` autostart (`agy-bridge-sidecar.service` + `agy-bridge-telemetry.timer`).
- **macOS**: Pure Bash 3.2 / BSD installer, zero-`Popen` `ctypes` process probing, `<=103`-byte `AF_UNIX` path fallback, and default-ON `launchd` LaunchAgents (`~/Library/LaunchAgents/com.agy-bridge.{sidecar,telemetry}.plist`).
- **Native Windows 10/11**: Zero-`pip` `.cmd` wrappers in `%USERPROFILE%\.local\bin`, `msvcrt` file locking, automatic marked `shutil.copytree` fallback when symlink privileges (`WinError 1314`) are absent, and stdio MCP (`mcp_server.py`). For Hot-MCP UDS & background sidecar on Windows, run `install.sh` inside WSL2.
- **Common Troubleshooting**:
  - **Chrome 147+ Allow prompt**: Open `chrome://inspect/#remote-debugging`, toggle it ON, then run `agy-bridge browser connect --wait-allow 60` and click **Allow** (or run `agy-bridge browser start` for an isolated `:9222` Chrome profile).
  - **`HTTP 302 -> /sorry/index` or `HTTP 429`**: Switch to a clean residential proxy/VPN egress IP and re-run `agy-bridge doctor` (never bypass CAPTCHAs automatically).
  - **Disable autostart anytime**: Linux `systemctl --user disable --now agy-bridge-sidecar.service agy-bridge-telemetry.timer`; macOS `launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.agy-bridge.{sidecar,telemetry}.plist`.
  - **Clean uninstall**: `~/.local/share/agy-gemini-bridge/install.sh --uninstall` (Windows: `.\install.ps1 -Uninstall`) removes all bridge links/hooks/services while preserving `bridge_work/`, `telemetry/`, `guard.json`, and unrelated host settings.
