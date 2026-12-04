---
name: bridge
description: >-
  Toggle and control persistent background AGY-Gemini Bridge Autopilot (just like /swarm or /schedule):
  turn background auto-triggering & Warm Ego Lite Tab Pool ON/OFF (`/bridge on`, `/bridge off`, `/bridge hybrid`, `/bridge enforce`),
  inspect live status/jobs (`/bridge status`, `/bridge jobs`), export session handoff (`/bridge handoff`),
  check token savings (`/bridge usage`), or immediately offload a prompt (`/bridge <task>`).
---

# `/bridge` — Persistent Background Bridge Autopilot Control (v2.10.1)

Use the native eager MCP tools from `agy-gemini-bridge` directly (never shell out to `agy-bridge` when the native MCP tools are available).

## Command Routing

Match the user's arguments after `/bridge`:

| Invocation | Action |
| :--- | :--- |
| `/bridge` or `/bridge on` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="on")` — enables persistent background Autopilot (`advisory` + `everyday_auto` + `background_dispatch`) and pre-warms the Warm Ego Lite Tab Pool daemon in the background. |
| `/bridge hybrid` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="hybrid")` — enables Autopilot in `hybrid` mode (non-blocking prompt nudges + strict `PreToolUse` hard-blocking when read budgets exceed 3 large files or 2,000 lines / 100 KiB). |
| `/bridge enforce` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="enforce")` — enables Autopilot in strict `enforce` mode (hard-blocks `>=3` large files or `>=2000` lines / `100 KiB` reads until offloaded). |
| `/bridge off` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="off")` (pass `stop_daemon=true` if the user asks to also stop the background warm pool). |
| `/bridge status` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="status")` — reports Autopilot flags, guard mode, Warm Pool daemon state, active background jobs, and today's token savings. |
| `/bridge usage` | Call `mcp_agy-gemini-bridge_bridge_usage()` — reports invocations, Bridge tokens consumed, AGY saved tokens, and auto-trigger funnel. |
| `/bridge jobs` | Call `mcp_agy-gemini-bridge_bridge_jobs(action="list")` — lists active & recent background autopilot jobs (supports `status`, `wait` [returns non-error `still_running` while active], `cancel`). |
| `/bridge handoff` | Call `mcp_agy-gemini-bridge_bridge_jobs(action="handoff", from_brain="latest")` — exports a sanitized `<=24 KiB` `HANDOFF.md` for quota relay. |
| `/bridge <prompt>` | Call `mcp_agy-gemini-bridge_bridge_run(prompt="<prompt>")` — offloads immediately to Web Gemini (or Local `:11435` fallback). |

## Reporting Back

Keep the confirmation crisp: state whether Autopilot is `ON` or `OFF`, active guard mode (`advisory`/`hybrid`/`enforce`), `everyday_auto` + `background_dispatch` state, Warm Pool status (`ready`/`warming`/`stopped`), and note that once `ON`, eligible everyday prompts and heavy reads automatically trigger in the background across sessions.
