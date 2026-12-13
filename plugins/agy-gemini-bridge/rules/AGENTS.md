# AGY Gemini Bridge Rules (`agy-gemini-bridge`, v3.2.0)

1. **Reads**: Keep `read_file` verbatim for edits and unclear intent. Budgets, large files (>=120 KiB), and minified lines are hints, not blocks. To explore, explicitly use agy-fast `quick_outline` then `read_slices` (<=150L), or `bridge_run(files=[...], background=true, compact=true, prompt=...)`. Never send secrets or a whole repo.
2. **Tools**: Use available bridge MCP tools. Discover Lazy tools before calling them. If unavailable, use `agy-bridge` CLI. On `/bridge`, `/agy-gemini-bridge`, `/bridge-usage`, make one bridge call.
3. **Jobs**: If ALREADY RUNNING, use `bridge_jobs(action="wait", job_id=...)` instead of resubmitting. Keep waits <=45s.
4. **Routing**: Respect `browser_policy`, `trigger_sensitivity` and `local-only`. Skip greetings, one-line commands and small edits. Use local triage for short logs, 4 Hydrogen / High for digests, 4 Neon / XHigh for heavy audits and `repo_planning`. Keep model and thinking fixed mid-session.
5. **Swarm**: No MCP/hooks inside workers; use `agy-bridge run --project . --files "a,b" --mode auto --compact --prompt "..."`. Prefer `agy-bridge sidecar watch-swarm` over frequent `swarm_wait`.
