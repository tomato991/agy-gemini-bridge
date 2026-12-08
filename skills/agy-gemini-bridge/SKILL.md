---
name: agy-gemini-bridge
description: >-
  Proactive pre-flight offload gate (default ON) for everyday reasoning and
  heavy repo work (>=3 large files >300 lines, repo_planning, blind audits,
  Deep Research, data analysis) via native MCP, Chrome, Warm Pool, or :11435.
---

# AGY <-> Gemini Bridge (`agy-gemini-bridge`, v3.2.0)

Offload reasoning to Local `:11435` or Web Gemini, reading only condensed `03_ARCHIVE/<taskId>/<taskId>.result.md` back.

## 1. Single-Call Slash Dispatch (`/bridge`, `/agy-gemini-bridge`, `/bridge-usage`)

| Invocation | Single Native MCP Call |
| :--- | :--- |
| `/bridge on\|hybrid\|enforce\|off\|status\|pools` | `mcp_agy-gemini-bridge_bridge_autopilot(action="<action>")` |
| `/bridge usage` or `/bridge-usage` | `mcp_agy-gemini-bridge_bridge_usage(days=14)` |
| `/bridge jobs` | `mcp_agy-gemini-bridge_bridge_jobs(action="list")` |
| `/bridge handoff` | `mcp_agy-gemini-bridge_bridge_jobs(action="handoff", from_brain="latest")` |
| `/bridge <prompt>` | `mcp_agy-gemini-bridge_bridge_run(prompt="<prompt>", preset=..., compact=true)` |

## 2. Routing & Offload Judgment

- **Running Job**: On `ALREADY RUNNING` `<job_id>`, call `mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="<job_id>")`.
- **Two-Lane & Local Routing** (`4 Carbon` retired):
  - Local `:11435` (`local_llm_auto=true`): attachment-free `everyday`/`summarize`/`translate`/`commit-msg`/`boilerplate`/`read-digest`/`wish-compress` (`<=6000` chars, `<=1800` tokens for `n_ctx=4096`, `<=8 KiB` file); `--mode auto` overflows fail over transparently to Web `4 Hydrogen / High`.
  - Heavy Lane (`4 Neon` / `XHigh`, `360s`–`900s`, `max_heavy_tabs=2`): `repo_planning` (`files=[...]` first), `architecture`, `blind-audit` (`>=400L`), `--files`, `--diff`.
  - Fast Lane (`4 Hydrogen` / `High`, `240s`, `2` reserved / `4` elastic): `digest`, `read-digest`, `log-compress` (`4501..16000` chars/overflow), `<400L` `stop_blind_audit`, lightweight non-`repo_planning` `research` pre-dispatch, fallback.
  - `design-canvas`: diagrams/SVGs (`<svg viewBox>` + canvas cards).
- **Presets & Compaction**: `preset` (`wish-plan|wish-audit|wish-implement|wish-debug|wish-compress|wish-patch`), `compact=true`; `compact_tool_stdout`, `>6`-turn drift hints, `AGY_ENABLE_AUTO_FILE_BUNDLE=1` (`AGY_NEED_FILES`).
- **Safe Concurrency & Budgets**: Single-account defaults `max_parallel_tabs=4`, `max_heavy_tabs=2`, `launch_pace_seconds=3.0`, `warm_tabs_max=4` (reuse warm tabs); scale `6..8+` tabs via `gemini_account_indices`/`gemini_account_urls` (`per_account_max_tabs=4`, `per_account_max_heavy_tabs=2`). Keep `browser_policy` (`existing-only`/`existing-first`) and read budget (`3` large files / `2,000` lines / `100 KiB`; `180L` or `>=3` slices promote).
- **Skip Only**: Greetings, 1-line git/test cmds, tiny `<=1-2`-file edits, Swarm briefs, `local-only`/`skip bridge`.

## 3. Deep Reference

For CLI flags (`setup`, `doctor`, `lint`, `eval-context`, `upgrade`, `patch-apply`, `factory`, `land`, `github-mcp`), 7-folder bus, `06_GEM_SLOTS/`, and red lines, read [references/MANUAL.md](./references/MANUAL.md).
