---
name: agy-gemini-bridge
description: >-
  Proactive pre-flight offload gate (default ON) for everyday reasoning and
  heavy repo work (>=3 large files >300 lines, repo_planning, blind audits,
  Deep Research, data analysis) via native MCP, Chrome, Warm Pool, or :11435.
---

# AGY <-> Gemini Bridge (`agy-gemini-bridge`, v3.2.0)

Offload everyday and heavy reasoning from AGY CLI to Local `:11435` or Web Gemini, reading only condensed `03_ARCHIVE/<taskId>/<taskId>.result.md` back into AGY.

## 1. Single-Call Slash Dispatch (`/bridge`, `/agy-gemini-bridge`, `/bridge-usage`)

Make **one** native MCP call per slash command:

| Invocation | Single Native MCP Call |
| :--- | :--- |
| `/bridge on\|hybrid\|enforce\|off\|status\|pools` | `mcp_agy-gemini-bridge_bridge_autopilot(action="<action>")` |
| `/bridge usage` or `/bridge-usage` | `mcp_agy-gemini-bridge_bridge_usage(days=14)` |
| `/bridge jobs` | `mcp_agy-gemini-bridge_bridge_jobs(action="list")` |
| `/bridge handoff` | `mcp_agy-gemini-bridge_bridge_jobs(action="handoff", from_brain="latest")` |
| `/bridge <prompt>` | `mcp_agy-gemini-bridge_bridge_run(prompt="<prompt>", preset=..., compact=true)` |

## 2. Routing & Offload Judgment

- **Running Job**: On `[agy-bridge autopilot] Background ... job <job_id> ... is ALREADY RUNNING`, call `mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="<job_id>")` immediately.
- **Model & Pool Selection**:
  - Local `:11435` (`local_llm_auto=true`): handles short (`<= 6000` chars, no attachments) `everyday`, `summarize`, `translate`, `commit-msg`, `boilerplate`, `read-digest`, `wish-compress` at 0 cloud tokens.
  - `4 Neon` / `XHigh` (`360s`): unified default for `repo_planning` (resolve `files=[...]` first), `architecture`, `blind-audit`, `--files`, `--diff`, verdicts, everyday Q&A, comparisons, stacktraces, PR diffs, and writing.
  - `4 Hydrogen` / `High` (`240s`): optional fast fallback/override when heavy slots are busy or lower latency is desired.
  - `design-canvas`: diagrams, SVGs, illustrations (`<svg viewBox>` + canvas cards).
- **Poteto Presets & Compaction**: Pass `preset` (`wish-plan`, `wish-audit`, `wish-implement`, `wish-debug`, `wish-compress`, `wish-patch`) and `compact=true` (`include_full_text=false` unless needed); `compact_tool_stdout` trims oversized logs, `>6`-turn sessions emit drift hints, and `AGY_ENABLE_AUTO_FILE_BUNDLE=1` resolves `AGY_NEED_FILES`.
- **Browsers & Budgets**: Never launch surprise browsers (`browser_policy`: `existing-only` / `existing-first`, configurable `trigger_sensitivity`). Under `hybrid`/`enforce`, stay within `3` large files / `2,000` lines / `100 KiB` (`2+` docs when `repo_planning` is active).
- **Skip Only For**: Greetings, single-line git/test commands, tiny anchored edits (`<= 1-2` files), Swarm briefs, or `local-only` / `skip bridge`.

## 3. Deep Reference

For CLI flags (`setup`, `doctor`, `lint`, `eval-context`, `upgrade`, `patch-apply`, `factory`, `land`, `github-mcp`), 7-folder bus, `06_GEM_SLOTS/`, and red lines, read [references/MANUAL.md](./references/MANUAL.md).
