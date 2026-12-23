---
name: agy-gemini-bridge-manual
description: Full CLI, transport, 7-folder bus, Hot-MCP, Patch Factory, and telemetry reference for agy-gemini-bridge v3.5.0.
---

# AGY <-> Gemini Bridge Manual (`agy-gemini-bridge`, v3.5.0)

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
- Payloads `<= 48 KiB` inline directly (`all-inline`); larger sets inline `<= 16 KiB` files and merge remaining text into one `.txt` bundle (`hybrid-single-bundle`). Synthetic `ClipboardEvent('paste')` injects `<= 85,000` UTF-16 chars / `96 KiB` UTF-8 with `AGY_EOF` canary verification and `--disable-quic`.
- Local `:11435` (`local_llm_auto=true`): attachment-free `everyday`/`summarize`/`translate`/`commit-msg`/`boilerplate`/`read-digest`/`wish-compress` (`<=6000` auto / `<=10000` explicit chars, `<=1800`-tok check for `n_ctx=4096`, `8 KiB` small-file cap) at 0 cloud tokens; `BridgeContextOverflowError` fails over transparently in `--mode auto` to Web `4 Hydrogen / High` without marking `:11435` unhealthy.
- Two-Lane Web routing (`4 Carbon` retired): Heavy Lane (`4 Neon` / `XHigh`, `360s`–`900s`, `max_heavy_tabs=2`/acct) serves `architecture`, `blind-audit` (`>=400L`), `repo_planning`, `--files`/`--diff`; Fast Lane (`4 Hydrogen` / `High`, `240s`, `2` reserved / `4` elastic) serves `digest`, `read-digest`, `log-compress` (`4501..16000` chars/overflow), M2 `hot_file_predigest` (`>8 KiB`), `<400L` `stop_blind_audit`, lightweight non-`repo_planning` `research` pre-dispatch, and cascade (`4 Neon -> 4 Hydrogen -> Pro -> Thinking -> Fast` -> `http-api`). HTTP 402 cooldown skips `http-api` pre-socket & pre-hop, preserving `last_non_billing_exc`.
- Timeouts & concurrency: `360s`–`900s` (`4 Neon`), `240s` (`4 Hydrogen`), `180s` (`Low`); adaptive grace `min(360, max(120, timeout))`; busy pools fast-fail at `15s` (`queued_async`), sync `bridge_run` auto-promotes at `120s` with `.chat_url` sidecars.

### Explicit Pack / Relay / Collect Workflow

```bash
agy-bridge pack --type blind-audit --title "Audit diff" --project <repo> \
  --files src/core.py --diff --model "4 Neon" --thinking High \
  --instructions "Report P0/P1/P2 findings. Start with # Result: <taskId>."
```

Return channels:
1. **Export to Docs (`pull-doc`)**: Click **Export to Docs** in Web Gemini, then run `agy-bridge pull-doc --task-id <taskId> --latest --collect` (filters `application/vnd.google-apps.document` and verifies `# Result: <taskId>` unless `--allow-unmatched-header`).
2. **Copy (`submit`)**: Click **Copy**, then run `agy-bridge submit --task-id <taskId> --clipboard` (or `--file -`) followed by `agy-bridge collect --task-id <taskId>`.
3. **`browser-harness`**: Background CDP `session_id` tab (`max_parallel_tabs=4` [`1..12`], `max_heavy_tabs=2`, `launch_pace_seconds=3.0`, `warm_tabs_max=4` [`0..12`], `AGY_BRIDGE_LEGACY_SINGLE_TAB=1` fallback); closes only owned tab in `finally:`. Scaling `6..10` tabs/acct requires unified residential egress + warm-tab reuse + `>=3.0s` pacing (no `AGY_BRIDGE_COLD=1` bursts) or `gemini_account_indices`; `/sorry`/`429` halves `effective_max_tabs` (isolated from local CDP timeouts via `is_local_cdp_error`). Uses O(1) Quill `<p>` `replaceChildren` fast paste & TrustedHTML-safe `<p><br></p>` clear.
4. **`cdp`**: Direct Chrome `DevToolsActivePort` (including HTTP `404` on `/json/version`; `403` maps to pending Allow) or isolated `:9222`.
5. **`ego-browser`**: Standalone Ego Lite runtime (optional `--tool-mode create_image`; incompatible with `--reuse-existing`/`--no-launch`).
6. **`local-llm`**: `http://127.0.0.1:11435/v1/chat/completions` (`<= 10,000` chars, no `--attach`).
7. **`github-mcp`**: `--transport github-mcp` (`--writeback dom|github` -> `agy-bridge github-pull --task-id <taskId>`), gated by `.agy-bridge-policy.toml`.

`--mode auto` order: `browser-harness` -> `cdp` -> (fail closed if `--reuse-existing`/`--no-launch`) -> `ego-browser` -> `local-llm` -> `bundle`. Attachments upload sequentially and fail closed on timeout (`--upload-timeout`, `--debug-upload`, `--inline-small-attachment-fallback` off by default, single UTF-8 file `<= 32 KiB` only).

### Key CLI Flags & Subcommands

