---
name: bridge
description: >-
  Control persistent AGY-Gemini Bridge Autopilot (/bridge on, off, hybrid,
  enforce, status, pools, usage, jobs, handoff, or <prompt>).
---

# `/bridge` — Bridge Autopilot Control (v3.2.0)

Use mounted native MCP tools directly (one call per slash turn):

| Invocation | Single Native MCP Call |
| :--- | :--- |
| `/bridge` or `/bridge on` | `mcp_agy-gemini-bridge_bridge_autopilot(action="on")` |
| `/bridge hybrid` | `mcp_agy-gemini-bridge_bridge_autopilot(action="hybrid")` |
| `/bridge enforce` | `mcp_agy-gemini-bridge_bridge_autopilot(action="enforce")` |
| `/bridge off` | `mcp_agy-gemini-bridge_bridge_autopilot(action="off")` (`stop_daemon=true` if asked) |
| `/bridge status` | `mcp_agy-gemini-bridge_bridge_autopilot(action="status")` |
| `/bridge pools` | `mcp_agy-gemini-bridge_bridge_autopilot(action="pools")` |
| `/bridge usage` | `mcp_agy-gemini-bridge_bridge_usage()` |
| `/bridge jobs` | `mcp_agy-gemini-bridge_bridge_jobs(action="list")` |
| `/bridge handoff` | `mcp_agy-gemini-bridge_bridge_jobs(action="handoff", from_brain="latest")` |
| `/bridge <prompt>` | `mcp_agy-gemini-bridge_bridge_run(prompt="<prompt>", preset=..., compact=true)` |

`design-canvas`: diagrams/SVGs; compact guard trims logs + `>6`-turn drift hints.

CLI: `agy-bridge upgrade`, `lint`, `eval-context`, `patch-apply`, `factory`, `land`.

Report crisply: Autopilot `ON`/`OFF`, guard mode (`advisory`/`hybrid`/`enforce`), `local_llm_auto`, and Warm Pool status (`ready`/`warming`/`stopped`).
