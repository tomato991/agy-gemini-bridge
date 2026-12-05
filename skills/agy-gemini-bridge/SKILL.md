---
name: agy-gemini-bridge
description: >-
  PROACTIVE & MANDATORY pre-flight offload gate (default ON) for BOTH everyday conversations
  (research/Q&A, option comparison, trade-offs, brainstorming, drafting/polishing/
  translating/summarizing, principle explanations, code review) AND heavy reading
  (>=3 large files >300 lines), repo-wide architecture exploration, blind code
  audits, external Deep Research, Python-sandbox data analysis, Canvas design/
  content drafting, and daily intelligence. Offloads via native eager MCP tools
  (`mcp_agy-gemini-bridge_bridge_*`) + existing Chrome (`browser-harness`/`cdp`) or
  optional Warm Tab Pool (`run`/`ask`/`fanout`), GitHub MCP (`--transport github-mcp`),
  or local :11435 4B LLM (<=10K chars, 0 cloud tokens).
---

# AGY <-> Gemini Bridge (`agy-gemini-bridge`, v3.0.0 Hot-MCP, Transport Hardening & Patch Factory)

Background Autopilot is **ON by default** with Zero-Restart Hot-MCP (`mcp_shim.py` + per-epoch UDS `mcp_worker.py` + XDG/symlink deploy + `agy-bridge upgrade`), `<=85k` synthetic paste (`AGY_EOF` canary + `--disable-quic` + single-`.txt` bundle upload), Dual-End Git Co-Maintenance (`AGY_PATCH_V1` `wish-patch`, `patch-apply`, parallel `factory`, `land`), safe existing-Chrome-first `browser_policy` defaults (`existing-only` / `existing-first`, `auto_warm_daemon=False` unless `warm-pool`, `existing_attached_bg_dispatch=False`), `hybrid` / `advisory` / `enforce` guard modes (`/bridge hybrid` or `agy-bridge guard mode hybrid`), Multi-Pool Gemini Routing (`local_llm_auto=True`, multi-account Web `/u/{i}/app` rotation, model cascade, opt-in HTTP API), Poteto-Mode presets + re-ingestion compaction, and Smart Trigger Engine v3.0.0 (`trigger_sensitivity`: `conservative` | `balanced` [default] | `proactive`). Use `/agy-gemini-bridge`, `/bridge`, or `/bridge-usage` right inside AGY CLI.

## 1. Instant Slash-Command Dispatch (Single Native MCP Call)

Make **ONLY ONE** direct call to the native eager MCP tools (never chain redundant parallel MCP calls on toggle/status turns):

| User Input | Single Native MCP Call |
| :--- | :--- |
| `/agy-gemini-bridge on` or `/bridge on` | `mcp_agy-gemini-bridge_bridge_autopilot(action="on")` |
| `/agy-gemini-bridge hybrid` or `/bridge hybrid` | `mcp_agy-gemini-bridge_bridge_autopilot(action="hybrid")` |
| `/agy-gemini-bridge enforce` or `/bridge enforce` | `mcp_agy-gemini-bridge_bridge_autopilot(action="enforce")` |
| `/agy-gemini-bridge off` or `/bridge off` | `mcp_agy-gemini-bridge_bridge_autopilot(action="off")` |
| `/agy-gemini-bridge` or `.../status` | `mcp_agy-gemini-bridge_bridge_autopilot(action="status")` |
| `/agy-gemini-bridge pools` or `/bridge pools` | `mcp_agy-gemini-bridge_bridge_autopilot(action="pools")` |
| `/agy-gemini-bridge usage` or `/bridge-usage` | `mcp_agy-gemini-bridge_bridge_usage(days=14)` |
| `/agy-gemini-bridge jobs` or `/bridge jobs` | `mcp_agy-gemini-bridge_bridge_jobs(action="list")` |
| `/agy-gemini-bridge handoff` or `/bridge handoff` | `mcp_agy-gemini-bridge_bridge_jobs(action="handoff", from_brain="latest")` |
| `/agy-gemini-bridge <prompt>` or `/bridge <prompt>` | `mcp_agy-gemini-bridge_bridge_run(prompt="<prompt>", preset=..., compact=..., include_full_text=...)` |

## 2. Core Offload, Hot-MCP, Patch Factory & Multi-Pool Router (v3.0.0)

