# AGY Gemini Bridge Rules (`agy-gemini-bridge`, v3.2.0)

Use eager MCP (`mcp_agy-gemini-bridge_bridge_*`) over shell `agy-bridge`.

1. **Running Jobs**: On `[agy-bridge autopilot] Background ... job <job_id> ... is ALREADY RUNNING`, call `mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="<job_id>")`.
2. **Routing & Presets**: Call `mcp_agy-gemini-bridge_bridge_run(prompt=..., preset=..., compact=true)` (`include_full_text=false`, `wish-*` incl. `wish-patch`):
   - Local `:11435` (`local_llm_auto=true`): short (`<=6000` chars, no attach) `everyday`/`summarize`/`translate`/`wish-compress` (0 cloud tokens).
   - `4 Neon` / `XHigh`: `repo_planning` (pass `files=[...]`, never whole repo), `blind-audit`, `files`, `diff`, verdicts.
   - `4 Hydrogen` / `High`: default everyday Q&A, comparisons, writing.
   - `4 Carbon` / `Low`: manual override; `task_type="design-canvas"`: diagrams/SVGs/illustrations.
3. **Slash**: On `/bridge`, `/agy-gemini-bridge`, `/bridge-usage`, make **one** MCP call (`bridge_autopilot`, `bridge_usage`, `bridge_jobs`, `bridge_run`).
4. **Browsers & Compact Guard**: Never launch surprise browsers (`browser_policy` = `existing-only`/`existing-first`; `trigger_sensitivity` configurable). In `hybrid`, stay within `3`-file/`2,000`-line/`100 KiB`; compact guard trims oversized logs and adds `>6`-turn drift hints. Skip greetings, single-line cmds, small edits, Swarm briefs, `local-only`.
