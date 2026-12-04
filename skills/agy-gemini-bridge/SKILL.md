---
name: agy-gemini-bridge
description: >-
  PROACTIVE & MANDATORY pre-flight offload gate (default ON) for BOTH everyday conversations
  (research/Q&A, option comparison, trade-offs, brainstorming, drafting/polishing/
  translating/summarizing, principle explanations, code review) AND heavy reading
  (>=3 large files >300 lines), repo-wide architecture exploration, blind code
  audits, external Deep Research, Python-sandbox data analysis, Canvas design/
  content drafting, and daily intelligence. Offloads via native eager MCP tools
  (`mcp_agy-gemini-bridge_bridge_*`) + existing Chrome (`browser-harness`/`cdp`) or
  optional Warm Tab Pool (`run`/`ask`/`fanout`), GitHub MCP (`--transport github-mcp`),
  or local :11435 4B LLM (<=10K chars, 0 cloud tokens).
---

# AGY <-> Gemini Bridge (`agy-gemini-bridge`, v2.10.1 Parallel 6-Slot Relay & Autopilot)

Background Autopilot is **ON by default** with safe existing-Chrome-first `browser_policy` defaults (`existing-only` / `existing-first`, `auto_warm_daemon=False` unless `warm-pool`, `existing_attached_bg_dispatch=False`), `hybrid` / `advisory` / `enforce` guard modes (`/bridge hybrid` or `agy-bridge guard mode hybrid`), and Smart Trigger Engine v2.10.1 (`trigger_sensitivity`: `conservative` | `balanced` [default] | `proactive`). Use `/agy-gemini-bridge`, `/bridge`, or `/bridge-usage` right inside AGY CLI.

## 1. Instant Slash-Command Dispatch (Single Native MCP Call)

Make **ONLY ONE** direct call to the native eager MCP tools (never chain redundant parallel MCP calls on toggle/status turns):

| User Input | Single Native MCP Call |
| :--- | :--- |
| `/agy-gemini-bridge on` or `/bridge on` | `mcp_agy-gemini-bridge_bridge_autopilot(action="on")` |
| `/agy-gemini-bridge hybrid` or `/bridge hybrid` | `mcp_agy-gemini-bridge_bridge_autopilot(action="hybrid")` |
| `/agy-gemini-bridge enforce` or `/bridge enforce` | `mcp_agy-gemini-bridge_bridge_autopilot(action="enforce")` |
| `/agy-gemini-bridge off` or `/bridge off` | `mcp_agy-gemini-bridge_bridge_autopilot(action="off")` |
| `/agy-gemini-bridge` or `.../status` | `mcp_agy-gemini-bridge_bridge_autopilot(action="status")` |
| `/agy-gemini-bridge usage` or `/bridge-usage` | `mcp_agy-gemini-bridge_bridge_usage(days=14)` |
| `/agy-gemini-bridge jobs` or `/bridge jobs` | `mcp_agy-gemini-bridge_bridge_jobs(action="list")` |
| `/agy-gemini-bridge handoff` or `/bridge handoff` | `mcp_agy-gemini-bridge_bridge_jobs(action="handoff", from_brain="latest")` |
| `/agy-gemini-bridge <prompt>` or `/bridge <prompt>` | `mcp_agy-gemini-bridge_bridge_run(prompt="<prompt>")` |

## 2. Core Offload, Smart Trigger Engine & Hybrid Guard (v2.10.1)