- Presets & output: `--preset <wish-plan|wish-audit|wish-implement|wish-debug|wish-compress|wish-patch>`, `--compact` / `--no-compact`, `--full-stdout`, `--no-cache`, `--account-url <url>`.
- Browser & upload: `--reuse-existing`, `--no-launch`, `--wait-allow <1..300>`, `--devtools-active-port-file <path>`, `--upload-timeout <5..180>`, `--debug-upload`.
- **Dual-End Git (`patch_applier.py`, `patch_factory.py`)**: `--preset wish-patch` emits `AGY_PATCH_V1` diffs (`LAZY_ELISION_REJECTED`); `patch-apply` applies (`Exact -> AST -> git merge-file`, CRLF/BOM/symlink checks, `--verify`/`--verify-timeout`/`--no-rollback`/`--no-compact-verify`); `factory --spec ...` enforces `.agy-bridge-policy.toml`, 6 gates, `<=90 KB` AST stubs, compile-repair, and Octopus pre-merge into `refs/bridge/verified/<id>` before `land`.
- **Hot-MCP & Lint (`mcp_shim.py`, `mcp_worker.py`, `upgrade_ops.py`, `fast_cli.py`, `bridge_lint.py`, `eval_context_ablation.py`)**: `118`-LOC `mcp_shim.py` (`_read_exact`, `_CTX_ENV`, `SAFE_RETRY_TOOLS`, `-32098` EOF fuse) -> `mcp_worker.py` (`SIGUSR1`, `0o600` UDS, macOS `<=103`B path); `upgrade` runs `py_compile` + `<1ms` ping + `PREV_HEAD` rollback; `fast_cli.py` skips `bridge.py`; `lint` (11 invariants) & `eval-context`.
- **Stream Settling & DOM SSOT (`web_relay.py`, `relay_daemon.py`, `gemini_dom_js.py`)**: `StreamSettleTracker` (`ack = response_count > baseline_count or stop_visible`, settles on `not stop_visible`, `stable_hits >= 3`, `stable_span_s >= 2.0`, thinking-flicker norm); `EXTRACT_RESPONSE_MARKDOWN_JS` SSOT (`code-block` -> `<svg viewBox>` -> canvas cards -> text + sentinel retry); `expect_file_chooser()` upload fallback; `35.0s` `_wait_ready` + `15s` reload.
- **Compaction, Guard & Sidecar Wave 3..5.1 (`sanitizer.py`, `log_compactor.py`, `agy_guard.py`, `swarm_sidecar.py`)**: `compact_tool_stdout` skips diffs/JSON/`<=8192`B; `PostToolUse` covers `fast_run_checks` (`log_compress`: `<=4500c` local / `4501..16000c` `4 Hydrogen`). `PreInvocation` surfaces `<=1200c` excerpts; `180L`/`>=3` slice promotion; `AGY_ENABLE_AUTO_FILE_BUNDLE=1` resolves `AGY_NEED_FILES`; `detect_visual_artifact_intent` -> `design-canvas`; `>6` turns -> `REMINDER_DRIFT_HINT`. Wave 4: worktree-safe M2 pre-digest (`<=1800`-tok local / `>1800` `4 Hydrogen`, borrow `min(3, free_slots - 1)`), code-first `stop_blind_audit` (`>=50L`, `<=900s`), PID/watchdog fixes. Wave 5/5.1: `agy-bridge sidecar` (P1 worktree diff audit `<=10 KiB` + deleted-worktree guard, P1 `log_compactor.py` [MIT `mingzi206-gh/GemBridge` v0.8.0] + `180s` cooldown, P2 idle digests) under Governor (`free_slots >= 2`, `25s` P1 / `30s` P2, `reuse_existing=True`, `no_launch=True`, `4 Hydrogen`) + `source`/`state.json` in `bridge-usage`.
- **Wave 6 Parallel Collab (`collab_sessions.py`, zero deps, MIT `mingzi206-gh/GemBridge` v0.8.0)**: `agy-bridge collab {start,report,finish,list,render,wt}` tracks SQLite WAL `ACTIVE_SESSIONS.md` and `.worktrees/<task>` (discovered by `swarm_sidecar.py`).
- **Wave 11 Frontier Radar (`radar_registry.py`, `radar_gate.py`, `radar_ops.py`)**: `agy-bridge radar {init,sync,ingest,brief,list,show,decide,doctor}` runs cleanroom P3 multi-project intel (`<=3` cards / `<=600` tokens on demand, 0 resident tax, external read-only projections).
- Parallel, Sidecar & Ops: `fanout --specs ... --concurrency 2`, `daemon {start,status,stop,reset}`, `sidecar {start,stop,status,once}`, `collab {start,report,finish,list,render,wt}`, `radar {sync,brief,decide,doctor}`, `sync-worker {run-once,status}`, `watch [--once]`, `handoff --from-brain latest --project <repo> --out HANDOFF.md`. Sidecar unit: `cp deploy/agy-bridge-sidecar.service ~/.config/systemd/user/ && systemctl --user enable --now agy-bridge-sidecar.service`.

## 4. Telemetry, Guard & Mandatory Red Lines

```bash
bridge-usage --days 14 --json
agy-bridge analytics --days 14 --format all --refresh
agy-bridge guard mode hybrid
agy-bridge guard sensitivity balanced
agy-bridge guard test-prompt "Audit architecture across 4 modules"
agy-bridge guard funnel --since 14d
```

- `guard.json` defaults: `mode="advisory"` (switchable to `hybrid` for non-blocking `PreInvocation` nudges + strict `PreToolUse` hard-blocking above `3` large files / `2,000` lines / `100 KiB`, `180L` or `>=3` slice promotion, `0.5x` soft-budget on `>= 8 KiB` command outputs, `900s` `in_progress` TTL), `browser_policy="existing-first"`, `trigger_sensitivity="balanced"`, `local_llm_auto=true`, `compact_output_default=true`, `reingest_mode="structured_digest"`, `max_parallel_tabs=4` (`1..12`), `max_heavy_tabs=2`, `per_account_max_tabs=4` (`1..12`), `per_account_max_heavy_tabs=2`, `launch_pace_seconds=3.0`, `warm_tabs_max=4` (`0..12`). `bridge-usage` also reports `Wall-Clock Occ.` (`1-tab`, `total-tabs`) and `Lane Occupancy` (`Heavy-Lane` vs `Fast-Lane`).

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
