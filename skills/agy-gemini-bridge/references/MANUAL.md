---
name: agy-gemini-bridge-manual
description: Full CLI, transport, 7-folder bus, Hot-MCP, Patch Factory, and telemetry reference for agy-gemini-bridge v3.1.0.
---

# AGY <-> Gemini Bridge Manual (`agy-gemini-bridge`, v3.1.0)

Standalone CLI requires Python 3.8+ (stdlib only; `rclone` optional for Google Drive sync / `pull-doc`). For AGY skill auto-discovery (`~/.agents/skills`), use `agy >= 1.5.16` (or pass `--legacy-skill` to `./install.sh` / `agy-bridge setup`); `agy >= 1.5.22` is recommended for native eager MCP tools and `/bridge` slash routing. Restart existing sessions (`agy -r <id>`) after upgrading.

## 1. Quick Setup, Diagnostics & Browser Authorization

```bash
agy-bridge setup
agy-bridge doctor
agy-bridge lint
agy-bridge browser status
```

- `doctor` and `browser status` are strictly read-only probes (`DevToolsActivePort`, `browser-harness`, live `browser_slots`, stale `mcp_server.py` processes, version lockstep).
- Chrome 147+ reuse: if `browser status` shows `browser_ready: false`, HTTP `403`, or `needs_connect`, run `agy-bridge browser connect --wait-allow 60` and click **Allow** in Chrome.
- Isolated CDP profile (`~/.config/agy-gemini-bridge/chrome-profile`, `127.0.0.1:9222`): `agy-bridge browser start` / `agy-bridge browser stop`.
- `browser_policy` in `~/.config/agy-gemini-bridge/guard.json` (`existing-only`, `existing-first` [default], `warm-pool`) is set via `agy-bridge guard browser-policy <policy>` or `AGY_BRIDGE_BROWSER_POLICY`.

## 2. 7-Folder Relay Bus (`~/.local/share/agy-gemini-bridge/bridge_work`)

Override root via `AGY_GEMINI_BRIDGE_ROOT` or `--bridge-root`; override Drive remote (`gdrive:AGY_GEMINI_BRIDGE`) via `AGY_GEMINI_BRIDGE_REMOTE` or `--remote` (`--no-sync` for offline runs).

- `00_STATE/`: `PROTOCOL.md`, `LEASE.json` (`idle` | `agy` | `gemini`), `LEASES/<taskId>.json`, `MANIFEST.json`, `sync_queue.jsonl`, `.bridge.lock` (`fcntl.flock`), `browser_slots/`.
- `01_INBOX/`: `<taskId>.md` sanitized task brief (Web Gemini read-only).
- `02_OUTBOX/`: `<taskId>.result.md` (atomic `.tmp` -> rename) or `<taskId>.partial.md`, plus `<taskId>_assets/`.
- `03_ARCHIVE/`: `<taskId>/<taskId>.result.md` archived by `collect` / `run` / `watch`.
- `04_SNAPSHOTS/`: `<repo>/` or `_tasks/<taskId>/<repo>/` (sanitized snapshots & `LATEST_DIFF.patch`; never `.git/` or secrets).
- `05_SCHEDULED/`: `SCHEDULED_TEMPLATES.md` for `gemini.google.com/scheduled`.
- `06_GEM_SLOTS/`: 5 fixed-ID `.txt` files (`01_PROTOCOL.txt`..`05_CONTEXT_EXTRA.txt`) updated in-place via `rclone copyto` for zero-reupload Gem binding (`02..05` reset on `collect` / `unlock`).

## 3. Fast Path (`run` / `ask`), `pack`, `relay` & Return Channels

### Single-Process Fast Path (`run` / `ask`, `presets`, `pools`)

```bash
agy-bridge presets --json
agy-bridge pools --json
agy-bridge run "Audit concurrency and return P0/P1 findings." \
  --project <repo> --files bridge.py --model "4 Neon" --thinking XHigh \
  --preset wish-audit --compact
```

