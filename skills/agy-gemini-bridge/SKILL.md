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

# AGY <-> Gemini Bridge (`agy-gemini-bridge`, v2.9.1 Parallel 6-Slot Relay & Autopilot)

Background Autopilot is **ON by default** with safe existing-Chrome-first `browser_policy` defaults (`existing-only` / `existing-first`, `auto_warm_daemon=False` unless `warm-pool`) and Trigger Engine (`trigger_sensitivity`: `conservative` | `balanced` [default] | `proactive`). Use `/agy-gemini-bridge`, `/bridge`, or `/bridge-usage` right inside AGY CLI.

## 1. Instant Slash-Command Dispatch (Single Native MCP Call)

Make **ONLY ONE** direct call to the native eager MCP tools (never chain redundant parallel MCP calls on toggle/status turns):

| User Input | Single Native MCP Call |
| :--- | :--- |
| `/agy-gemini-bridge on` or `/bridge on` | `mcp_agy-gemini-bridge_bridge_autopilot(action="on")` |
| `/agy-gemini-bridge enforce` or `/bridge enforce` | `mcp_agy-gemini-bridge_bridge_autopilot(action="enforce")` |
| `/agy-gemini-bridge off` or `/bridge off` | `mcp_agy-gemini-bridge_bridge_autopilot(action="off")` |
| `/agy-gemini-bridge` or `.../status` | `mcp_agy-gemini-bridge_bridge_autopilot(action="status")` |
| `/agy-gemini-bridge usage` or `/bridge-usage` | `mcp_agy-gemini-bridge_bridge_usage(days=14)` |
| `/agy-gemini-bridge jobs` or `/bridge jobs` | `mcp_agy-gemini-bridge_bridge_jobs(action="list")` |
| `/agy-gemini-bridge handoff` or `/bridge handoff` | `mcp_agy-gemini-bridge_bridge_jobs(action="handoff", from_brain="latest")` |
| `/agy-gemini-bridge <prompt>` or `/bridge <prompt>` | `mcp_agy-gemini-bridge_bridge_run(prompt="<prompt>")` |

## 2. Core Offload, Parallel 6-Slot Scheduler & Timeout Recovery (v2.9.1)

- **Whole-Prompt + Structural + Session-Context Trigger Engine**: `agy-guard` evaluates the whole prompt across clauses with Layer-0 precision guardrails (`LOCAL_GIT_ONLY_RE`, weak-pair `+1` cap, expanded `TRIVIAL_LOCAL_RE` & `LIGHT_EDIT_ANCHOR_RE`, subagent/worker brief exemptions), structural cues (`>=3` clauses, `>=2` file/symbol refs, technical questions), and single-I/O session-context pressure (`cum_read_lines >= 600`, `cum_read_bytes >= 30720`, `large_files_count >= 1`, `repo_planning_active`). Open engineering consults route to `everyday` (`4 Hydrogen` / `High`), while mixed heavy prompts like `"fix line 10 AND audit the entire architecture"` stay `heavy` (`4 Neon` / `XHigh`).
- **Role-Aware 3-Tier Model Routing & Timeouts (`bridge_run` / `agy-bridge run`)**:
  - `model="4 Neon", thinking="XHigh"` (default `360s`, also `360s` for `4 Neon / High` and `4 Carbon / High|XHigh`): Use **ONLY** for deep planning (`architecture`, `repo_planning` across resolved doc paths `files=[...]`), heavy audits (`blind-audit`, `files`, `diff`), and concise final review verdicts.
  - `model="4 Hydrogen", thinking="High"` (default `240s`): Built-in default for everyday Q&A/doc/comparisons (`research` without `files`/`diff`) AND Web Gemini code/prose execution (`content-draft`, `design-canvas`, `data-analysis`).
  - `model="4 Carbon", thinking="Low"` (default `180s`): Optional manual override for fast conceptual Q&A.
- **Multi-Tab Parallel 6-Slot / 4-Heavy Scheduler**: `browser-harness` runs up to `6` parallel background tabs via explicit CDP `session_id` without stealing foreground focus (`max_heavy_tabs=4` deadlock-free heavy lane, `max_concurrent_bg_jobs=12` queued jobs, `1.5s` global launch pacer, adaptive circuit breaker, and isolated `04_SNAPSHOTS/_tasks/<taskId>/` snapshots).
- **15s Fast-Fail, 120s Auto-Promote & `.chat_url` Recovery**: Busy slots fail fast into `queued_async` after `15s`; sync `bridge_run` auto-promotes to `promoted_to_async` at `120s` (resume via `bridge_jobs(action="wait", job_id="<job_id>")`). Workers persist `.chat_url` sidecars early and surface `chat_url` on wait, error, and promotion payloads for direct recovery.
- **Safe `existing-only` Nudge-Only Behavior**: Under `existing-only` or `existing-first`, `PreInvocation` hooks NEVER spawn background Chrome or `WarmPoolDaemon` jobs; under `warm-pool` with a live daemon, honor `[agy-bridge autopilot] Background Web Gemini job <job_id> ... is ALREADY RUNNING` via `bridge_jobs(action="wait", job_id="<job_id>")`.
- **Multi-Doc 2-File Trigger & Deduplication**: Repeated reads of the same file are deduplicated; when `repo_planning` is active, reading `2+` substantial docs promotes to offload (`bridge_run(project=".", files=[...], model="4 Neon", thinking="XHigh")`); otherwise the `>= 3` large files (`> 300` lines each) gate applies. Read ONLY the condensed `03_ARCHIVE/<taskId>/<taskId>.result.md` after offloading.
- **Sensitivity & Diagnostics**: Tune via `agy-bridge setup --trigger-sensitivity <conservative|balanced|proactive>` or `agy-bridge guard sensitivity <level>`, inspect via `agy-bridge guard test-prompt "<prompt>"`, and verify slot telemetry and stale MCP sessions via read-only `agy-bridge doctor`.
- **Skip Only For**: Trivial greetings, pure local git/test commands, single-file line-anchored edits (`<= 1-2` files) without planning/audit clauses, Swarm worker briefs, or explicit `local-only` / `skip bridge`.

## 3. Deep Reference (Read On Demand Only)

For full CLI flags, `setup`/`doctor`, `browser_policy`, 7-folder bus layout, `06_GEM_SLOTS/` Gem binding, Chrome 147+ `browser connect`, `pull-doc`, `fanout`, `github-mcp`, and `systemd` telemetry timers, read [references/MANUAL.md](./references/MANUAL.md).
