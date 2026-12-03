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

# AGY <-> Gemini Bridge (`agy-gemini-bridge`, v2.6.0 Default-ON Autopilot)

Background Autopilot is **ON by default** with safe existing-Chrome-first `browser_policy` defaults (`existing-only` / `existing-first`, `auto_warm_daemon=False` unless `warm-pool`). Use `/agy-gemini-bridge`, `/bridge`, or `/bridge-usage` right inside AGY CLI.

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

## 2. Core Offload Rules

- **Honor Background Pre-Dispatch**: When `<SYSTEM_MESSAGE>` reports `[agy-bridge autopilot] Background Web Gemini job <job_id> ... is ALREADY RUNNING`, immediately call `mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="<job_id>")` instead of answering from scratch.
- **3-Tier Model Routing (`bridge_run` / `agy-bridge run`)**:
  - `model="4 Neon", thinking="XHigh"`: Use **ONLY** for deep planning (`architecture`), heavy audits (`blind-audit`, `files`, `diff`), and concise final review verdicts.
  - `model="4 Hydrogen", thinking="High"`: Use for Web Gemini code and prose execution (`content-draft`, `design-canvas`, `data-analysis`).
  - `model="4 Carbon", thinking="Low"`: Use for fast everyday Q&A (`research` without `files`/`diff`).
- **Everyday Auto-Offload**: Offload comparisons, research, explanations, and brainstorming via `mcp_agy-gemini-bridge_bridge_run(prompt="...", model="4 Carbon", thinking="Low")` (or `task_type="content-draft"` -> `"4 Hydrogen"` / `"High"` for code/prose execution).
- **Mandatory Heavy Offload**: Before reading `>= 3` large files (`> 300` lines each) or running repo-wide audits/research/data analysis, offload via `mcp_agy-gemini-bridge_bridge_run(prompt=..., project=..., files=..., diff=...)` or `agy-bridge pack -> relay --mode auto -> collect`, then read ONLY the condensed `03_ARCHIVE/<taskId>/<taskId>.result.md`.
- **Existing-Chrome Safety**: Respect `browser_policy` (`existing-only` / `existing-first` / `warm-pool`); pass `reuse_existing=True` / `no_launch=True` when running against an open Chrome session. Use `agy-bridge doctor` and `agy-bridge setup` for read-only diagnostics and one-step configuration.
- **Skip Only For**: Trivial greetings, pure local git/test commands, line-anchored small edits (`<= 1-2` files), or explicit `local-only` / `skip bridge`.

## 3. Deep Reference (Read On Demand Only)

For full CLI flags, `setup`/`doctor`, `browser_policy`, 7-folder bus layout, `06_GEM_SLOTS/` Gem binding, Chrome 147+ `browser connect`, `pull-doc`, `fanout`, `github-mcp`, and `systemd` telemetry timers, read [references/MANUAL.md](./references/MANUAL.md).