- Combines sanitize + multi-pool route + relay + collect + scoped `LEASES/<taskId>.json` + isolated `04_SNAPSHOTS/_tasks/<taskId>/` in one command without requiring `rclone` unless `--remote` / `--with-drive` is set.
- Payloads `<= 48 KiB` (`DEFAULT_INLINE_TRANSPORT_BYTES = 49152`) inline directly (`all-inline`); larger multi-file payloads inline `<= 16 KiB` files and merge remaining text into one `.txt` bundle (`hybrid-single-bundle`). Synthetic `ClipboardEvent('paste')` injects up to `85,000` UTF-16 chars / `96 KiB` UTF-8 with `AGY_EOF` canary verification and `--disable-quic`.
- Local `:11435` (`local_llm_auto=true`) handles attachment-free `everyday`/`summarize`/`translate`/`commit-msg`/`boilerplate`/`read-digest`/`wish-compress` prompts (`<= 6000` auto / `<= 10000` explicit chars) at zero cloud tokens; Web Gemini rotates `/u/{i}/app` accounts (`flock` leases + cooldowns) and cascades (`4 Neon -> 4 Carbon -> 4 Hydrogen -> Pro -> Thinking -> Fast` -> optional `http-api`).
- Role-aware timeouts: `360s` (`4 Neon` High/XHigh, `4 Carbon` High/XHigh, any `XHigh`), `240s` (`4 Hydrogen` High), `180s` (`4 Carbon` Low). Mid-stream adaptive grace extends up to `min(360, max(120, timeout))` while generating; busy pools fast-fail at `15s` (`queued_async`) and sync MCP `bridge_run` auto-promotes at `120s` (`promoted_to_async`), persisting `.chat_url` sidecars early.

### Explicit Pack / Relay / Collect Workflow

```bash
agy-bridge pack --type blind-audit --title "Audit diff" --project <repo> \
  --files src/core.py --diff --model "4 Neon" --thinking High \
  --instructions "Report P0/P1/P2 findings. Start with # Result: <taskId>."
```

Return channels:
1. **Export to Docs (`pull-doc`)**: Click **Export to Docs** in Web Gemini, then run `agy-bridge pull-doc --task-id <taskId> --latest --collect` (filters `application/vnd.google-apps.document` and verifies `# Result: <taskId>` unless `--allow-unmatched-header`).
2. **Copy (`submit`)**: Click **Copy**, then run `agy-bridge submit --task-id <taskId> --clipboard` (or `--file -`) followed by `agy-bridge collect --task-id <taskId>`.
3. **`browser-harness`**: Explicit CDP `session_id` background tab (`max_parallel_tabs=6`, `max_heavy_tabs=4`, `launch_pace_seconds=1.5`, `AGY_BRIDGE_LEGACY_SINGLE_TAB=1` fallback); closes only its owned tab in `finally:`.
4. **`cdp`**: Direct Chrome `DevToolsActivePort` (including HTTP `404` on `/json/version`; `403` maps to pending Allow) or isolated `:9222`.
5. **`ego-browser`**: Standalone Ego Lite runtime (optional `--tool-mode create_image`; incompatible with `--reuse-existing`/`--no-launch`).
6. **`local-llm`**: `http://127.0.0.1:11435/v1/chat/completions` (`<= 10,000` chars, no `--attach`).
7. **`github-mcp`**: `--transport github-mcp` (`--writeback dom|github` -> `agy-bridge github-pull --task-id <taskId>`), gated by `.agy-bridge-policy.toml`.

`--mode auto` order: `browser-harness` -> `cdp` -> (fail closed if `--reuse-existing`/`--no-launch`) -> `ego-browser` -> `local-llm` -> `bundle`. Attachments upload sequentially and fail closed on timeout (`--upload-timeout`, `--debug-upload`, `--inline-small-attachment-fallback` off by default, single UTF-8 file `<= 32 KiB` only).

### Key CLI Flags & Subcommands

