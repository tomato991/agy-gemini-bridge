# AGY Gemini Bridge Autopilot Rules (`agy-gemini-bridge`, v2.5.0)

Native eager MCP tools are mounted for this plugin (`mcp_agy-gemini-bridge_bridge_autopilot`, `mcp_agy-gemini-bridge_bridge_run`, `mcp_agy-gemini-bridge_bridge_jobs`, `mcp_agy-gemini-bridge_bridge_usage`). Treat them like official `swarm` / `schedule` controls rather than shelling out via `run_command`.

## Rules

1. **Honor Background Pre-Dispatch Immediately**: When a `<SYSTEM_MESSAGE>` states `[agy-bridge autopilot] Background Web Gemini job <job_id> ... is ALREADY RUNNING`, do **NOT** answer from scratch. Immediately call `mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="<job_id>")` and present/refine its returned result to save AGY quota.
2. **Prefer Native MCP Tools Over Shell**: For everyday Q&A/comparison/brainstorming/drafting/explaining (`everyday_intent_prompt`) or heavy multi-file/repo audits (`>=3` files `>300` lines, `heavy_intent_prompt`), call `mcp_agy-gemini-bridge_bridge_run` directly (use `model="4 Carbon", thinking="Low"` for quick everyday turns; `model="4 Neon", thinking="High"` for deep writing/architecture; pass `files`/`project`/`diff` when local context is needed; set `background=true` for non-blocking dispatch).
3. **Slash-Command & Toggle Discipline**: On `/bridge` or `/agy-gemini-bridge` (`on`, `off`, `enforce`, `status`, `usage`, `jobs`, `handoff`, or `<task>`) and `/bridge-usage`, make **one single** direct call to `mcp_agy-gemini-bridge_bridge_autopilot`, `bridge_usage`, `bridge_jobs`, or `bridge_run` (never fire redundant parallel MCP calls on toggle/status turns, since `autopilot(status)` already includes `today` usage counters).
4. **Skip Only for Trivial/Local Work**: Do NOT offload greetings, single-line git/test commands, line-anchored small edits, or turns where the user explicitly says `local-only` / `不走 bridge` / `skip bridge`.