- **Zero-Restart Hot-MCP & `agy-bridge upgrade` (`mcp_shim.py`, `mcp_worker.py`, `upgrade_ops.py`)**: `mcp_shim.py` keeps `stdio` handshake alive across worker hot-swaps over per-epoch Unix sockets (`epoch_<id>.sock`), enforces safe-read vs fail-closed mutating EOF fuses (`-32098`), emits `notifications/tools/list_changed` on epoch flips, and deploys via XDG paths + symlink SSOT (`./install.sh --symlink`, `agy-bridge upgrade`).
- **Transport Hardening (`network_profile.py`, `web_relay.py`, `relay_daemon.py`)**: Unifies Chromium/HTTPS proxy routing (`--disable-quic` always set), injects isolated page-context `ClipboardEvent('paste')` up to `85,000` UTF-16 chars / `96 KiB` UTF-8 with `AGY_EOF` canary verification, and consolidates multi-file text uploads into a single `.txt` bundle with `12.0s` stall fallback.
- **Dual-End Git Co-Maintenance (`patch_applier.py`, `patch_factory.py`)**: Use `--preset wish-patch` for zero-escape `AGY_PATCH_V1` anchored diffs (enforcing anti-lazy-elision), apply deterministically via `agy-bridge patch-apply`, orchestrate parallel worktree compile-repair slots into `refs/bridge/verified/<id>` via `agy-bridge factory --spec ...`, and merge verified commits cleanly via `agy-bridge land <task_ids...>`.
- **Multi-Pool Gemini Router (`pool_router.py`) & Local `:11435` Fast-Path**: `local_llm_auto=True` routes short (`<= 6000` chars, no attachments) `everyday`, `summarize`, `translate`, `commit-msg`, `boilerplate`, `read-digest`, and `wish-compress` tasks to Local `:11435` via TTL-cached health probes (`local_llm_health_ttl_s=30`) at zero cloud tokens. Web Gemini rotates across configured `/u/{i}/app` accounts (`gemini_account_indices` / `gemini_account_urls`) with `flock` leases and cooldowns, cascading across models (`4 Neon -> 4 Carbon -> 4 Hydrogen -> Pro -> Thinking -> Fast`) and optional `http-api`. Inspect anytime via `agy-bridge pools` or `bridge_autopilot(action="pools")`.
- **Poteto-Mode Presets & Re-Ingestion Compaction (`prompt_presets.py`)**: Use `--preset wish-plan|wish-audit|wish-implement|wish-debug|wish-compress|wish-patch` and `--compact` (or `bridge_run(preset=..., compact=..., include_full_text=...)` and `agy-bridge presets`) for Inverse Pyramid prompts and a `~78`-token `OUTPUT CONTRACT (STRICT):` (`file:line`, `symbol`, `VERIFY:`). Oversized outputs archive verbatim on disk while AGY re-ingestion (`bridge_run` / `bridge_jobs(action="wait", include_full_text=...)`) returns a structured digest (`reingest_mode="structured_digest"`, `reingest_max_chars=6000`) unless `include_full_text=True` or `--full-stdout` is set.
- **Smart Inline Attachments & 3-Tier `<2ms` Pre-Dispatch**: `DEFAULT_INLINE_TRANSPORT_BYTES` (`49152` / `48 KiB`) and `<= 85k` UTF-16 (`96 KiB` UTF-8) synthetic paste transport eliminate small-file upload failures (`all-inline`), while larger sets inline `<= 16 KiB` files and merge remaining text into one `.txt` bundle (`hybrid-single-bundle`). `PreInvocation` performs `<2ms` cached local-health checks across `predispatch_tiers` (`everyday`, `research`, `heavy_explicit`).
- **Smart Trigger Engine (`agy_guard.py`, v3.0.0)**: Evaluates the whole prompt across clauses with Layer-0 exemptions (`LOCAL_GIT_ONLY_RE`, weak-pair `+1` cap, `TRIVIAL_LOCAL_RE`, `LIGHT_EDIT_ANCHOR_RE`, subagent/worker brief exemptions), eliminates `everyday` -> `heavy` siphoning under session read pressure, requires `>= 2` distinct file references for `local_multi_doc`, unlocks high-value `action + object` / engineering consultation / dual-bonus deep follow-up recall, and detects pasted stacktraces/CI logs, PR diff reviews, and engineering test/script writing (`4 Hydrogen` / `High`), while mixed heavy prompts (e.g., `"fix line 10 AND audit the entire architecture"`) remain `heavy` (`4 Neon` / `XHigh`).
- **`hybrid` Guard Mode, TTL Lock Expiry & Telemetry Hardening**: Enable `mode="hybrid"` via `/bridge hybrid` or `agy-bridge guard mode hybrid` (or `bridge_autopilot(action="hybrid")`) for non-blocking prompt nudges paired with strict `PreToolUse` hard-blocking once read budgets exceed `3` large files or `2,000` lines / `100 KiB`. Large search/command outputs (`>= 8 KiB`) accrue `0.5x` soft-budget bytes (`cum_read_bytes`), `bridge_status="in_progress"` auto-expires after a `900s` TTL, collection recognizes `02_OUTBOX/*.result.md`, `bridge_jobs` (`status`/`collect`/`result`/`get`), and CLI `jobs wait|collect`, and `Stop` audits classify active async runs as `background_in_flight` (excluded from uncollected failure rates).
- **Role-Aware 3-Tier Model Routing & Timeouts (`bridge_run` / `agy-bridge run`)**:
  - `model="4 Neon", thinking="XHigh"` (default `360s`, also `360s` for `4 Neon / High` and `4 Carbon / High|XHigh`): Use **ONLY** for deep planning (`architecture`, `repo_planning` across resolved doc paths `files=[...]`), heavy audits (`blind-audit`, `files`, `diff`), and concise final review verdicts.
  - `model="4 Hydrogen", thinking="High"` (default `240s`): Built-in default for everyday Q&A/doc/comparisons/stacktraces/PR diff review (`research` without `files`/`diff`) AND Web Gemini code/prose/test writing execution (`content-draft`, `design-canvas`, `data-analysis`).
  - `model="4 Carbon", thinking="Low"` (default `180s`): Optional manual override for fast conceptual Q&A.