- Presets & output: `--preset <wish-plan|wish-audit|wish-implement|wish-debug|wish-compress|wish-patch>`, `--compact` / `--no-compact`, `--full-stdout`, `--no-cache`, `--account-url <url>`.
- Browser & upload: `--reuse-existing`, `--no-launch`, `--wait-allow <1..300>`, `--devtools-active-port-file <path>`, `--upload-timeout <5..180>`, `--debug-upload`.
- Hot-MCP & Patch Factory: `agy-bridge upgrade [--dry-run] [--skip-pull] [--json]` (per-epoch UDS `mcp_worker.py` hot-swap + `SIGUSR1` drain + `PREV_HEAD` rollback); `agy-bridge patch-apply <file_or_dash> [--repo .] [--base <sha>] [--dry-run] [--json]` (`AGY_PATCH_V1` 3-tier apply, anti-lazy-elision); `agy-bridge factory --spec <json> [--repo .] [--dry-run] [--json]`; `agy-bridge land <task_ids...> [--verify-cmd ...]`.
- Context Audit & Linting (v3.1.0): `agy-bridge lint [--json] [--skip-version-lockstep]` (checks prose byte budgets, `<=120`-line `mcp_shim.py`, public repo hygiene, fast-import AST hygiene, plugin schema, airgap policy contract, and version lockstep); `agy-bridge eval-context [--replicates 3] [--prune-delta 2.0] [--out-md ...] [--out-json ...]`.
- Parallel & Daemon Ops: `agy-bridge fanout --specs tasks.json --concurrency 2`, `agy-bridge daemon {start,status,stop,reset}`, `agy-bridge sync-worker {run-once,status}`, `agy-bridge watch [--once]`, `agy-bridge handoff --from-brain latest --project <repo> --out HANDOFF.md`.

## 4. Telemetry, Guard & Mandatory Red Lines

```bash
bridge-usage --days 14 --json
agy-bridge analytics --days 14 --format all --refresh
agy-bridge guard mode hybrid
agy-bridge guard sensitivity balanced
agy-bridge guard test-prompt "Audit architecture across 4 modules"
agy-bridge guard funnel --since 14d
```

- `guard.json` defaults: `mode="advisory"` (switchable to `hybrid` for non-blocking `PreInvocation` nudges + strict `PreToolUse` hard-blocking above `3` large files / `2,000` lines / `100 KiB`, `0.5x` soft-budget on `>= 8 KiB` command outputs, `900s` `in_progress` TTL), `browser_policy="existing-first"`, `trigger_sensitivity="balanced"`, `local_llm_auto=true`, `compact_output_default=true`, `reingest_mode="structured_digest"`.

### Mandatory Red Lines

1. **`--synthetic` Isolation**: All smoke tests, E2E probes, and verification runs calling `pack`, `relay`, `submit`, `pull-doc`, or `collect` MUST pass `--synthetic` (or `AGY_BRIDGE_SYNTHETIC=1`).
2. **Task-ID & Path Containment**: `--task-id` enforces `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`; all target paths must stay inside `bridge_work` / `worktree_root`.
3. **No Direct Drive Writes from Web Gemini**: Never prompt Web Gemini or Gems to write `.md`/`.py`/`.json` directly into `02_OUTBOX/`. Return via `pull-doc`, `submit`, `browser-harness`, `cdp`, or `ego-browser`.
4. **No Shell Combinators in Unattended Cron**: Never use `&&`, `;`, `||`, `|`, `$(...)`, or `$VAR` in unattended scheduled jobs; issue one plain command per call.
5. **Secret & Exclusion Hygiene**: Never upload `.git/`, `node_modules/`, `.venv/`, `__pycache__/`, `build/`, `dist/`, `.env*`, `*.pem`, `*.key`, `*adc*.json`, `*rclone.conf*`, `*token*`, or weights (`*.gguf`, `*.safetensors`, `*.pt`, `*.bin`).
6. **No Auth/CAPTCHA Bypass**: On Google login redirects or anti-bot gates, fail closed (`WebRelayAuthError`) for manual human resolution.
7. **Owned-Tab Isolation**: Only close task-owned tabs created by the relay; `browser stop` applies only to the dedicated isolated profile.
8. **Fail-Closed Attachments**: Never submit after partial/timed-out upload; keep inline fallback off unless explicitly enabled for one UTF-8 file `<= 32 KiB`.
9. **Single-Writer Lease & Public Hygiene**: Respect `LEASE.json`, `.bridge.lock`, atomic `.tmp` -> rename writes, and 0 CJK / 0 Emoji / 0 host paths in public docs.
