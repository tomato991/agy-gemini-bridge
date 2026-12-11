# AGY Gemini Bridge Rules (`agy-gemini-bridge`, v3.2.0)

Prefer eager MCP (`mcp_agy-gemini-bridge_bridge_*`) over shell `agy-bridge`.

1. **Running Jobs**: On `Background ... job <job_id> ... is ALREADY RUNNING`, call `bridge_jobs(action="wait", job_id="<job_id>")`.
2. **Routing & Presets**: Call `bridge_run(prompt=..., preset=..., compact=true)` (`include_full_text=false`, `wish-*` incl. `wish-patch`):
   - Local `:11435` (`local_llm_auto=true`): short triage/log-compress/extract (0 cloud tokens).
   - `4 Hydrogen` / `High` (fast default): digests, everyday Q&A, `<400L` audits; `design-canvas`: diagrams/SVGs.
   - `4 Neon` / `XHigh` (heavy): `repo_planning` (`files=[...]`, never whole repo), `>=400L` blind audits, diffs.
3. **Slash**: On `/bridge`, `/agy-gemini-bridge`, `/bridge-usage`, make **one** MCP call.
4. **Guard**: Respect `browser_policy` (`existing-only`/`existing-first`) & `trigger_sensitivity`. In `hybrid`, cap reads (`<=3` files / `2,000L` / `100 KiB`). Skip greetings, 1-line cmds, small edits, `local-only`.
5. **Swarm Workers**: No MCP/hooks inside workers; pass `agy-bridge run --project . --files "a,b" --mode auto --compact --prompt "..."`. Use `agy-bridge sidecar watch-swarm` instead of frequent `swarm_wait`.
6. **Cache & Zero-Step Hygiene**: Keep model & thinking fixed mid-session; hand off at natural `>=180K` boundaries; respect `<=45s` async waits and 1-shot `[Digest View]` overlays.
