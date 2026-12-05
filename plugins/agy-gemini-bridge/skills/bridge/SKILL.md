---
name: bridge
description: >-
  Toggle and control persistent background AGY-Gemini Bridge Autopilot (just like /swarm or /schedule):
  turn background auto-triggering & Warm Ego Lite Tab Pool ON/OFF (`/bridge on`, `/bridge off`, `/bridge hybrid`, `/bridge enforce`),
  inspect live status/jobs (`/bridge status`, `/bridge jobs`), export session handoff (`/bridge handoff`),
  check token savings (`/bridge usage`), or immediately offload a prompt (`/bridge <task>`).
---

# `/bridge` — Persistent Background Bridge Autopilot Control (v3.0.0)

Use the native eager MCP tools from `agy-gemini-bridge` directly (never shell out to `agy-bridge` when the native MCP tools are available).

## Command Routing

Match the user's arguments after `/bridge`:

| Invocation | Action |
| :--- | :--- |
| `/bridge` or `/bridge on` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="on")` — enables persistent background Autopilot (`advisory` + `everyday_auto` + `background_dispatch`) and pre-warms the Warm Ego Lite Tab Pool daemon in the background. |
| `/bridge hybrid` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="hybrid")` — enables Autopilot in `hybrid` mode (non-blocking prompt nudges + strict `PreToolUse` hard-blocking when read budgets exceed 3 large files or 2,000 lines / 100 KiB). |
| `/bridge enforce` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="enforce")` — enables Autopilot in strict `enforce` mode (hard-blocks `>=3` large files or `>=2000` lines / `100 KiB` reads until offloaded). |
| `/bridge off` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="off")` (pass `stop_daemon=true` if the user asks to also stop the background warm pool). |
| `/bridge status` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="status")` — reports Autopilot flags, guard mode, Warm Pool daemon state, 3-tier `predispatch_tiers`, `reingest_mode`, active background jobs, and today's token savings. |
| `/bridge pools` | Call `mcp_agy-gemini-bridge_bridge_autopilot(action="pools")` — reports live multi-pool readiness across Local `:11435`, Web Gemini `/u/{i}/app` accounts, opt-in HTTP API, and Warm Pool. |
| `/bridge usage` | Call `mcp_agy-gemini-bridge_bridge_usage()` — reports invocations, Bridge tokens consumed, AGY saved tokens, pool/preset counters, and auto-trigger funnel. |
| `/bridge jobs` | Call `mcp_agy-gemini-bridge_bridge_jobs(action="list")` — lists active & recent background autopilot jobs (supports `status`, `wait` [with `include_full_text=true|false`, returning non-error `still_running` while active], `cancel`). |
| `/bridge handoff` | Call `mcp_agy-gemini-bridge_bridge_jobs(action="handoff", from_brain="latest")` — exports a sanitized `<=24 KiB` `HANDOFF.md` for quota relay. |
| `/bridge <prompt>` | Call `mcp_agy-gemini-bridge_bridge_run(prompt="<prompt>", preset=..., compact=..., include_full_text=...)` — offloads via Multi-Pool Router (Local `:11435` fast-path for short everyday/compress prompts, multi-account `/u/{i}/app` Web Gemini with cascade failover and `<=85k` synthetic paste, or opt-in HTTP API; supports `wish-patch` for `AGY_PATCH_V1`). |

For Zero-Restart Hot-MCP upgrades and Dual-End Git Co-Maintenance outside MCP, use CLI commands `agy-bridge upgrade`, `agy-bridge patch-apply`, `agy-bridge factory`, and `agy-bridge land`.

## Reporting Back

Keep the confirmation crisp: state whether Autopilot is `ON` or `OFF`, active guard mode (`advisory`/`hybrid`/`enforce`), `everyday_auto` + `background_dispatch` + `local_llm_auto` state, Warm Pool status (`ready`/`warming`/`stopped`), and note that once `ON`, eligible prompts auto-dispatch across the 3-tier pre-dispatch tiers (`everyday`, `research`, `heavy_explicit`) in the background.
