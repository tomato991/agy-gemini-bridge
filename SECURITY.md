# Security & Privacy Policy (`agy-gemini-bridge`)

## Local-First Privacy Architecture

`agy-gemini-bridge` is designed to cut token spend without compromising repository confidentiality or credentials:

1. **Zero Third-Party Runtime Dependencies**: The core Python CLI, MCP server, Guard hooks, and OpenCode/Pi/omp plugins rely strictly on the Python `3.8+` standard library and Node.js built-in modules (`node:fs`, `node:crypto`, `node:child_process`).
2. **Zero Remote Telemetry / Zero Phone-Home**: All metrics (`offload_events.jsonl`, `guard_funnel.jsonl`) stay strictly on your local disk under `~/.local/share/agy-gemini-bridge/telemetry/` (mode `0o600`). Nothing is ever sent to any external analytics server.
3. **Automatic Secret & Path Redaction (`sanitizer.py`)**: Before any prompt, diff, or file excerpt is dispatched to Web Gemini, `sanitizer.py` strips `.env` files, private keys, Bearer/OAuth tokens, API keys (`sk-`, `AIza`, `ghp_`, `xoxb-`), proxy credentials, and sensitive binary/lock artifacts.
4. **Repository Airgap & Private-Remote Guardrails (`.agy-bridge-policy.toml`)**:
   - Place `.agy-bridge-policy.toml` in any private repository with `airgap = true` (or configure restricted remote rules) to hard-block external Web Gemini or GitHub MCP uploads while keeping local `:11435` LLM and deterministic Tier-0 AST digestion available.
   - Private RFC1918 and internal corporate git remotes are hard-blocked from external sync by `patch_factory.py` and `github_mcp.py` (enforced continuously by `bridge_lint.py`).
5. **Least-Privilege Local IPC & Safe Rollback**:
   - Hot-MCP Unix domain sockets and spill files use restrictive `0o600` permissions.
   - Sidecar digest lookups enforce canonical `realpath` containment inside `bridge_work/` (blocking path traversal).
   - Multi-host config edits (Claude Code, Amp, Hermes) always write a `.bak.pre-agy-bridge` backup first and remove only bridge-owned entries on `--uninstall`.
   - `install.sh` refuses to mutate live host `systemd` or `launchd` services when executed inside an isolated `$HOME` or test harness.

## Browser Session & Remote Debugging Scope

When you enable `chrome://inspect/#remote-debugging` (or `agy-bridge browser start`), `agy-gemini-bridge` only interacts with your local loopback CDP endpoint (`127.0.0.1`) to submit prompts to `gemini.google.com/app` tabs. No inbound network ports are exposed publicly, and you can switch to pure local `:11435` LLM or pure zero-step local compaction (`mode="hybrid"` with no browser) at any time.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories at:
`https://github.com/tomato991/agy-gemini-bridge/security/advisories`

Include reproduction steps, affected component (`sanitizer.py`, `agy_guard.py`, `install.sh`, plugins, etc.), and impact. We aim to acknowledge reports within 48 hours.