- **Multi-Tab Parallel 6-Slot / 4-Heavy Scheduler**: `browser-harness` runs up to `6` parallel background tabs via explicit CDP `session_id` without stealing foreground focus (`max_heavy_tabs=4` deadlock-free heavy lane, `max_concurrent_bg_jobs=12` queued jobs, `1.5s` global launch pacer, adaptive circuit breaker, and isolated `04_SNAPSHOTS/_tasks/<taskId>/` snapshots).
- **15s Fast-Fail, 120s Auto-Promote & `.chat_url` Recovery**: Busy slots fail fast into `queued_async` after `15s`; sync `bridge_run` auto-promotes to `promoted_to_async` at `120s` (resume via `bridge_jobs(action="wait", job_id="<job_id>")`). Workers persist `.chat_url` sidecars early and surface `chat_url` on wait, error, and promotion payloads for direct recovery.
- **Safe `existing-only` Nudge-Only & Opt-In Attached-Chrome Pre-Dispatch**: By default (`existing_attached_bg_dispatch=false`), `PreInvocation` under `existing-only` or `existing-first` NEVER spawns background Chrome or `WarmPoolDaemon` jobs; setting `existing_attached_bg_dispatch=true` in `guard.json` allows fast attached-Chrome readiness probing before background pre-dispatch when a free slot is open. Under `warm-pool` with a live daemon, honor `[agy-bridge autopilot] Background Web Gemini job <job_id> ... is ALREADY RUNNING` via `bridge_jobs(action="wait", job_id="<job_id>")`.
- **Multi-Doc 2-File Trigger & Deduplication**: Repeated reads of the same file are deduplicated; when `repo_planning` is active, reading `2+` substantial docs promotes to offload (`bridge_run(project=".", files=[...], model="4 Neon", thinking="XHigh")`); otherwise the `>= 3` large files (`> 300` lines each) gate applies. Read ONLY the condensed `03_ARCHIVE/<taskId>/<taskId>.result.md` (or `02_OUTBOX/<taskId>.result.md`) after offloading.
- **Sensitivity & Diagnostics**: Tune via `agy-bridge setup --trigger-sensitivity <conservative|balanced|proactive>` or `agy-bridge guard sensitivity <level>`, inspect via `agy-bridge guard test-prompt "<prompt>"`, and verify slot telemetry and stale MCP sessions via read-only `agy-bridge doctor`.
- **Skip Only For**: Trivial greetings, pure local git/test commands, single-file line-anchored edits (`<= 1-2` files) without planning/audit clauses, Swarm worker briefs, or explicit `local-only` / `skip bridge`.

## 3. Deep Reference (Read On Demand Only)

For full CLI flags, `setup`/`doctor`, `browser_policy`, 7-folder bus layout, `06_GEM_SLOTS/` Gem binding, Chrome 147+ `browser connect`, `pull-doc`, `fanout`, `github-mcp`, and `systemd` telemetry timers, read [references/MANUAL.md](./references/MANUAL.md).