- **Smart Trigger Engine (`agy_guard.py`, v2.10.1)**: Evaluates the whole prompt across clauses with Layer-0 exemptions (`LOCAL_GIT_ONLY_RE`, weak-pair `+1` cap, `TRIVIAL_LOCAL_RE`, `LIGHT_EDIT_ANCHOR_RE`, subagent/worker brief exemptions), eliminates `everyday` -> `heavy` siphoning under session read pressure, requires `>= 2` distinct file references for `local_multi_doc`, unlocks high-value `action + object` / engineering consultation / dual-bonus deep follow-up recall, and detects pasted stacktraces/CI logs, PR diff reviews, and engineering test/script writing (`4 Hydrogen` / `High`), while mixed heavy prompts (e.g., `"fix line 10 AND audit the entire architecture"`) remain `heavy` (`4 Neon` / `XHigh`).
- **`hybrid` Guard Mode, TTL Lock Expiry & Telemetry Hardening**: Enable `mode="hybrid"` via `/bridge hybrid` or `agy-bridge guard mode hybrid` (or `bridge_autopilot(action="hybrid")`) for non-blocking prompt nudges paired with strict `PreToolUse` hard-blocking once read budgets exceed `3` large files or `2,000` lines / `100 KiB`. Large search/command outputs (`>= 8 KiB`) accrue `0.5x` soft-budget bytes (`cum_read_bytes`), `bridge_status="in_progress"` auto-expires after a `900s` TTL, collection recognizes `02_OUTBOX/*.result.md`, `bridge_jobs` (`status`/`collect`/`result`/`get`), and CLI `jobs wait|collect`, and `Stop` audits classify active async runs as `background_in_flight` (excluded from uncollected failure rates).
- **Role-Aware 3-Tier Model Routing & Timeouts (`bridge_run` / `agy-bridge run`)**:
  - `model="4 Neon", thinking="XHigh"` (default `360s`, also `360s` for `4 Neon / High` and `4 Carbon / High|XHigh`): Use **ONLY** for deep planning (`architecture`, `repo_planning` across resolved doc paths `files=[...]`), heavy audits (`blind-audit`, `files`, `diff`), and concise final review verdicts.
  - `model="4 Hydrogen", thinking="High"` (default `240s`): Built-in default for everyday Q&A/doc/comparisons/stacktraces/PR diff review (`research` without `files`/`diff`) AND Web Gemini code/prose/test writing execution (`content-draft`, `design-canvas`, `data-analysis`).
  - `model="4 Carbon", thinking="Low"` (default `180s`): Optional manual override for fast conceptual Q&A.
- **Multi-Tab Parallel 6-Slot / 4-Heavy Scheduler**: `browser-harness` runs up to `6` parallel background tabs via explicit CDP `session_id` without stealing foreground focus (`max_heavy_tabs=4` deadlock-free heavy lane, `max_concurrent_bg_jobs=12` queued jobs, `1.5s` global launch pacer, adaptive circuit breaker, and isolated `04_SNAPSHOTS/_tasks/<taskId>/` snapshots).
- **15s Fast-Fail, 120s Auto-Promote & `.chat_url` Recovery**: Busy slots fail fast into `queued_async` after `15s`; sync `bridge_run` auto-promotes to `promoted_to_async` at `120s` (resume via `bridge_jobs(action="wait", job_id="<job_id>")`). Workers persist `.chat_url` sidecars early and surface `chat_url` on wait, error, and promotion payloads for direct recovery.
- **Safe `existing-only` Nudge-Only & Opt-In Attached-Chrome Pre-Dispatch**: By default (`existing_attached_bg_dispatch=false`), `PreInvocation` under `existing-only` or `existing-first` NEVER spawns background Chrome or `WarmPoolDaemon` jobs; setting `existing_attached_bg_dispatch=true` in `guard.json` allows fast attached-Chrome readiness probing before background pre-dispatch when a free slot is open. Under `warm-pool` with a live daemon, honor `[agy-bridge autopilot] Background Web Gemini job <job_id> ... is ALREADY RUNNING` via `bridge_jobs(action="wait", job_id="<job_id>")`.
- **Multi-Doc 2-File Trigger & Deduplication**: Repeated reads of the same file are deduplicated; when `repo_planning` is active, reading `2+` substantial docs promotes to offload (`bridge_run(project=".", files=[...], model="4 Neon", thinking="XHigh")`); otherwise the `>= 3` large files (`> 300` lines each) gate applies. Read ONLY the condensed `03_ARCHIVE/<taskId>/<taskId>.result.md` (or `02_OUTBOX/<taskId>.result.md`) after offloading.
- **Sensitivity & Diagnostics**: Tune via `agy-bridge setup --trigger-sensitivity <conservative|balanced|proactive>` or `agy-bridge guard sensitivity <level>`, inspect via `agy-bridge guard test-prompt "<prompt>"`, and verify slot telemetry and stale MCP sessions via read-only `agy-bridge doctor`.
- **Skip Only For**: Trivial greetings, pure local git/test commands, single-file line-anchored edits (`<= 1-2` files) without planning/audit clauses, Swarm worker briefs, or explicit `local-only` / `skip bridge`.

## 3. Deep Reference (Read On Demand Only)

For full CLI flags, `setup`/`doctor`, `browser_policy`, 7-folder bus layout, `06_GEM_SLOTS/` Gem binding, Chrome 147+ `browser connect`, `pull-doc`, `fanout`, `github-mcp`, and `systemd` telemetry timers, read [references/MANUAL.md](./references/MANUAL.md).
