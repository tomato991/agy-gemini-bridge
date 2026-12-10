# AGY Gemini Bridge Rules (`agy-gemini-bridge`, v3.2.0)

Use eager MCP (`mcp_agy-gemini-bridge_bridge_*`) over shell `agy-bridge`.

1. **Running Jobs**: On `[agy-bridge autopilot] Background ... job <job_id> ... is ALREADY RUNNING`, call `mcp_agy-gemini-bridge_bridge_jobs(action="wait", job_id="<job_id>")`.
2. **Routing & Presets**: Call `mcp_agy-gemini-bridge_bridge_run(prompt=..., preset=..., compact=true)` (`include_full_text=false`, `wish-*` incl. `wish-patch`):
   - Local `:11435` (`local_llm_auto=true`): short (`<=6000` chars, no attach) `everyday`/`summarize`/`translate`/`wish-compress` (0 cloud tokens).
   - `4 Neon` / `XHigh` (default): `repo_planning` (`files=[...]`, never whole repo), `blind-audit`, `files`, `diff`, verdicts, and everyday Q&A/writing.
   - `4 Hydrogen` / `High`: optional fast fallback/override; `design-canvas`: diagrams/SVGs.
3. **Slash**: On `/bridge`, `/agy-gemini-bridge`, `/bridge-usage`, make **one** MCP call.
4. **Guard**: No surprise browsers (`browser_policy` = `existing-only`/`existing-first`; `trigger_sensitivity` configurable). In `hybrid`, cap reads at `3` files/`2,000` lines/`100 KiB` (trims large logs; `>6`-turn drift hints). Skip greetings, 1-line cmds, small edits, `local-only`.
5. **Swarm Workers**: No MCP/hooks inside swarm workers; put `agy-bridge run --project . --files "a,b" --mode auto --compact --prompt "..."` in heavy briefs. Use `agy-bridge sidecar watch-swarm` instead of frequent `swarm_wait` polling.
6. **Cache & Zero-Step Hygiene**: Keep model and thinking level fixed mid-session (switching busts prefix cache); hand off at natural `>=180K` boundaries; respect `<=45s` async bridge waits and 1-shot `[Digest View]` overlays.
