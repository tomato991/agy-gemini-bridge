# AGY Gemini Bridge Rules (`agy-gemini-bridge`, v3.1.0)

Prefer mounted eager MCP tools (`mcp_agy-gemini-bridge_bridge_*`) over shell `agy-bridge`.

1. **Honor Running Jobs**: On `<SYSTEM_MESSAGE>` `[agy-bridge autopilot] Background ... job <job_id> ... is ALREADY RUNNING`, call `mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="<job_id>")`.
2. **Routing & Presets**: Offload via `mcp_agy-gemini-bridge_bridge_run(prompt=..., preset=..., compact=true)` (`include_full_text=false`, `preset="wish-*"` incl. `wish-patch`):
   - Local `:11435` (`local_llm_auto=true`): short (`<=6000` chars, no attach) `everyday`/`summarize`/`translate`/`wish-compress` (0 cloud tokens).
   - `model="4 Neon", thinking="XHigh"`: `repo_planning` (pass specific `files=[...]`, never whole repo), `blind-audit`, `files`, `diff`, verdicts.
   - `model="4 Hydrogen", thinking="High"`: default for everyday Q&A, comparisons, and writing.
   - `model="4 Carbon", thinking="Low"`: optional manual override.
3. **Slash Discipline**: On `/bridge`, `/agy-gemini-bridge`, or `/bridge-usage`, make **one** MCP call (`bridge_autopilot`, `bridge_usage`, `bridge_jobs`, or `bridge_run`).
4. **Browsers & Skip**: Never launch surprise browsers (`browser_policy` = `existing-only`/`existing-first`; `trigger_sensitivity` configurable). Under `hybrid`, honor the `3`-file / `2,000`-line / `100 KiB` read budget. Skip only greetings, single-line git/test cmds, small anchored edits, Swarm briefs, or `local-only`.
