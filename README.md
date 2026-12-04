# agy-gemini-bridge

[![Release](https://img.shields.io/badge/release-v2.10.1-blue.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB.svg)](https://www.python.org/)
[![Platform: Linux | macOS](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey.svg)](#8-cross-platform-support-linux--macos)
[![Tests: Offline Suite](https://img.shields.io/badge/tests-offline%20suite-brightgreen.svg)](#11-repository-module-map-testing--contributing)

Offload heavy repository reading, multi-document planning, blind code audits, deep research, and everyday technical reasoning from **Antigravity (AGY) CLI/IDE** (or Claude Code / terminal agents) to **Web Gemini** inside your existing Chrome session — or an optional local sentinel model on `127.0.0.1:11435` (zero cloud tokens) — and return only a condensed Markdown report (roughly an order of magnitude smaller in our own dogfooding) so your coding agent stays fast and lean.

## Table of Contents

1. [Why `agy-gemini-bridge` & Measured Impact](#1-why-agy-gemini-bridge--measured-impact)
2. [System Architecture & Diagrams](#2-system-architecture--diagrams)
3. [2-Minute Quickstart & Dependencies](#3-2-minute-quickstart--dependencies)
4. [Browser Modes, Chrome 147+ Setup & Execution Channels](#4-browser-modes-chrome-147-setup--execution-channels)
5. [AGY CLI Plugin, Native MCP Tools, Slash Commands & Hook Lifecycle](#5-agy-cli-plugin-native-mcp-tools-slash-commands--hook-lifecycle)
6. [Installation (`./install.sh`) & Full CLI Reference](#6-installation-installsh--full-cli-reference)
7. [Configuration Reference (`guard.json` & Environment Variables)](#7-configuration-reference-guardjson--environment-variables)
8. [Cross-Platform Support (Linux & macOS)](#8-cross-platform-support-linux--macos)
9. [Troubleshooting](#9-troubleshooting)
10. [Security & Privacy Guarantees](#10-security--privacy-guarantees)
11. [Repository Module Map, Testing & Contributing](#11-repository-module-map-testing--contributing)
12. [Docs & MIT License](#12-docs--mit-license)

---

## 1. Why `agy-gemini-bridge` & Measured Impact

Reading multiple large files, exploring whole repositories, running blind audits, researching external docs, or iterating long RFCs directly inside an agent session inflates input context to **hundreds of thousands of tokens per step**, exhausting premium agent quota across multi-turn conversations.

`agy-gemini-bridge` enforces **quota separation**:
- **Execution Quota (AGY CLI/IDE)**: Surgical file edits (`agy-fast-cli`), targeted unit tests, and Git commits.
- **Context & Reasoning Quota (Web Gemini / Local 4B)**: Whole-repo ingestion, multi-doc planning, blind audits, Deep Research, Canvas drafting, Python-sandbox CSV/log analysis, and everyday Q&A — returning only a condensed `03_ARCHIVE/<taskId>/<taskId>.result.md` summary back to AGY.

### Measured Impact (Dogfooding Snapshots)

These figures reflect our own day-to-day usage rather than a public benchmark suite, and illustrate typical order-of-magnitude gains. Run `agy-bridge usage --days 14` on your own workspace for locally measured telemetry.

#### Snapshot 1: Blind Self-Audit (Dogfooding)

We ran the bridge's blind-audit workflow against core repository modules and returned only the condensed audit report to the coding session:

| Metric | Observed Magnitude |
| :--- | ---: |
| Offloaded Scope | Core Python modules (~200 KB of source) |
| Raw Context Offloaded | ~60K tokens |
| Condensed Audit Report Returned | ~14 KB (~4K tokens) |
| **Context Compression** | **~15x smaller** |
| **Single-Pass Input Saved** | **~55K tokens** |
| Defects Caught | Multiple real defects, all resolved |

Because the coding agent only keeps the condensed report in subsequent turns, multi-turn sessions avoid repeating the full source context several times over.

#### Snapshot 2: Auto-Trigger Recall Across Classifier Presets

Backtested on several thousand real user prompts from private dogfooding history (with automated banners and subagent briefs filtered out):

| Preset / Stage | Non-Trivial Recall | Behavior Profile |
| :--- | ---: | :--- |
| Initial Heuristics | ~14% | Initial single-pass keyword matching |
| **`balanced`** *(default)* | **~33%** | Precision-first multi-signal intent + structural pressure scoring (~2.4x gain over initial heuristics) |
| `proactive` | ~35% | Earlier triggering for multi-doc planning & action prompts with the same safety exemptions |

> Because this backtest corpus is private and tuned for precision-first nudging, treat these figures as directional rather than a reproducible benchmark suite.

---

## 2. System Architecture & Diagrams

### Diagram 1: System Architecture

![System Architecture](assets/architecture.png)

<details>
<summary>Mermaid Architecture Source</summary>

```mermaid
flowchart TB
    subgraph AGY["AGY CLI / IDE Host"]
        HOOKS["5 Lifecycle Hooks: SessionStart, PreInvocation, PreToolUse, PostToolUse, Stop"]
        MCP["4 Eager MCP Tools: bridge_autopilot, bridge_run, bridge_jobs, bridge_usage"]
    end

    subgraph CORE["Core Python 3.8+ Engine - Stdlib Only"]
        GUARD["agy_guard.py - Trigger Engine & Read Budget"]
        AUTO["autopilot.py - Background Jobs & 3-Tier Routing"]
        SAN["sanitizer.py - Exclusions & Secret Redaction"]
        CLI["bridge.py / dx_ops.py - CLI, Pack, Relay, Setup, Doctor"]
        ANA["analytics.py - Telemetry, Funnel & Zero-CDN HTML"]
    end

    subgraph BUS["7-Folder Relay Bus: ~/.local/share/agy-gemini-bridge/bridge_work"]
        S0["00_STATE - LEASE.json, MANIFEST.json, .bridge.lock"]
        S1["01_INBOX - Sanitized Task Briefs"]
        S2["02_OUTBOX - .result.md or .partial.md"]
        S3["03_ARCHIVE - Condensed Results & Assets"]
        S4["04_SNAPSHOTS - Sanitized Code & Diffs"]
        S5["05_SCHEDULED - Cloud Scheduled Templates"]
        S6["06_GEM_SLOTS - 5 Fixed-ID Gem .txt Slots"]
    end

    subgraph CHANNELS["Execution Channels"]
        C1["Existing Chrome via browser-harness or CDP"]
        C2["Isolated Chrome CDP at 127.0.0.1:9222"]
        C3["ego-browser / WarmPoolDaemon UDS Pool"]
        C4["Local 4B Sentinel 127.0.0.1:11435 <= 10K chars"]
        C5["Optional Google Drive Bus via rclone"]
    end

    HOOKS --> GUARD
    MCP --> AUTO
    GUARD --> AUTO
    AUTO --> CLI
    CLI --> SAN
    CLI --> ANA
    SAN --> BUS
    CLI --> BUS
    BUS --> CHANNELS
    S6 -. "rclone copyto in-place" .-> C5
```

</details>

#### 7-Folder Relay Bus Layout

Default local root: `~/.local/share/agy-gemini-bridge/bridge_work` (override via `AGY_GEMINI_BRIDGE_ROOT` or `--bridge-root`).

| Folder | Contents & Purpose |
| :--- | :--- |
| `00_STATE/` | `PROTOCOL.md`, `LEASE.json` (`idle` / `agy` / `gemini`), `LEASES/<taskId>.json` (scoped parallel leases), `MANIFEST.json` (task ledger & `estimated_saved_tokens`), `sync_queue.jsonl`, `.bridge.lock` (`fcntl.flock`) |
| `01_INBOX/` | `<taskId>.md` sanitized task briefs written by AGY (read-only for Web Gemini) |
| `02_OUTBOX/` | `<taskId>.result.md` (atomic `.tmp` -> rename) or `<taskId>.partial.md` on mid-stream timeout, plus optional `<taskId>_assets/` |
| `03_ARCHIVE/` | `<taskId>/<taskId>.result.md` and archived artifacts after `collect` / `run` / `watch` |
| `04_SNAPSHOTS/` | `<repo>/` (or `_tasks/<taskId>/<repo>/` for isolated parallel `run` / `fanout` tasks) sanitized `SNAPSHOT.md` and `LATEST_DIFF.patch` (never raw `.git/` or secrets) |
| `05_SCHEDULED/` | `SCHEDULED_TEMPLATES.md` for Web Gemini cloud Scheduled Actions |
| `06_GEM_SLOTS/` | 5 fixed-filename `.txt` slots synced in-place via `rclone copyto` to keep Drive File IDs constant for one-time Gem binding (`01_PROTOCOL.txt`, `02_ACTIVE_TASK.txt`, `03_CODE_SNAPSHOT.txt`, `04_LATEST_DIFF.txt`, `05_CONTEXT_EXTRA.txt`; slots `02..05` reset on `collect` & `unlock`) |

---

### Diagram 2: End-to-End Request, Offload & Timeout Recovery Sequence

![End-to-End Offload Workflow](assets/workflow.png)

<details>
<summary>Mermaid Sequence Source</summary>

```mermaid
sequenceDiagram
    participant U as User
    participant A as AGY CLI / IDE
    participant G as Guard Hook
    participant B as bridge.py / sanitizer.py
    participant C as Chrome Relay
    participant F as 7-Folder Bus

    U->>A: Submit prompt (planning, audit, or everyday Q&A)
    A->>G: PreInvocation event (JSON stdin)
    G->>G: Trigger Engine + session_ctx pressure check
    G-->>A: Role-aware nudge (4 Neon/XHigh or 4 Hydrogen/High)
    A->>B: bridge_run or agy-bridge run (project, files, diff)
    B->>B: sanitizer.py strips secrets, host paths & binary files
    B->>F: Acquire scoped lease & write 01_INBOX + 04_SNAPSHOTS
    B->>C: Open background tab (CDP session_id), select model/thinking, upload sequentially

    alt Normal Completion
        C->>C: Stream DOM Markdown in 20 KiB chunks
        C-->>B: Complete Markdown response
        B->>F: Write 02_OUTBOX/<taskId>.result.md atomically -> collect to 03_ARCHIVE
    else Mid-Stream Timeout (WebRelayTimeoutError)
        C-->>B: Raise WebRelayTimeoutError with partial Markdown & chat_url
        B->>F: Save partial output to 02_OUTBOX/<taskId>.partial.md & persist .chat_url sidecar
        Note over U,F: Recover via Export to Docs + pull-doc --latest --collect OR Copy + submit --clipboard
    end

    B-->>A: Return condensed result path & summary
    A->>F: Read ONLY 03_ARCHIVE/<taskId>/<taskId>.result.md
    A->>U: Apply surgical edits, run targeted tests & commit
```

</details>

---

### Diagram 3: Trigger Engine & Role Routing

![Trigger Engine & 3-Tier Role Routing](assets/trigger_routing.png)

<details>
<summary>Mermaid Flowchart Source</summary>

```mermaid
flowchart TD
    IN["Raw User Prompt"] --> UNWRAP["Unwrap USER_REQUEST blocks & Markdown blockquotes"]
    UNWRAP --> L0{"Layer-0 Exemptions: Worker briefs, bot banners, trivial local ops, slash commands?"}
    L0 -- "Yes" --> SKIP["No Nudge - Local Execution"]
    L0 -- "No" --> CLAUSE["Split clauses - exclude local git-only and negated clauses"]
    CLAUSE --> SCORE["Weighted intent scoring across clauses and whole prompt"]
    SCORE --> BONUS["Add structural and session read-pressure signals"]
    BONUS --> SENS{"Apply trigger_sensitivity preset"}
    SENS -- "conservative" --> TIER
    SENS -- "balanced" --> TIER
    SENS -- "proactive" --> TIER
    SENS -- "Below threshold or pure light edit anchor" --> SKIP

    TIER{"Matched Tier & Intent"}
    TIER -- "repo_planning / architecture / blind-audit / heavy" --> NEON["Tier 1: 4 Neon / XHigh - Strict doc read budget if repo_planning"]
    TIER -- "everyday Q&A / open_consult_everyday / execution writing" --> HYDRO["Tier 2: 4 Hydrogen / High - Default everyday & prose/code"]
    TIER -- "Optional manual override" --> CARBON["Tier 3: 4 Carbon / Low - Fast conceptual Q&A"]

    NEON --> POLICY{"Check browser_policy"}
    HYDRO --> POLICY
    CARBON --> POLICY
    POLICY -- "existing-only / existing-first (default)" --> NUDGE["Nudge-Only PreInvocation - Optional existing_attached_bg_dispatch if enabled"]
    POLICY -- "warm-pool + live daemon + safe everyday" --> BG["Speculative background pre-dispatch via WarmPoolDaemon"]
```

</details>

#### Role-Aware 3-Tier Routing & `trigger_sensitivity` Presets

| Tier | Model & Thinking | Default Timeout | Scope |
| :--- | :--- | ---: | :--- |
| **Deep Plan & Audit** | `4 Neon` / `XHigh` or `High`, `4 Carbon` / `High` or `XHigh`, or any `XHigh` *(falls back `XHigh -> Extra High -> High` in Web Gemini UI)* | `360s` | `repo_planning` across resolved `files=[...]`, `architecture`, `blind-audit`, `--files`, `--diff`, deep-thinking reviews, and concise final verdicts |
| **Everyday & Execution** *(default)* | `4 Hydrogen` / `High` (or `4 Neon` at `Low`/`Medium`) | `240s` | Everyday Q&A, comparisons, `open_consult_everyday`, `research` (without `files`/`diff`), `content-draft`, `design-canvas`, `data-analysis` |
| **Lightweight Manual Override** | `4 Carbon` / `Low` | `180s` | Optional manual override (`--model "4 Carbon"`) for fast conceptual Q&A |

| `trigger_sensitivity` | Behavior |
| :--- | :--- |
| `conservative` | Triggers only on explicit offload requests or the heaviest prompts; skips inferred everyday triggers |
| **`balanced`** *(default)* | Precision-first calibration for multi-doc planning, architecture audits, and everyday technical consults |
| `proactive` | Earlier triggering for planning and action-heavy prompts while preserving Layer-0 & light-edit exemptions |

---

## 3. 2-Minute Quickstart & Dependencies

Get your first working offload in 4 commands:

```bash
# 1. Clone the repository
git clone https://github.com/tomato991/agy-gemini-bridge.git ~/.local/share/agy-gemini-bridge && cd ~/.local/share/agy-gemini-bridge

# 2. Install CLI symlinks, AGY plugin/skill, and safe browser_policy defaults
./install.sh

# 3. Verify Python, PATH, plugin/skill mount, browser channels, and Gemini reachability
agy-bridge doctor

# 4. Run your first repo offload in one line (auto-generates title, works locally without rclone)
agy-bridge run "Explain this repo" --project .
```

If `~/.local/bin` is not on your `PATH`, `./install.sh` prints the exact `export PATH="$HOME/.local/bin:$PATH"` line to add to your shell profile.

### Dependencies Matrix

| Capability | Requirement | Notes |
| :--- | :--- | :--- |
| Core CLI (`setup`, `doctor`, `pack`, `submit`, `collect`, `analytics`, `guard`, `usage`) & local `:11435` | **Python 3.8+** only | Pure stdlib; zero third-party Python packages, zero Node.js, zero `rclone` needed |
| Automated Web Gemini relay (`--mode browser-harness` / `--mode cdp`) | **`browser-harness`** or **Playwright** (`pip install playwright`) | Needed for automated browser driving; `--mode bundle` works with zero browser dependencies |
| Warm Ego Lite Tab Pool (`--mode ego-browser` / `daemon`) | **`ego-browser`** (Ego Lite v2.2.1+) | **Optional acceleration layer** — not required. Only used when `browser_policy=warm-pool` or `--mode ego-browser`. Falls back to `browser-harness` automatically if unavailable. ~2-6x faster relay latency when active. On Linux, prefer `browser-harness` as the stable default; the warm pool is best suited for macOS or dedicated headless Linux servers. |
| Cross-machine Drive bus (`06_GEM_SLOTS/`) & `pull-doc` | **`rclone`** (optional) | Only needed when passing `--remote`, `--with-drive`, `pull-doc`, or `mount` |

---

## 4. Browser Modes, Chrome 147+ Setup & Execution Channels

### Persistent `browser_policy` Controls

Set during `./install.sh --browser-policy ...`, `agy-bridge setup --browser-policy ...`, or anytime via `agy-bridge guard browser-policy <policy>` (persisted in `~/.config/agy-gemini-bridge/guard.json`; overridable via `AGY_BRIDGE_BROWSER_POLICY` or `AGY_BRIDGE_NO_LAUNCH=1`):

| Policy | Behavior | Warm `EgoBrowser` Daemon | Best For |
| :--- | :--- | :--- | :--- |
| **`existing-only`** | Reuses your already-running Chrome (`browser-harness` / CDP) only; forbids launching isolated Chrome or `ego-browser` | Blocked (`auto_warm_daemon=False`) | Users with Chrome open (`./install.sh --browser-policy auto` selects this when Chrome or `browser-harness` is detected) |
| **`existing-first`** *(default)* | Prefers existing Chrome (`browser-harness` / CDP) first; `PreInvocation` stays nudge-only with zero background Chrome launches | Off (`auto_warm_daemon=False`) | Safe cross-machine default when Chrome may not be running yet |
| **`warm-pool`** *(optional)* | Enables persistent `WarmPoolDaemon` pre-warmed tabs and speculative background pre-dispatch for safe everyday prompts. **~2-6x faster** than `browser-harness` (measured: ~10-11s vs ~12-65s) because the Gemini page is pre-loaded and kept warm. Runs a separate Chrome for Testing window; fully compatible with `existing-first` fallback — if the warm pool is unhealthy or the daemon is stopped, relay automatically falls back to `browser-harness` without user intervention. | Opt-in (`auto_warm_daemon=True`) | High-frequency unattended `/bridge on` background offload, or any workload where relay latency matters |

### Chrome 147+ Existing-Browser Setup (`browser-harness` & CDP)

1. In Chrome 147+, open `chrome://inspect/#remote-debugging` and enable remote debugging.
2. Inspect channel state (read-only): `agy-bridge browser status`.
3. If `browser-harness` reports `browser_ready: false`, `permission_blocked`, or HTTP `403`, authorize once:
   ```bash
   agy-bridge browser connect --wait-allow 60
   ```
   Click **Allow** in Chrome; `browser-harness` retains the authorized connection (`ready_for_relay=true`).

### Multi-Tab Parallel Relay & Smart 6-Slot Scheduler (`v2.9.0`–`v2.9.1`)

`agy-gemini-bridge` replaces single-tab serialization with an explicit-session, multi-tab parallel scheduler across concurrent AGY conversations and `fanout` runs:

- **Explicit CDP `session_id` Without Focus Stealing**: `relay_via_browser_harness()` creates a background tab (`Target.createTarget(..., background=True)`), attaches directly via `Target.attachToTarget(..., flatten=True)` to obtain an explicit `session_id`, and routes every CDP call (`Page`, `DOM`, `Runtime.evaluate`) to that `session_id` with `Emulation.setFocusEmulationEnabled` and `Page.setWebLifecycleState("active")`. Existing user tabs are never foreground-stolen; `Target.detachFromTarget` and `Target.closeTarget` clean up only the task-owned tab in `finally:`. Set `AGY_BRIDGE_LEGACY_SINGLE_TAB=1` (or `max_parallel_tabs=1`) to force legacy single-tab switching if needed.
- **Per-Task Snapshot Isolation**: Concurrent `agy-bridge run` / `fanout` tasks isolate project snapshots under `04_SNAPSHOTS/_tasks/<taskId>/<repo>/` (cleaned up in `finally:`) rather than sharing a mutable `04_SNAPSHOTS/<repo>/` directory, preventing cross-task `SNAPSHOT.md` / `LATEST_DIFF.patch` collisions.
- **Deadlock-Free Two-Tier Slot Pool & Decoupled Background Queue**:
  - Up to **`max_parallel_tabs = 6`** concurrent browser tabs (clamped `[1, 8]`, `00_STATE/browser_slots/slot_0..slot_{K-1}.lock`) run in parallel.
  - Heavy tasks (`4 Neon` or `XHigh`) are capped at **`max_heavy_tabs = 4`** (clamped `[1, max_parallel_tabs]`, `heavy_0..heavy_{H-1}.lock`). Heavy tasks always acquire a heavy lane **first**, then a standard slot—and immediately release the heavy fd if all standard slots are busy—eliminating lock-order deadlocks.
  - The background job queue is decoupled up to **`max_concurrent_bg_jobs = 12`** (clamped `[1, 16]`), letting queued jobs stage cleanly while tabs rotate.
- **Cross-Process Global Launch Pacer & Adaptive Circuit Breaker**:
  - `launch_pace_seconds = 1.5` (clamped `[0.0, 10.0]`, `launch_pacer.lock` / `launch_pacer.json`) spaces tab launches across all processes with small bounded jitter to avoid simultaneous Gemini burst spikes.
  - `circuit_breaker.json` automatically halves effective tab capacity (down to `CIRCUIT_BREAKER_MIN_TABS = 2`) with a `30s` cooldown on HTTP `429` / anti-bot challenges or `2` consecutive relay errors, and steps capacity back up after `5` consecutive successes or `900s` decay.
- **15s Fast-Fail, 120s Async Promotion & `.chat_url` Sidecar Recovery**:
  - `bridge_run` polls saturated slot pools for up to `15s` (`AGY_BRIDGE_LOCK_FAST_FAIL_S=15`) before returning `queued_async` with a `job_id`.
  - Synchronous `bridge_run` waits up to `120s` (`AGY_BRIDGE_MCP_SYNC_BUDGET_S=120`, `AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE=1`) and automatically promotes longer tasks to `promoted_to_async` instead of hanging MCP calls.
  - Workers persist the live Gemini thread URL early to `<job_id>.chat_url` (`AGY_BRIDGE_CHAT_URL_FILE`), and `mcp_server.py` / `autopilot.py` surface `chat_url` on wait, timeout, promotion, and error payloads for instant manual recovery.
- **Live Telemetry & Diagnostics**: `agy-bridge doctor` performs strictly read-only probes of `browser_slots` (`parallel_tabs=6 (busy=X/6, heavy=Y/4)`), `launch_pace`, and stale `mcp_server.py` processes; `analytics.py` records `slot_id` and `queue_wait_ms` telemetry.
4. **Isolated CDP Alternative**: Run `agy-bridge browser start` (requires Playwright) to launch a dedicated profile at `~/.config/agy-gemini-bridge/chrome-profile` (`0700`, `127.0.0.1:9222`) with zero per-connection Allow popups. `agy-bridge browser stop` closes only that dedicated window.

### Execution Channels & `--mode auto` Waterfall

When `--mode auto` is selected, `select_auto_mode()` resolves channels in strict order:
1. **`browser-harness`**: Reuses attached Chrome via persistent authorized daemon (`daemon_alive` or `chrome_running`); inherits `/app` or `/u/<n>/app`, creates an isolated background task tab bound to an explicit CDP `session_id` via the 6-slot scheduler (zero focus stealing), uploads attachments sequentially, reads DOM Markdown in `20 KiB` chunks, and closes only its owned tab in `finally:`.
2. **`cdp`**: Direct Playwright CDP via Chrome 147+ loopback `DevToolsActivePort` (including HTTP `404` fallback from `/json/version`) or isolated `127.0.0.1:9222`. If `--reuse-existing` or `--no-launch` is active and neither `browser-harness` nor existing CDP is usable, `--mode auto` fails closed without launching Chrome.
3. **`ego-browser`** *(optional, warm-pool)*: Ego Lite runtime (`WarmPoolDaemon` UDS pool or single-shot), supporting multi-file `--attach` and `--tool-mode create_image` asset capture (`02_OUTBOX/<taskId>_assets/`). When the warm pool daemon is running and healthy (`tabs.*.healthy=true`), relay latency drops to **~10-11s** (vs ~12-65s for `browser-harness`) because the Gemini page is pre-loaded and kept warm. The warm pool is **not a required dependency** — it is an opt-in acceleration layer. If the daemon is stopped, the tab is unhealthy, or the ego-browser runtime is unavailable, relay transparently falls back to `browser-harness` (or `cdp`) without failing the task.
4. **`local-llm`**: Loopback `http://127.0.0.1:11435/v1/chat/completions` (`MAX_LOCAL_LLM_PROMPT_CHARS = 10000`, rejects `--attach`, zero cloud tokens).
5. **`bundle`**: Exports a sanitized prompt/snapshot bundle into `01_INBOX/` and `04_SNAPSHOTS/` with zero browser dependencies.

### Data-Plane Transports & `06_GEM_SLOTS/`

- **`--transport inline`**: Zero-upload fast inline injection for payloads `<= 24 KiB` (`AGY_BRIDGE_INLINE_BYTES=24576`).
- **`--transport bundle`**: Merges multi-file sanitized text context into a single upload bundle (`.md`/`.markdown` inputs are staged as temporary `.txt` copies and cleaned in `finally:`).
- **`--transport github-mcp`**: Inspects the Git repo via `github_mcp.py` (failing closed on excluded secrets or dirty/non-GitHub state unless `--sync-repo` is passed), connects Web Gemini to `https://api.githubcopilot.com/mcp/` at the pinned commit SHA, and returns via `dom` (default) or an isolated `agy-bridge/<taskId>` branch + Draft PR (`--writeback github`, inspectable via `agy-bridge github-pull`).
- **`06_GEM_SLOTS/` + Drive (`pull-doc` / `submit --clipboard`)**: Keeps Google Drive File IDs constant across runs via `rclone copyto` for one-time `AGY-Bridge-Auditor` Gem binding, then returns results via Web Gemini **Export to Docs** -> `agy-bridge pull-doc --task-id <taskId> --latest --collect` (verifying `MimeType == "application/vnd.google-apps.document"` and `# Result: <taskId>`) or **Copy** -> `agy-bridge submit --task-id <taskId> --clipboard`.

---

## 5. AGY CLI Plugin, Native MCP Tools, Slash Commands & Hook Lifecycle

For AGY CLI skill auto-discovery (`~/.agents/skills`), **`agy >= 1.5.16`** is recommended (pass `--legacy-skill` for older builds). For native eager MCP tools and `/bridge` slash routing, **`agy >= 1.5.22`** is recommended.

### Native Eager MCP Tools (`plugins/agy-gemini-bridge/scripts/mcp_server.py`)

| MCP Tool Name | Purpose | Key Parameters |
| :--- | :--- | :--- |
| `mcp_agy-gemini-bridge_bridge_autopilot` | Control Autopilot, guard mode, warm pool, sensitivity & browser policy | `action` (`on`, `off`, `status`, `hybrid`, `enforce`, `advisory`, `sensitivity`, `daemon_start`, `daemon_stop`, `daemon_reset`), `everyday`, `background_dispatch`, `warm_daemon`, `existing_attached_bg_dispatch`, `browser_policy`, `trigger_sensitivity`, `stop_daemon` |
| `mcp_agy-gemini-bridge_bridge_run` | Offload prompt/files/diff to Web Gemini or `:11435` | `prompt` *(required)*, `title`, `task_type` (`research`, `architecture`, `blind-audit`, `data-analysis`, `design-canvas`, `content-draft`), `project`, `files`, `diff`, `from_brain`, `model`, `thinking`, `mode`, `transport`, `background`, `reuse_existing`, `no_launch`, `timeout_seconds`, `trigger_id`, `decision_id`, `role` |
| `mcp_agy-gemini-bridge_bridge_jobs` | Inspect, wait on, or cancel async jobs; export brain handoff | `action` (`list`, `status`, `wait`, `cancel`, `handoff`), `job_id`, `status_filter`, `limit`, `timeout_seconds`, `from_brain`, `project`, `out_path` |
| `mcp_agy-gemini-bridge_bridge_usage` | Query invocations, token spend, `1x`/`4x` savings & funnel | `days` (`14` default, `0` = all-time), `today`, `model`, `channel`, `task_type`, `include_synthetic`, `format` (`summary` \| `json`) |

> **`trigger_id` / `decision_id` auto-backfill (Stage-0 telemetry, 2026-12-04):** when the calling agent does not supply these correlation IDs, `mcp_server.py` derives them automatically — `trigger_id` falls back to `agent:<first-8-of-ANTIGRAVITY_CONVERSATION_ID>` (or `agent-unknown` when the env var is absent) and `decision_id` to a fresh `uuid4().hex[:16]`. Caller-supplied values are always respected, and the whole backfill is wrapped in `try/except` so telemetry can never break the offload path. This makes every offload attributable to a session + trigger source in `guard_funnel.jsonl` without any behavior change.

### Agent-Initiated Offload (no user prompt required)

Offload is **not** only triggered by the guard hook or by the user explicitly typing "bridge". When always-on workspace/agent rules (`plugins/agy-gemini-bridge/rules/AGENTS.md` or user-configured global agent rules) detect a heavy task — the canonical hard gate is **"about to read >=3 large files (>300 lines) for full-text cross-file reasoning / blind audit / architecture survey"** — the agent is expected to offload to Web Gemini **before** doing the local heavy read, then verify the returned result locally (line-number-level cross-check) instead of blindly trusting it.

Verified behavior (2026-12-04 controlled experiments):
- **Heavy task** (4 files >1300 lines, cross-file architecture audit): agent self-initiated offload via `blind-audit` + `4 Neon/XHigh` in the background, then cross-validated all 3 Critical findings locally — recall pass.
- **Light task** (single 104-line file, version lookup): agent correctly stayed local per the "Skip Only for Trivial/Local Work" rule — precision pass.

So the three coexistence initiators are: **user-explicit** (user types "bridge"), **agent-rule** (agent self-offloads on the hard gate), and **guard-auto** (PreInvocation nudge). All three share one atomic dispatch ledger keyed by `session_id + task_fingerprint + context_hash` so the same logical task never spawns duplicate runs (`jobs` polling/retries attach to the existing run, never create a new one).

### Slash Commands

- `/bridge` or `/agy-gemini-bridge` (`on`, `off`, `hybrid`, `enforce`, `status`, `usage`, `jobs`, `handoff`, or `<prompt>`): Dispatches a single native eager MCP call without chaining redundant parallel status calls.
- `/bridge-usage` (`today`, `<days>`, `all`, `json`): Immediately calls `mcp_agy-gemini-bridge_bridge_usage` to render terminal telemetry.

### 5-Hook Lifecycle (`plugins/agy-gemini-bridge/hooks.json` -> `agy_guard.py`, v2.10.1)

| Hook Event | Timeout | Behavior |
| :--- | ---: | :--- |
| `SessionStart` | `3s` | Probes `DevToolsActivePort`, `browser-harness`, `ego-browser`, `rclone`, and `:11435` into per-workspace `env_<hash>.json` (using zero-`Popen` native `libSystem`/`libproc` on macOS); optionally warms pool under `warm-pool` policy and injects autopilot status banner |
| `PreInvocation` | `3s` | Evaluates the v2.10.1 Smart Trigger Engine (zero `everyday` -> `heavy` siphoning, `>= 2`-file `local_multi_doc`, pasted stacktraces/CI logs, PR diff reviews, engineering test/script drafting, deduplicated non-nudged telemetry) with a single-I/O session read-pressure check; injects strengthened 2-step / 1-step role-aware nudges (`existing-only`/`existing-first` stay nudge-only unless opt-in `existing_attached_bg_dispatch=true` verifies attached Chrome + free slot) or speculative pre-dispatch (`warm-pool`) |
| `PreToolUse` | `3s` | Deduplicates normalized read paths across tool aliases (`read_file`, `Read`, `mcp_agy-fast_fast_read_slices`, `view_file`); auto-expires stale `in_progress` locks after `900s` TTL; enforces `advisory`, `hybrid` (non-blocking prompt nudges + strict hard-blocking above `3` large files or `2,000` lines / `100 KiB`), or `enforce` read budgets |
| `PostToolUse` | `3s` | Tracks `run_command`/`Bash`, search tools (`0.5x` soft-budget tracking for `>= 8 KiB` outputs), and `bridge_run`/`bridge_jobs` (`status`/`collect`/`result`/`get`) or CLI `jobs wait|collect` completions; marks episodes `in_progress` or `collected` across `03_ARCHIVE/*.result.md` and `02_OUTBOX/*.result.md` without false `"Error:"` body substring failures |
| `Stop` | `4s` | Audits session state (`collected`, `background_in_flight` [excluded from uncollected failure rate], `pack_or_relay_uncollected`, or `not_applicable`) and logs `stop_audit` funnel telemetry |

---

## 6. Installation (`./install.sh`) & Full CLI Reference

### `./install.sh` Options

```bash
./install.sh [OPTIONS]
  --prefix <dir>              Install agy-bridge & bridge-usage symlinks into <dir>/bin (default: ~/.local)
  --mode <mode>               Guard mode: advisory | hybrid | shadow | enforce | off (default: advisory)
  --browser-policy <policy>   auto | existing-only | existing-first | warm-pool (default: auto)
  --legacy-skill              Also symlink ~/.gemini/config/skills/agy-gemini-bridge
  --systemd                   Install & enable systemd --user units (Linux only)
  --with-drive                Initialize optional rclone Google Drive bus during setup
  --offline                   Skip live HTTPS reachability check during post-setup doctor
  --force                     Back up & replace conflicting symlinks/files and update guard.json mode
  --dry-run                   Preview all actions without modifying disk
  --uninstall                 Remove repo-owned CLI/plugin/skill symlinks (preserves archives & guard.json)
  -h, --help                  Show help message
```

### Upgrading & Activating Fixes (per-session process model)

Each AGY session spawns its own `mcp_server.py` process, which prepends the repo working tree (`~/.local/share/agy-gemini-bridge`) to `sys.path` and imports `bridge` / `autopilot` at startup. Consequences when you pull or merge new code:

- **Immediate pickup for short-lived paths**: CLI invocations (`agy-bridge`), lifecycle hooks (`agy_guard.py`), and newly spawned detached background `_worker` subprocesses import the updated working tree immediately.
- **Per-session reload for `mcp_server.py`**: A long-lived `mcp_server.py` process keeps the code loaded at conversation start and does **not** hot-reload; open a new AGY conversation (or restart the host session) to activate updated MCP server code.
- **Automatic stale-MCP detection**: On Linux, `agy-bridge doctor` scans `/proc` (read-only) for running `mcp_server.py` processes started before `bridge.py` / `autopilot.py` mtimes and emits a `Stale MCP Processes` warning when a restart is needed.
- The repo working tree must be on the branch/commit that contains the fix (e.g. `main` after merge). Telemetry JSONL schema, CLI subcommands, MCP tool schemas, and job JSON format stay backward compatible across releases, so mixed old/new sessions coexist safely.

### Full CLI Reference (All 27 `agy-bridge` Subcommands + `bridge-usage`)

Global flags accepted before or after subcommands: `--bridge-root <dir>`, `--remote <rclone_remote>`, `--no-sync`. Standalone telemetry wrapper: `bridge-usage` (alias for `agy-bridge usage`).

| Command | Category | Purpose & Key Flags |
| :--- | :--- | :--- |
| `setup` | DX & Setup | One-command setup: link plugin/skills, set `browser_policy` & `trigger_sensitivity` in `guard.json`, init local bus, run `doctor` (`--mode`, `--browser-policy`, `--trigger-sensitivity`, `--with-drive`, `--legacy-skill`, `--offline`, `--dry-run`, `--force`, `--workspace`, `--json`) |
| `doctor` | DX & Setup | Strictly read-only diagnostics (never spawns Chrome or writes cache/funnel files): Python, `PATH`, AGY plugin/MCP/skills/version lockstep, `guard.json`, browser channels, live Gemini reachability (`--offline`, `--workspace`, `--timeout`, `--cdp-url`, `--json`) |
| `run` | Fast Path | Single-process offload: `agy-bridge run "Prompt" [--project .] [--files ...]` (`--title`, `--type`, `--diff`, `--from-brain`, `--model`, `--thinking`, `--mode`, `--transport`, `--reuse-existing`, `--no-launch`, `--timeout`, `--synthetic`) |
| `ask` | Fast Path | Ergonomic alias for `run` with identical fast-path sanitize, relay, archive, and scoped lease handling |
| `fanout` | Fast Path | Parallel batch execution across warm pool tabs with per-task scoped leases (`--specs`, `--concurrency`, `--mode`, `--reuse-existing`, `--no-launch`, `--timeout`, `--synthetic`) |
| `daemon` | Fast Path | Manage persistent `WarmPoolDaemon` (`start`, `status`, `stop`, `reset`) |
| `autopilot` | Autopilot | Toggle persistent background autopilot (`on`, `off`, `status`, `--mode advisory|hybrid|enforce|shadow`, `--no-warm`, `--stop-daemon`) |
| `jobs` | Autopilot | Inspect, wait for, or cancel async background jobs (`list`, `status`, `wait`, `cancel`, `--job-id`, `--timeout`) |
| `handoff` | Session Bridge | Extract sanitized `<= 24 KiB` `HANDOFF.md` from Antigravity brain session (`--from-brain`, `--project`, `--out`) |
| `usage` | Telemetry | Query invocations, Bridge token spend, `1x`/`4x` AGY savings, latency & auto-trigger funnel (`--days`, `--today`, `--model`, `--channel`, `--include-synthetic`, `--json`) |
| `analytics` | Telemetry | Generate Before/After JSON, Markdown, Zero-CDN HTML dashboard (`--html-out`), and X-thread drafts (`--days`, `--format`, `--refresh`, `--init-baseline`) |
| `stats` | Telemetry | Print `MANIFEST.json` cumulative offloaded tasks and token savings summary |
| `guard` | Guard Ops | Manage `agy-guard`: `status`, `funnel`, `mode <off|shadow|advisory|hybrid|enforce>`, `browser-policy`, `sensitivity`, `everyday`, `install`, `uninstall`, `doctor`, `test-prompt`, `reset-env` |
| `browser` | Browser | Inspect, authorize Chrome 147+ (`connect --wait-allow 60`), or manage isolated `:9222` Chrome (`start`, `status`, `connect`, `stop`, `--devtools-active-port-file`, `--cdp-url`) |
| `init` | Relay Bus | Initialize 7-folder bus locally and optionally on Drive |
| `status` | Relay Bus | Inspect `LEASE.json`, `MANIFEST.json`, `01_INBOX/`, and `02_OUTBOX/` |
| `unlock` | Relay Bus | Force-reset `LEASE.json` to `idle` and reset `06_GEM_SLOTS/` (`02..05`) |
| `pack` | Relay Bus | Sanitize repo/files/diff/extra-context, acquire lease, write `01_INBOX/` + `04_SNAPSHOTS/` + `06_GEM_SLOTS/` (`--type`, `--title`, `--project`, `--files`, `--diff`, `--extra-context`, `--synthetic`) |
| `relay` | Relay Bus | Execute or export packed task via `auto`, `browser-harness`, `cdp`, `ego-browser`, `local-llm`, or `bundle` (`--attach`, `--upload-timeout`, `--debug-upload`, `--inline-small-attachment-fallback`) |
| `submit` | Relay Bus | Atomically write external Markdown reply into `02_OUTBOX/<taskId>.result.md` (`--clipboard`, `--file -`, `--file <path>`) |
| `pull-doc` | Relay Bus | Export Web Gemini Google Doc (`MimeType == application/vnd.google-apps.document`) as Markdown with `# Result: <taskId>` header check (`--latest`, `--doc-name`, `--collect`, `--allow-unmatched-header`) |
| `collect` | Relay Bus | Verify `02_OUTBOX/` result, archive to `03_ARCHIVE/<taskId>/`, update `MANIFEST.json` & telemetry, reset Gem slots, release matching `LEASE.json` |
| `watch` | Relay Bus | Poll `02_OUTBOX/` and auto-collect completed results (`--interval`, `--once`) |
| `sync-worker` | Drive Sync | Inspect or flush asynchronous Drive `00_STATE/sync_queue.jsonl` (`status`, `run-once`) |
| `github-pull` | GitHub MCP | Fetch and inspect an isolated `agy-bridge/<taskId>` GitHub MCP writeback branch |
| `mount` | Drive Mount | Mount Drive bus locally via `rclone mount --daemon` (`--dir <path>`) |
| `umount` | Drive Mount | Unmount local Drive bus mount (`--dir <path>`) |

---

## 7. Configuration Reference (`guard.json` & Environment Variables)

### `~/.config/agy-gemini-bridge/guard.json` Schema

```json
{
  "autopilot": true,
  "mode": "advisory",
  "browser_policy": "existing-first",
  "trigger_sensitivity": "balanced",
  "everyday_auto": true,
  "background_dispatch": true,
  "auto_warm_daemon": false,
  "existing_attached_bg_dispatch": false,
  "default_everyday_model": "4 Hydrogen",
  "default_everyday_thinking": "High",
  "default_execution_model": "4 Hydrogen",
  "default_execution_thinking": "High",
  "default_heavy_model": "4 Neon",
  "default_heavy_thinking": "XHigh",
  "max_parallel_tabs": 6,
  "max_heavy_tabs": 4,
  "max_concurrent_bg_jobs": 12,
  "launch_pace_seconds": 1.5,
  "bg_dispatch_max_chars": 4000,
  "warn_once_deny": false,
  "extra_whitelist_segments": [],
  "thresholds": {
    "cum_lines_soft": 1200,
    "cum_lines_hard": 2000,
    "cum_bytes_soft": 61440,
    "cum_bytes_hard": 102400,
    "per_file_slice_promote_lines": 400
  }
}
```

### Key Environment Variables

| Variable | Effect |
| :--- | :--- |
| `AGY_GEMINI_BRIDGE_ROOT` / `AGY_BRIDGE_ROOT` | Override local `bridge_work` root (`AGY_GEMINI_BRIDGE_ROOT` takes precedence) |
| `AGY_GEMINI_BRIDGE_REMOTE` | Override `rclone` remote (default `gdrive:AGY_GEMINI_BRIDGE`) |
| `AGY_BRIDGE_TELEMETRY_DIR` | Override telemetry directory (default `<bridge_root>.parent/telemetry`; `AGY_BRIDGE_DEFAULT_TELEMETRY_DIR` sets fallback when unset) |
| `AGY_BRIDGE_GUARD_MODE` | Override `guard.json` mode (`off`, `shadow`, `advisory`, `hybrid`, `enforce`) |
| `AGY_BRIDGE_BROWSER_POLICY` | Override `browser_policy` (`existing-only`, `existing-first`, `warm-pool`) |
| `AGY_BRIDGE_TRIGGER_SENSITIVITY` | Override `trigger_sensitivity` (`conservative`, `balanced`, `proactive`) |
| `AGY_BRIDGE_MAX_PARALLEL_TABS` | Override `max_parallel_tabs` slot pool size (`1..8`, default `6`) |
| `AGY_BRIDGE_MAX_HEAVY_TABS` | Override `max_heavy_tabs` heavy-lane cap (`1..max_parallel_tabs`, default `4`) |
| `AGY_BRIDGE_LAUNCH_PACE_SECONDS` | Override `launch_pace_seconds` cross-process launch spacing (`0.0..10.0`, default `1.5`) |
| `AGY_BRIDGE_LEGACY_SINGLE_TAB` | Set `1` to revert `browser-harness` to legacy single-tab focus-switching and `browser_harness.lock` |
| `AGY_BRIDGE_HARNESS_LOCK_TIMEOUT` | Override slot pool / mutex wait timeout in seconds (default `min(timeout, 300)`, min `30`) |
| `AGY_BRIDGE_LOCK_FAST_FAIL_S` | Override `bridge_run` busy-slot pre-check wait before returning `queued_async` (default `15`) |
| `AGY_BRIDGE_MCP_SYNC_BUDGET_S` | Override `bridge_run` sync wait cap before auto-promoting to async (default `120`) |
| `AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE` | Set `0` to disable `120s` auto-promotion in `bridge_run` (default `1`) |
| `AGY_BRIDGE_MCP_SYNC_DIRECT` | Set `1` to bypass background worker auto-promotion and run `bridge.cmd_run` directly in-process |
| `AGY_BRIDGE_NO_LAUNCH` | Set `1` to force `existing-only` and forbid launching any Chrome / `WarmPoolDaemon` |
| `AGY_BRIDGE_AUTOPILOT` / `AGY_BRIDGE_EVERYDAY_AUTO` / `AGY_BRIDGE_BG_DISPATCH` / `AGY_BRIDGE_AUTO_WARM` | Override boolean Autopilot flags (`1`/`0`, `true`/`false`) |
| `AGY_BRIDGE_WARM_POOL` | Set `0` to disable warm-pool dispatch unless explicitly requested |
| `AGY_BRIDGE_GEMINI_URL` | Override default Web Gemini URL (`https://gemini.google.com/app`) |
| `AGY_BRIDGE_INLINE_BYTES` | Override inline zero-upload payload byte threshold (default `24576`) |
| `AGY_BRIDGE_BROWSER_HARNESS` | Override path to `browser-harness` executable |
| `AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT` | Override Chrome `DevToolsActivePort` discovery path |
| `AGY_BRIDGE_EGO_BROWSER` | Override path to `ego-browser` binary |
| `AGY_BRIDGE_RELAY_SOCK` / `AGY_BRIDGE_RELAY_POOL_SIZE` / `AGY_BRIDGE_RELAY_IDLE_TTL` | Override `WarmPoolDaemon` UDS socket path, tab pool size, and idle TTL |
| `AGY_BRIDGE_JOBS_DIR` | Override persistent background jobs directory (default `~/.cache/agy-guard/jobs`) |
| `AGY_BRIDGE_CHAT_URL_FILE` | Sidecar `.chat_url` path written by relays so workers/MCP surface `chat_url` on wait/error |
| `AGY_BRIDGE_SYNTHETIC` | Set `1` to mark test/smoke runs synthetic and isolate production telemetry |
| `AGY_DISABLE_BRIDGE_GUARD_HOOK` | Set `1` to bypass `agy_guard.py` hook evaluation |

---

## 8. Cross-Platform Support (Linux & macOS)

- **macOS (`darwin`)**:
  - **Zero-`Popen` Native Process Probe**: `agy_guard.py` inspects same-UID running processes via `ctypes` against `/usr/lib/libSystem.B.dylib` (`sysctl` `CTL_KERN`, `KERN_PROCARGS2`) and `/usr/lib/libproc.dylib` (`proc_listpids`) without spawning `ps` and without reading `envp` (`_parse_darwin_procargs2` parses `exec_path` + `argv` only).
  - **Native Clipboard**: Uses `pbcopy` and `pbpaste` in `submit --clipboard` and clipboard helpers.
  - **Browser & `DevToolsActivePort` Discovery**: Detects `/Applications/Google Chrome.app`, `Google Chrome Canary.app`, `Chromium.app`, `Brave Browser.app`, and `~/Library/Application Support/{Google/Chrome,Google/Chrome Canary,Chromium,BraveSoftware/Brave-Browser}/DevToolsActivePort`.
- **Linux**:
  - **Display & Clipboard**: Auto-detects X11/Wayland (`xclip`, `xsel`, `wl-paste` / `wl-copy`).
  - **Browser & `DevToolsActivePort` Discovery**: Detects `/opt/google/chrome/chrome`, `google-chrome`, `chromium`, `brave-browser`, `~/.config/{google-chrome,chromium,BraveSoftware/Brave-Browser}/DevToolsActivePort`, Snap Chromium (`~/snap/chromium/common/chromium/DevToolsActivePort`), and WSL Windows Chrome (`/mnt/c/Users/<user>/AppData/Local/Google/Chrome/User Data/DevToolsActivePort`).
  - **Optional `systemd --user` Units** (`./install.sh --systemd`, Linux-only): Installs portable `%h/.local/bin/agy-bridge` units in `~/.config/systemd/user/` — `agy-bridge-telemetry.timer` (`OnCalendar=*:0/30` runs `agy-bridge analytics --refresh`) and optional `agy-bridge-watch.service` (`agy-bridge watch --interval 60`).

---

## 9. Troubleshooting

- **`doctor` reports `HTTP 302 -> /sorry/index` or `HTTP 429` (Google anti-bot / CAPTCHA wall)**:
  Google flagged the current proxy or VPN egress IP. Switch to a clean egress node (or wait before retrying) and re-run `agy-bridge doctor`. Never automate or bypass CAPTCHAs; solve manually in a visible browser window if required.
- **Chrome 147+ "Allow remote debugging" popup (`authorization_required` / `needs_connect`)**:
  - With `browser-harness`: run `agy-bridge browser connect --wait-allow 60` and click **Allow** in Chrome; the daemon retains authorization (`ready_for_relay=true`).
  - With Playwright only: click **Allow** when Chrome prompts, or run `agy-bridge browser start` to use the dedicated `:9222` profile.
- **Unwanted `EgoBrowser` or isolated Chrome windows launching**:
  Pin `agy-bridge guard browser-policy existing-only` (or `./install.sh --browser-policy existing-only`) to enforce `reuse_existing=True, no_launch=True` and block background `WarmPoolDaemon` spawns.
- **Warm pool `Target does not belong to the selected task space` (Linux)**:
  This occurs when the ego-browser/Cairn host process restarts (e.g. after a system reboot or manual `cairn stop`) while the `WarmPoolDaemon` worker still holds tab handles from the previous host instance. The worker's `taskSpace()` re-attaches to the new host, but the pre-warmed tabs belong to the old one. **Fix**: `agy-bridge daemon stop && agy-bridge daemon start` (or `/bridge` → `daemon_stop` → `daemon_start`). This re-creates the task space on the new host. If the warm pool repeatedly fails on Linux, switch to `browser-policy existing-only` — `browser-harness` via your daily Chrome is the stable default.
- **Mid-stream timeout while Gemini is still generating (`WebRelayTimeoutError`)**:
  `agy-bridge` extracts already-streamed DOM Markdown before raising `WebRelayTimeoutError`, persists the thread URL early to `<job_id>.chat_url`, and saves non-empty partial output plus `chat_url` to `02_OUTBOX/<taskId>.partial.md`. Wait/error/promotion payloads also surface `chat_url` automatically. Re-run with `--timeout 360` (now the default for deep-thinking tasks), copy from `chat_url` into `agy-bridge submit --task-id <taskId> --clipboard && agy-bridge collect --task-id <taskId>`, or click **Export to Docs** and run `agy-bridge pull-doc --task-id <taskId> --latest --collect`.
- **Stale `mcp_server.py` processes after upgrading**:
  If `agy-bridge doctor` warns about `Stale MCP Processes`, open a new AGY conversation or restart the host MCP session so `mcp_server.py` reloads updated `bridge.py` / `autopilot.py` modules.
- **Proxy credentials in diagnostics**:
  `agy-bridge doctor` honors `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY` and automatically redacts `user:pass@` credentials in all output.

> Previously tracked `v2.7.0` audit defects (`_effective_synthetic()` env pollution, background-job lost-update race, and `_flush_sync_queue()` crash loss) were all resolved in `v2.8.0` — see [CHANGELOG.md](CHANGELOG.md#280---2026-12-04).

---

## 10. Security & Privacy Guarantees

- **Strict `task_id` allowlist & path containment**: `_validate_task_id` enforces `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` (blocking `..`, `/`, `\`), and `_ensure_within` verifies every resolved path stays inside `bridge_work`.
- **Exclusion & secret redaction pipeline (`sanitizer.py`)**: Hard-excludes `.git/`, `node_modules/`, `.venv/`, `__pycache__/`, `build/`, `dist/`, `.env*`, `*.pem`, `*.key`, `*adc*.json`, `*rclone.conf*`, `*token*`, model weights (`*.gguf`, `*.safetensors`, `*.pt`, `*.bin`), and binary files. Redacts prefixed env var secrets, Google OAuth refresh tokens (`1//...`), bearer tokens, JWTs, PEM blocks, personal emails, and absolute host filesystem paths before disk, Drive, or telemetry writes.
- **Concurrency, isolation & argument safety**: Schedules up to `6` parallel `browser-harness` tabs (`4` heavy cap) with per-slot `fcntl.flock` locks (`00_STATE/browser_slots/`), global `1.5s` launch pacing, adaptive circuit breaker cooldowns, per-task `04_SNAPSHOTS/_tasks/<taskId>/` isolation, bus mutation locking (`00_STATE/.bridge.lock` + WAL-claimed sync queue), `(agy_pid, starttime)` session-map attribution, and `rclone` leading-`-` argument rejection.
- **Fail-closed auth, upload & CAPTCHA boundary**: Aborts cleanly on Google login redirects (`WebRelayAuthError`), anti-bot gates, or attachment settle timeouts without submitting partial prompts.
- **`--synthetic` telemetry isolation**: All self-tests and smoke checks pass `--synthetic` (or `AGY_BRIDGE_SYNTHETIC=1`) and `conftest.py` redirects pytest runs away from production telemetry, keeping `telemetry/offload_events.jsonl` and `guard_funnel.jsonl` clean.

---

## 11. Repository Module Map, Testing & Contributing

### Repository Module Map

| Path | Role |
| :--- | :--- |
| `bridge.py` | Core CLI (`27` subcommands), 7-folder bus lifecycle, `run`/`ask`/`fanout`, per-task snapshot isolation, WAL-claimed `sync-worker`, `submit`, `pull-doc`, `collect`, `watch` |
| `web_relay.py` | `browser-harness` explicit-`session_id` multi-tab scheduler (6-slot / 4-heavy pool, `1.5s` pacer, adaptive circuit breaker), Playwright CDP (`DevToolsActivePort` + `:9222`), `ego-browser`, `:11435` local LLM, `WebRelayTimeoutError` & `.chat_url` persistence |
| `relay_daemon.py` | Persistent `WarmPoolDaemon` UDS server & IPC client (`ping`, `status`, `relay`, `reset`, `shutdown`) |
| `autopilot.py` | Background autopilot toggle, 3-tier `resolve_model_routing` (`360s`/`240s`/`180s`), `12`-slot background job queue (`~/.cache/agy-guard/jobs/`), `fcntl.flock` sidecar locking & `.chat_url` recovery |
| `dx_ops.py` | Zero-dependency cross-platform `agy-bridge setup` and strictly read-only `agy-bridge doctor` (with stale-MCP detection and live slot pool telemetry) |
| `guard_ops.py` | `agy-bridge guard` operations (`status`, `funnel`, `mode`, `browser-policy`, `sensitivity`, `max_parallel_tabs`/`max_heavy_tabs`/`launch_pace_seconds` resolution, `test-prompt`, `reset-env`) |
| `analytics.py` | Before/After token-saving attribution, guard funnel aggregation, slot telemetry (`slot_id`, `queue_wait_ms`), X-thread & Zero-CDN HTML dashboard exporter |
| `usage_report.py` | Terminal & JSON usage reporting powering `bridge-usage` and `agy-bridge usage` |
| `sanitizer.py` | Excluded directory/secret filtering, binary checks, and token/host-path redaction |
| `github_mcp.py` | GitHub MCP data-plane repo readiness checks and `agy-bridge/<taskId>` writeback handling |
| `brain_handoff.py` | Sanitized `<= 24 KiB` Antigravity session `HANDOFF.md` extractor (`transcript.jsonl` tail-window) |
| `conftest.py` | Pytest auto-isolation redirecting default telemetry away from production paths |
| `bin/` | Portable `agy-bridge` and `bridge-usage` CLI wrappers |
| `assets/` | Web Gemini-generated system architecture, offload workflow, and Trigger Engine visual diagrams |
| `plugins/agy-gemini-bridge/` | AGY plugin manifest (`plugin.json`), `hooks.json`, `mcp_config.json`, `rules/AGENTS.md`, `/bridge` & `/bridge-usage` skills, `scripts/agy_guard.py`, `scripts/mcp_server.py` (`15s` fast-fail, `120s` auto-promote, Stage-0 attribution) |
| `skills/agy-gemini-bridge/` | Standalone `SKILL.md` and `references/MANUAL.md` |
| `systemd/` | Linux `systemd --user` telemetry timer & outbox watcher unit templates |
| `test_*.py` | Offline `pytest` / `unittest` suite covering sanitization, routing, parallel scheduler, async promotion, hooks, DX hygiene, and analytics |

### Testing & Contributing

Run the full offline unit suite, plugin validation, and diff hygiene checks before opening a PR:

```bash
# Run the full offline test suite (pytest covers both unittest and pytest modules with conftest.py isolation)
pytest -q

# Or run stdlib unittest modules without pytest
python3 -B -m unittest discover -s <repo> -p "test_*.py" -v

# Validate AGY plugin manifest, hooks, and MCP config
agy plugin validate <repo>/plugins/agy-gemini-bridge

# Check patch hygiene
git diff --check
```

When contributing release updates, verify plugin manifests, skills, docs, and unit tests pass together before opening a PR.

---

## 12. Docs & MIT License

- [Changelog](CHANGELOG.md)
- [Skill Quick Reference](skills/agy-gemini-bridge/SKILL.md)
- [Detailed Skill Manual](skills/agy-gemini-bridge/references/MANUAL.md)
- [Web Gemini Setup & Playbook](WEB_GEMINI_SETUP_AND_PLAYBOOK.md) (Chinese)
- **License**: Released under the [MIT License](LICENSE) (`Copyright (c) 2026 agy-gemini-bridge contributors`).
