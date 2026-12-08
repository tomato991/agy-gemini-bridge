---
name: agy-gemini-bridge-manual
description: Full CLI, transport, 7-folder bus, Hot-MCP, Patch Factory, and telemetry reference for agy-gemini-bridge v3.2.0.
---

# AGY <-> Gemini Bridge Manual (`agy-gemini-bridge`, v3.2.0)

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
- Local `:11435` (`local_llm_auto=true`) handles attachment-free `everyday`/`summarize`/`translate`/`commit-msg`/`boilerplate`/`read-digest`/`wish-compress` prompts (`<= 6000` auto / `<= 10000` explicit chars) at zero cloud tokens; Web Gemini defaults to `4 Neon` / `XHigh`, rotates `/u/{i}/app` accounts (`flock` leases + cooldowns), and cascades (`4 Neon -> 4 Hydrogen -> Pro -> Thinking -> Fast` -> optional `http-api`; `4 Carbon` retired).
- Role-aware timeouts: `360s` (`4 Neon` High/XHigh, any `XHigh`), `240s` (`4 Hydrogen` High optional fallback/override), `180s` (`Low` override). Mid-stream adaptive grace extends up to `min(360, max(120, timeout))` while generating; busy pools fast-fail at `15s` (`queued_async`) and sync MCP `bridge_run` auto-promotes at `120s` (`promoted_to_async`), persisting `.chat_url` sidecars early.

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
- **Dual-End Git Co-Maintenance (`patch_applier.py`, `patch_factory.py`)**: `--preset wish-patch` emits `AGY_PATCH_V1` anchored diffs banning lazy `# ... existing code` elisions (`LAZY_ELISION_REJECTED`); `agy-bridge patch-apply` applies patches in `0.31 ms` across 3 tiers (`Exact -> AST symbol -> git merge-file`) with CRLF/BOM and symlink-parent containment; `agy-bridge factory --spec ...` enforces `.agy-bridge-policy.toml` private-remote blocks (`*.wd.in`, RFC1918, `airgap`), 6 routing gates, `<=90 KB` AST stubs, detached worktree compile-repair (`try/finally` cleanup), and Octopus batch pre-merge verification into `refs/bridge/verified/<id>` before `agy-bridge land <task_ids...>`.
- **Hot-MCP & Context Audit (`mcp_shim.py`, `mcp_worker.py`, `upgrade_ops.py`, `fast_cli.py`, `bridge_lint.py`, `eval_context_ablation.py`)**: Frozen `118`-line `mcp_shim.py` (`_read_exact`, `_CTX_ENV` cache, `SAFE_RETRY_TOOLS` + `flock`, `-32098` mutating EOF fuse) connects to multi-threaded per-epoch `mcp_worker.py` (`SchemaCompatAdapter`, `SIGUSR1` `DrainController`, `0o600` UDS, macOS `<=103`-byte fallback); `agy-bridge upgrade` runs `py_compile` + `<1 ms` ping pre-gate and atomic `active_epoch.json` flips with `PREV_HEAD` rollback; `fast_cli.py` dispatches lightweight commands without importing `bridge.py`; `agy-bridge lint` enforces 9 invariants (including `single_extract_js_ssot` and `mcp_tool_cap_yagni` `<= 8` tools) and `agy-bridge eval-context` audits context pruning.
- **Stream Settling, 4-Tier DOM/SVG Extraction & Native Upload (`web_relay.py`, `relay_daemon.py`)**: Unified `StreamSettleTracker` (shared across CDP, `browser-harness`, and `WarmPoolDaemon`) sets `ack = (response_count > baseline_count) or stop_visible`, settles only when `not stop_visible`, `stable_hits >= 3`, and `stable_span_s >= 2.0`, and normalizes `"Show thinking"` collapse/toggle state against flicker. `EXTRACT_RESPONSE_MARKDOWN_JS` SSOT extracts `code-block pre code` -> inline `<svg viewBox>` (`XMLSerializer` -> fenced `svg`) -> `immersive-entry-chip` / `design-canvas` / `content-draft` card DOM -> text fallback with bare `"SVG"` / `"Code"` sentinel retry. `_upload_playwright_attachments` adds native `page.expect_file_chooser()` upload fallback with upload chip verification; `_wait_ready` allows `35.0s` (`AGY_BRIDGE_READY_TIMEOUT_S`) with `15s` soft-reload recovery.
- **Compaction, Declarative Files & Visual Intent Guard (`sanitizer.py`, `bridge.py`, `agy_guard.py`)**: `compact_tool_stdout` leaves `is_diff=True` or `<= 8192` B untouched and compacts oversized non-diff CLI/log outputs to head + tail + key failure lines (`AGY_USE_RTK=1` opt-in). `extract_need_files_marker` / `resolve_need_files_safe` validate `AGY_NEED_FILES: [...]` against repo root, `.agy-bridge-policy.toml`, secrets, and size limits behind opt-in `AGY_ENABLE_AUTO_FILE_BUNDLE=1` (max 1 follow-up hop). `detect_visual_artifact_intent` routes diagram/SVG/architecture/illustration prompts to `design-canvas`, and long sessions (`> 6` turns) emit `REMINDER_DRIFT_HINT` (`<= 180` chars).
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
