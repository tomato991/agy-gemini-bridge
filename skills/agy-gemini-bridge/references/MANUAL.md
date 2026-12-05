---
name: agy-gemini-bridge
description: >-
  PROACTIVE & MANDATORY pre-flight offload gate for BOTH everyday conversations
  (research/Q&A, option comparison, trade-offs, brainstorming, drafting/polishing/
  translating/summarizing, principle explanations, code review) AND heavy reading
  (>=3 large files >300 lines), repo-wide architecture exploration, blind code
  audits, external Deep Research, Python-sandbox data analysis, Canvas design/
  content drafting, and daily intelligence. Offloads via agy-bridge (v3.0.0) Zero-Restart Hot-MCP & Multi-Pool Router
  (local :11435 fast-path, multi-account Web /u/{i}/app rotation & model cascade, opt-in HTTP API)
  or Warm Tab Pool (`run`/`ask`/`fanout`/`presets`/`pools`), 06_GEM_SLOTS Gem +
  pull-doc / submit --clipboard / browser-harness or cdp / ego-browser,
  GitHub MCP (`--transport github-mcp`), with Poteto-Mode wish presets and re-ingestion compaction;
  inspect invocation counts, bridge token spend, AGY savings, and auto-trigger funnel via
  `bridge-usage` / `agy-bridge usage`.
---

# AGY <-> Gemini Bridge Skill (`agy-gemini-bridge`, v3.0.0 Hot-MCP, Transport Hardening & Patch Factory)

Use this skill via **`/agy-gemini-bridge`** OR **`/bridge`** (and **`/bridge-usage`**) right inside AGY CLI to control persistent **Background Autopilot** and keep AGY CLI quota lean by automatically offloading **both everyday cognitive/research/writing conversations** and **heavy repo/document tasks** (`< 100K/step`) to Web Gemini or local `:11435`.

## 0. Instant Slash-Command Dispatch (`/agy-gemini-bridge` & `/bridge`)

When the user invokes `/agy-gemini-bridge` or `/bridge`, make **ONLY ONE** native eager MCP tool call (never chain redundant parallel MCP calls on a status/toggle turn):

| User Input | Single Native MCP Call |
| :--- | :--- |
| `/agy-gemini-bridge on` or `/bridge on` | `mcp_agy-gemini-bridge_bridge_autopilot(action="on")` |
| `/agy-gemini-bridge hybrid` or `/bridge hybrid` | `mcp_agy-gemini-bridge_bridge_autopilot(action="hybrid")` |
| `/agy-gemini-bridge enforce` or `/bridge enforce` | `mcp_agy-gemini-bridge_bridge_autopilot(action="enforce")` |
| `/agy-gemini-bridge off` or `/bridge off` | `mcp_agy-gemini-bridge_bridge_autopilot(action="off")` |
| `/agy-gemini-bridge` or `/agy-gemini-bridge status` or `/bridge status` | `mcp_agy-gemini-bridge_bridge_autopilot(action="status")` |
| `/agy-gemini-bridge pools` or `/bridge pools` | `mcp_agy-gemini-bridge_bridge_autopilot(action="pools")` |
| `/agy-gemini-bridge usage` or `/bridge usage` or `/bridge-usage` | `mcp_agy-gemini-bridge_bridge_usage(days=14)` |
| `/agy-gemini-bridge jobs` or `/bridge jobs` | `mcp_agy-gemini-bridge_bridge_jobs(action="list")` |
| `/agy-gemini-bridge handoff` or `/bridge handoff` | `mcp_agy-gemini-bridge_bridge_jobs(action="handoff", from_brain="latest")` |
| `/agy-gemini-bridge <prompt>` or `/bridge <prompt>` | `mcp_agy-gemini-bridge_bridge_run(prompt="<prompt>", preset=..., compact=..., include_full_text=...)` |

For an optional Chinese-language setup and Gem playbook (`06_GEM_SLOTS/`, 4 offload SOPs, and cross-machine Drive workflows), see `~/.local/share/agy-gemini-bridge/WEB_GEMINI_SETUP_AND_PLAYBOOK.md` (Chinese).

---

## 1. Proactive Everyday & Mandatory Heavy Offload Gate

**PROACTIVE EVERYDAY RULE (`everyday_auto: true`)**: Whenever the user asks everyday knowledge/research questions, pros-and-cons comparisons, technology selection, brainstorming, writing/polishing/translating/summarizing, principle explanations, or non-trivial code/architecture review, **proactively offload via `agy-bridge run` / `bridge_run`** (routing short attachment-free prompts to Local `:11435` when `local_llm_auto=true` and healthy, or to Web Gemini via multi-account `/u/{i}/app` rotation + `<48 KiB` inline transport, e.g. `--model "4 Hydrogen" --thinking High` by default for everyday Q&A/comparisons/explanations and writing, `--model "4 Neon" --thinking XHigh` for deep architecture/audits, or optional manual `--model "4 Carbon" --thinking Low`; pass `--preset` & `--compact` for Poteto-Mode structured output) instead of burning AGY quota directly. Skip only for trivial 1-word greetings, tiny `1-2` file line-anchored edits, or local shell/git commands (`git status`, `pytest`, etc.). Toggle anytime via `agy-bridge guard everyday on|off`.

**MANDATORY HEAVY RULE**: BEFORE reading `>= 3` large files or docs (`> 300 lines` each) into AGY context, performing repo-wide architecture exploration, running blind code/architecture audits, executing external research, analyzing large CSV/log datasets, drafting long-form specs/prototypes, or gathering daily intelligence that would push AGY CLI input context **`> 100K tokens/step`**, ALL AGY conversations **MUST**:

1. Activate `agy-gemini-bridge` immediately (do NOT bulk-read `>= 3` large files with `read_file` directly into AGY conversation history).
2. Prefer the single-command fast path `agy-bridge run` (Warm Ego Lite Tab Pool + scoped per-task lease + `<= 24 KiB` inline zero-upload), OR run `agy-bridge pack` -> `relay --mode auto` -> `collect` when `06_GEM_SLOTS/` Gem binding is needed.
3. Offload execution through the best available channel (respecting Web Gemini's asymmetric Drive write boundary—Web Gemini reads Drive strongly via `06_GEM_SLOTS/` and `@Google Drive`, and returns results via **Warm Pool `run`**, **Export to Docs + `pull-doc`**, **Copy + `submit --clipboard`**, **`--mode browser-harness`**, **`--mode cdp`**, **`--mode ego-browser`**, or **`--transport github-mcp`**, NEVER by prompting Web Gemini to write `.md`/`.py` files directly into `02_OUTBOX/`):
   - Run `agy-bridge browser status` first. It is a short read-only probe and never waits for a human Allow click.
   - If status reports `browser_ready: false`, `permission_blocked`, HTTP `403`, or recommends authorization, run `agy-bridge browser connect --wait-allow 60`, keep it running, and click **Allow** in Chrome. The `browser-harness` daemon then retains the authorized connection for reuse.
   - For automatic local routing, run `agy-bridge run ...` or `agy-bridge relay --task-id <taskId> --mode auto`. Add `--reuse-existing` (or `--no-launch`) when an already-running Chrome is mandatory and launching any isolated browser is forbidden.
   - `browser-harness` inherits an existing Gemini tab's `/app` or `/u/<n>/app` account route, creates an isolated background task tab bound to an explicit CDP `session_id` without focus stealing (across up to `6` parallel tabs / `4` heavy slots), uploads attachments sequentially, and closes only that owned tab in `finally:`. (`cdp` follows the same account-prefix inheritance and owned-tab cleanup.)
   - If no browser channel is usable, `--mode auto` may use `ego-browser`; otherwise it uses local `:11435` only when there is no `--attach` and the prompt is `<= 10,000` chars (`MAX_LOCAL_LLM_PROMPT_CHARS`), then falls back to `bundle`.
   - For cross-machine Web Gemini, use the `AGY-Bridge-Auditor` Gem bound to `06_GEM_SLOTS/`, Deep Research, Python sandbox, or Canvas, then return via `agy-bridge pull-doc --task-id <taskId> --latest --collect` (after Export to Docs) OR `agy-bridge submit --task-id <taskId> --clipboard` (after Copy).
4. Read **ONLY the condensed result file (`03_ARCHIVE/<taskId>/<taskId>.result.md` or `02_OUTBOX/<taskId>.result.md`)** into AGY CLI context before performing surgical edits (`agy-fast-cli`), verification, and Git commits.

When NOT to use `agy-bridge`:
- Trivial greetings/confirmations, pure local git/test commands, or tiny targeted edits (`<= 1-2` files, line-anchored) where `~/.local/bin/agy-fast-cli` (`snapshot` / `batch_search` / `outline` / `read_slices`) is already minimal.

---

## 2. Bus Layout, Browser Profile & Telemetry Defaults

- **AGY CLI Version Requirement**: Standalone `agy-bridge` requires only Python 3.8+ (`rclone` is optional and only needed for Drive sync / `pull-doc`; Playwright or `browser-harness` is used for automated browser relay); for AGY CLI skill auto-discovery (`~/.agents/skills`), **`agy >= 1.5.16`** is the minimum recommended version (for `< 1.5.16`, pass `--legacy-skill` to `./install.sh` or `agy-bridge setup`). **`agy >= 1.5.22`** is recommended for native eager MCP tools, `/bridge` slash routing, OAuth refresh, and `agy conversations compact`. Existing sessions must be restarted (`agy -r <id>`) after upgrading `agy` or updating this skill.
- **CLI**: `agy-bridge` (`~/.local/bin/agy-bridge`, pure Python 3, preserves proxy env vars for `rclone` and `doctor`, bypasses proxy for loopback `127.0.0.1`). Run `agy-bridge setup` / `agy-bridge doctor` for one-command configuration and read-only health checks.
- **Browser Launch Policies (`browser_policy`)**: Set in `~/.config/agy-gemini-bridge/guard.json` via `agy-bridge guard browser-policy <existing-only|existing-first|warm-pool>` (default: `existing-first`, `auto_warm_daemon=False`, `existing_attached_bg_dispatch=False`; `./install.sh` / `setup` auto-selects `existing-only` when existing Chrome or `browser-harness` is present). Overridable via `AGY_BRIDGE_BROWSER_POLICY` and `AGY_BRIDGE_NO_LAUNCH=1`.
- **Local bus root**: `~/.local/share/agy-gemini-bridge/bridge_work` (override via `AGY_GEMINI_BRIDGE_ROOT` or `--bridge-root`).
- **Drive remote**: `gdrive:AGY_GEMINI_BRIDGE` (override via `AGY_GEMINI_BRIDGE_REMOTE` or `--remote`; pass `--no-sync` for offline runs).
- **Existing Chrome 147+ discovery**: Parses the loopback `DevToolsActivePort` file and maps HTTP `404`/`403` from `/json/version` without inventing a browser UUID. HTTP `404` can fall through to a valid live `DevToolsActivePort`; HTTP `403` means the Chrome Allow popup is pending/permission-blocked. Browser WebSocket capability UUIDs are redacted in output.
- **Isolated CDP Chrome profile**: `~/.config/agy-gemini-bridge/chrome-profile` (mode `0700`, port `127.0.0.1:9222`; used only by `browser start`, never required for existing-Chrome reuse).
- **Gemini route & Multi-Account Rotation**: `DEFAULT_GEMINI_APP_URL` is `https://gemini.google.com/app`; automatic routing inherits `/app` or `/u/<n>/app` from existing Gemini tabs, and `pool_router.py` rotates across configured `gemini_account_indices` / `gemini_account_urls` with `flock`-safe account leases and cooldown transitions when multiple accounts are enabled.
- **Telemetry directory**: `~/.local/share/agy-gemini-bridge/telemetry/` (override via `AGY_BRIDGE_TELEMETRY_DIR`), holding `baseline_before_bridge.json`, `offload_events.jsonl`, `latest_report.{json,md}`, and `x_publish_draft.md`.
- **HTML Dashboard**: Generated locally (default `agy_bridge_analytics_latest.html` or `--html-out <path>`), serveable locally at `http://127.0.0.1:8791/agy_bridge_analytics_latest.html`.
- **7-folder relay bus**:
  - `00_STATE/`: `PROTOCOL.md`, `LEASE.json` (`idle` / `agy` / `gemini`), `MANIFEST.json` (task ledger & cumulative `estimated_saved_tokens`), `.bridge.lock` (`fcntl.flock` advisory lock).
  - `01_INBOX/`: `<taskId>.md` (written by AGY, read-only for Gemini).
  - `02_OUTBOX/`: `<taskId>.result.md` (written atomically via `.tmp` -> rename by `pull-doc`, `submit`, `browser-harness`, `cdp`, `ego-browser`, or `local-llm`).
  - `03_ARCHIVE/`: `<taskId>/` (archived by `collect` / `watch`).
  - `04_SNAPSHOTS/`: `<repo>/` (or `_tasks/<taskId>/<repo>/` for isolated concurrent `run` / `fanout` runs; never raw `.git/` or secrets).
  - `05_SCHEDULED/`: `SCHEDULED_TEMPLATES.md` (cloud Scheduled Actions prompts).
  - `06_GEM_SLOTS/`: 5 canonical fixed-filename `.txt` slots synced in-place via `rclone copyto` to keep Google Drive File IDs constant for one-time Gem binding (`01_PROTOCOL.txt`, `02_ACTIVE_TASK.txt`, `03_CODE_SNAPSHOT.txt`, `04_LATEST_DIFF.txt`, `05_CONTEXT_EXTRA.txt`). Slots `02..05` are automatically reset to idle placeholders on `collect` and `unlock`.

---

## 3. Four High-ROI Offload Task Types (`agy-bridge pack --type`)

Select `--type` from `research`, `architecture`, `blind-audit`, `data-analysis`, `design-canvas`, `content-draft`, `scheduled-digest`:

1. **`architecture` / `blind-audit`** -> **Long-Context + `AGY-Bridge-Auditor` Gem (`06_GEM_SLOTS/`) or a browser relay channel**:
   - `pack` refreshes `06_GEM_SLOTS/` in-place with zero re-upload; Gem reads `01_PROTOCOL.txt`..`05_CONTEXT_EXTRA.txt` -> Export to Docs -> `agy-bridge pull-doc --task-id <taskId> --latest --collect`.
   - For local automation, use `agy-bridge relay --task-id <taskId> --mode auto` (or explicit `--mode browser-harness` / `cdp` / `ego-browser`) to upload the sanitized snapshot directly.
2. **`research`** -> **Web Gemini `Deep Research` Agent**:
   - Offloads multi-step web search, spec comparison, and documentation synthesis -> Export to Docs -> `agy-bridge pull-doc --task-id <taskId> --latest --collect`.
3. **`data-analysis`** -> **Web Gemini Built-in Python Sandbox**:
   - Pass sanitized CSV/logs via `--extra-context <path>` (updates `05_CONTEXT_EXTRA.txt`, validated against exclusions and binary bytes) or attach sanitized tables with `--attach` -> run Python cleaning/charts -> Export to Sheets / Export to Docs -> `pull-doc` or `submit --clipboard`.
4. **`design-canvas` / `content-draft`** -> **Web Gemini `Canvas` Split-Screen Collaboration**:
   - Iterate PRDs, RFCs, API contracts, or frontend prototypes in Canvas -> Export to Docs -> `agy-bridge pull-doc --task-id <taskId> --latest --collect` -> AGY CLI implements from `03_ARCHIVE/<taskId>/<taskId>.result.md`.

---

## 4. Standard End-to-End Workflow

### Step 1: Setup Local Bus & Check Browser Readiness
```bash
agy-bridge setup
agy-bridge doctor
agy-bridge browser status
```

`doctor` and `browser status` are short read-only probes: they inspect the CDP endpoint, `DevToolsActivePort`, `browser-harness`, live `browser_slots` occupancy (`parallel_tabs=6 (busy=X/6, heavy=Y/4)`), stale `mcp_server.py` processes, and login state without spawning browsers or writing cache/funnel files.

For Chrome 147+ existing-browser reuse, if status reports `browser_ready: false`, `permission_blocked`, HTTP `403`, or recommends `browser connect`:
```bash
agy-bridge browser connect --wait-allow 60
```
Keep this command running and click **Allow** in Chrome. On success, `browser-harness` retains the authorized persistent connection; verified live reuse can report the existing Chrome `tab_count` without launching a new Chrome. Subsequent `browser status` / `relay` commands reuse that authorization.

If you intentionally want the dedicated isolated CDP browser instead:
```bash
agy-bridge browser start
agy-bridge browser status
```
Log in once in that dedicated window if needed. To stop only the dedicated bridge browser later (leaving personal Chrome untouched):
```bash
agy-bridge browser stop
```

### Step 2: Pack & Sanitize Task (`agy-bridge pack`)
```bash
agy-bridge pack \
  --type blind-audit \
  --title "Audit subsystem invariants and diff" \
  --project <repo> \
  --files src/core.py,src/router.py,docs/SPEC.md \
  --diff \
  --model "4 Neon" \
  --thinking High \
  --instructions "Review 03_CODE_SNAPSHOT.txt and 04_LATEST_DIFF.txt. Report P0/P1/P2 findings with line numbers. Start output with # Result: <taskId>."
```
Optional flags: `--extra-context <file_path>`, `--max-snapshot-kb <N>`, `--force`, `--synthetic` (mandatory for self-tests/smoke probes).
`pack` acquires `00_STATE/LEASE.json` under `fcntl.flock`, strips excluded dirs/binaries, redacts secrets (including prefixed env vars and Google `1//` refresh tokens), updates `04_SNAPSHOTS/<repo>/`, `01_INBOX/<taskId>.md`, and `06_GEM_SLOTS/*.txt` in-place via `rclone copyto`, and logs sanitized telemetry.

### Step 3: Execute & Return via Available Channel

1. **Channel A — Cross-Machine Web Gemini + Export to Docs (`pull-doc`, Recommended)**:
   - Run the task in `AGY-Bridge-Auditor` Gem (`06_GEM_SLOTS/`), Deep Research, Python sandbox, or Canvas; click **Export to Docs** in Web Gemini, then run on Linux:
   ```bash
   agy-bridge pull-doc --task-id <taskId> --latest --collect
   ```
   - Since `v2.2.0`, `pull-doc` uses `rclone lsjson` filtered strictly to `MimeType == "application/vnd.google-apps.document"` and verifies `# Result: <taskId>` appears in the exported Markdown before writing `02_OUTBOX/<taskId>.result.md` (override only when intentional with `--allow-unmatched-header`).
   - Optional flags: `--doc-name "<substring>"`, `--search-root <remote_dir>`, `--allow-unmatched-header`, `--synthetic`. Records telemetry (`channel="web-gemini-export-doc"`), and with `--collect` archives and releases `LEASE.json` in one command.

2. **Channel B — Cross-Machine Web Gemini + Copy (`submit --clipboard`)**:
   - Click **Copy** on the Web Gemini response, then submit from clipboard (or `--file -` / `--file <path/to/reply.md>`) and collect:
   ```bash
   agy-bridge submit --task-id <taskId> --clipboard
   agy-bridge collect --task-id <taskId>
   ```

3. **Channel C — Existing Chrome via `browser-harness` (`--mode browser-harness`)**:
   - Reuses the daemon's persistent authorized connection to the current Chrome. `is_browser_harness_available()` treats `daemon_alive` or `chrome_running` as usable even when `browser_ready` is still false; run `browser connect --wait-allow 60` if authorization is pending.
   - Infers `/app` or `/u/<n>/app`, creates a background task target (`Target.createTarget(..., background=True)`), attaches directly via `Target.attachToTarget(..., flatten=True)` to obtain an explicit CDP `session_id` without focus stealing (`Emulation.setFocusEmulationEnabled` + `Page.setWebLifecycleState`), selects model/thinking depth, uploads files sequentially, reads rendered DOM Markdown in `20 KiB` chunks, persists `.chat_url` early when `AGY_BRIDGE_CHAT_URL_FILE` is set, and closes only its owned tab in `finally:`. Set `AGY_BRIDGE_LEGACY_SINGLE_TAB=1` to fall back to legacy single-tab focus switching.
   ```bash
   agy-bridge relay --task-id <taskId> --mode browser-harness --model "4 Neon" --thinking High
   agy-bridge collect --task-id <taskId>
   ```

4. **Channel D — Direct CDP Browser Relay (`--mode cdp`)**:
   - Supports Chrome 147+ loopback `DevToolsActivePort` discovery (including HTTP `404` from `/json/version`) and the dedicated isolated endpoint `http://127.0.0.1:9222`. HTTP `403` maps to pending Allow/permission-blocked rather than a false healthy state.
   - Uses the same account-prefix inheritance, foreground owned-tab lifecycle, model/thinking selection, and sequential attachment engine as Channel C. It records `initial_count`, fails explicitly on mid-stream timeout, extracts Markdown with fenced code blocks, writes `02_OUTBOX/<taskId>.result.md` atomically, and never closes the user's main Chrome or pre-existing tabs.
   ```bash
   agy-bridge relay --task-id <taskId> --mode cdp --reuse-existing --model "4 Neon" --thinking High
   agy-bridge collect --task-id <taskId>
   ```

5. **Channel E — `ego-browser` Relay (`--mode ego-browser`)**:
   - Uses the installed `ego-browser` / Ego Lite runtime (`AGY_BRIDGE_EGO_BROWSER` or `PATH`) with sanitized `--attach`, model/thinking forwarding, and sequential upload handling. Optional `--tool-mode create_image` saves generated images/charts under `02_OUTBOX/<taskId>_assets/` and archives them with the task.
   - This channel manages its own browser runtime, so `--reuse-existing`, `--no-launch`, and deprecated `--attach-existing` are invalid with explicit `--mode ego-browser`.
   ```bash
   agy-bridge relay --task-id <taskId> --mode ego-browser --model "4 Neon" --thinking High
   agy-bridge collect --task-id <taskId>
   ```

6. **Channel F — Local `:11435` Sentinel (`--mode local-llm`, `<= 10,000` chars, 0 cloud tokens)**:
   - Calls `http://127.0.0.1:11435/v1/chat/completions` (`Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M`).
   - Enforces `MAX_LOCAL_LLM_PROMPT_CHARS = 10000` in `--mode auto`; it also rejects `--attach`, so oversized or attachment-bearing prompts never hit `:11435` `n_ctx=4096` overflow.
   ```bash
   agy-bridge relay --task-id <taskId> --mode local-llm
   agy-bridge collect --task-id <taskId>
   ```

7. **Channel G — Cloud Scheduled Actions (`https://gemini.google.com/scheduled`)**:
   - Use templates in `05_SCHEDULED/SCHEDULED_TEMPLATES.md` for recurring daily research, weekly repo audits, or CI/benchmark radar with 0 local CPU/GPU and 0 AGY CLI token burn.

#### `--mode auto` Route & Launch Guards

In `v3.0.0`, `pool_router.py` and `select_auto_mode()` combine Multi-Pool Routing (Local `:11435` fast-path for eligible short tasks when `local_llm_auto=true` -> Web Gemini multi-account `/u/{i}/app` rotation -> opt-in `http-api` -> `bundle`), `--disable-quic` + `<=85k` synthetic paste + `AGY_EOF` canary transport (`network_profile.py`), and existing-Chrome-first `browser_policy`:

1. `browser-harness` when usable (`daemon_alive` or `chrome_running`, even before `browser_ready`);
2. `cdp` when Playwright is installed and a reusable endpoint is reachable;
3. if `--reuse-existing` / `--no-launch` is active and neither existing-Chrome channel is available, fail closed with a `browser connect` instruction—never fall through to `ego-browser` or launch Chrome;
4. `ego-browser` when installed;
5. `local-llm` only with no attachments, `<= 10,000` chars, and a reachable local service;
6. `bundle` otherwise.

`--reuse-existing` also implies `--no-launch`; deprecated `--attach-existing` is an alias for `--reuse-existing`.

#### Attachment Staging, Sequential Upload & Fail-Closed Rules

- `--attach` accepts a comma-separated ordered list. The sanitized task snapshot (when present) is uploaded first, followed by `--attach` entries in CLI order.
- `prepare_upload_spec` leaves original files such as `SNAPSHOT.md` untouched. `.md` / `.markdown` inputs receive temporary UTF-8 `.txt` upload copies for Gemini compatibility; all temporary copies are removed in `finally:`.
- `browser-harness`, `cdp`, and `ego-browser` upload **one file at a time**. After each file, the relay waits for `uploader-file-preview` chip count growth and zero visible spinner stability before sending the next file.
- On timeout, the relay fails closed without submitting a partial prompt. Diagnostics include `file_index`, `multiple`, `accept`, `candidates`, `menu_clicked`, `preview_count`, and `spinner_count`; add `--debug-upload` for sanitized details.
- `--inline-small-attachment-fallback` is **off by default**. It may be enabled explicitly only for exactly one sanitized UTF-8 text file `<= 32 KiB`; binary files, excluded names, multiple files, and oversized content are rejected. The inline copy is redacted and host paths are removed.

```bash
agy-bridge relay --task-id <taskId> --mode auto \
  --attach notes.md,metrics.csv \
  --upload-timeout 45 \
  --debug-upload
```

#### Relay Flag Quick Reference

| Flag | v3.0.0 behavior |
| :--- | :--- |
| `--preset <name>` | Apply Poteto-Mode wish preset (`wish-plan`, `wish-audit`, `wish-implement`, `wish-debug`, `wish-compress`, `wish-patch`). |
| `--compact` / `--no-compact` | Enforce or disable the `~78`-token `OUTPUT CONTRACT (STRICT):` footer. |
| `--account-url <url>` | Pin an explicit Web Gemini account URL (e.g. `https://gemini.google.com/u/1/app`). |
| `--full-stdout` | Emit full uncompacted result on stdout (bypass `reingest_mode` digest compaction). |
| :--- | :--- |
| `--reuse-existing` | Require an existing Chrome connection and forbid launching an isolated browser; implies `--no-launch`. |
| `--no-launch` | Forbid launching any new Chrome; `auto` fails closed if no existing browser channel is usable. |
| `--attach-existing` | Deprecated compatibility alias for `--reuse-existing`. |
| `--wait-allow <seconds>` | Chrome Allow wait in `[1, 300]`; use `60` for the explicit `browser connect` flow. |
| `--devtools-active-port-file <path>` | Override the loopback Chrome `DevToolsActivePort` file used for discovery. |
| `--upload-timeout <seconds>` | Per-file preview/spinner settle timeout in `[5, 180]`. |
| `--debug-upload` | Include sanitized upload diagnostics on failure or result metadata. |
| `--inline-small-attachment-fallback` | Opt in to one redacted UTF-8 text attachment `<= 32 KiB` only after upload failure; default off. |
| `--transport <compat|auto|inline|bundle|github-mcp>` | Select data-plane transport (`inline` for `<= 48 KiB` `all-inline` zero-upload, `bundle` / `hybrid-single-bundle` for merged upload, `github-mcp` for pinned GitHub MCP exploration/writeback). |
| `--writeback <dom|github>` | For `github-mcp`: `dom` (fastest read-only Markdown return) or `github` (isolated `agy-bridge/<taskId>` branch + Draft PR, never `main`). |

### v3.0.0 Hot-MCP, Transport Hardening, Patch Factory, Multi-Pool & 3-Tier Pre-Dispatch (`upgrade` / `patch-apply` / `factory` / `land` / `run` / `presets` / `pools`)

- **Zero-Restart Hot-MCP & `agy-bridge upgrade`**: `plugins/agy-gemini-bridge/scripts/mcp_shim.py` (`<= 120` LOC) keeps AGY CLI's `stdio` MCP handshake alive across worker hot-swaps via per-epoch Unix sockets (`mcp_worker.py`), emits `notifications/tools/list_changed` on epoch flips, and fails closed (`-32098`) on mutating worker EOF. Run `agy-bridge upgrade [--dry-run] [--skip-pull] [--json]` to pull, run pre-gates, boot a new epoch socket, flip `active_epoch.json`, and gracefully drain the prior worker via `SIGUSR1`.
- **Dual-End Git Co-Maintenance (`agy-bridge patch-apply`, `factory`, `land`)**: Pair `--preset wish-patch` (`AGY_PATCH_V1` zero-escape anchored diffs) with `agy-bridge patch-apply <file_or_dash> [--repo .] [--base <sha>]` (anti-lazy-elision gate + 3-tier exact/AST/3-way merge), `agy-bridge factory --spec <json>` (`.agy-bridge-policy.toml` private-remote protection + 6 routing gates + detached worktree compile-repair + Octopus pre-merge into `refs/bridge/verified/<id>`), and `agy-bridge land <task_ids...> [--verify-cmd ...]`.

- **Single-process fast path (`agy-bridge run` / `ask`), `presets`, and `pools`**: Accepts an optional positional prompt (`agy-bridge run "Explain this repo" --project .`, auto-generating `--title` when omitted) and runs locally without requiring `rclone` unless `--remote` / `--with-drive` is configured. Combines sanitize + multi-pool route + relay + collect + scoped `00_STATE/LEASES/<taskId>.json` + isolated `04_SNAPSHOTS/_tasks/<taskId>/<repo>/` snapshots in one process. Inlines payloads `<= 48 KiB` (`AGY_BRIDGE_INLINE_BYTES=49152`, `all-inline`) or uses `hybrid-single-bundle` (inlining small text files `<= 16 KiB` and merging larger text into one upload), supports Poteto-Mode `--preset` / `--compact` / `--full-stdout` (`agy-bridge presets` lists presets), and inspects pool readiness via `agy-bridge pools` (`bridge_autopilot(action="pools")`):
```bash
agy-bridge presets --json
agy-bridge pools --json
agy-bridge run "Audit concurrency and return P0/P1 findings." --project <repo> --files bridge.py --model "4 Neon" --thinking XHigh --preset wish-audit --compact
```
- **Multi-Pool Cascade & 3-Tier `<2ms` Pre-Dispatch**: `pool_router.py` routes lightweight `everyday`/`summarize`/`translate`/`commit-msg`/`boilerplate`/`read-digest`/`wish-compress` prompts (`<= 6000` chars, no attachments) to Local `:11435` (`local_llm_auto=true`), rotates Web Gemini `/u/{i}/app` accounts with `flock` leases + cooldowns, and fails over via `build_model_cascade` (`4 Neon -> 4 Carbon -> 4 Hydrogen -> Pro -> Thinking -> Fast` -> optional `http-api` / local fallback). `PreInvocation` uses `<2ms` cached `local_llm_health.json` probes across `predispatch_tiers` (`everyday`, `research`, `heavy_explicit`), while `bridge_run(..., include_full_text=...)` and `bridge_jobs(action="wait", include_full_text=...)` return structured digests (`reingest_mode="structured_digest"`, `reingest_max_chars=6000`) unless verbatim output is requested.
- **Smart 6-Slot Scheduler & Adaptive Circuit Breaker**:
  - **Two-tier deadlock-free slot pool (`00_STATE/browser_slots/`)**: `max_parallel_tabs=6` (`1..8`, `AGY_BRIDGE_MAX_PARALLEL_TABS`) and `max_heavy_tabs=4` (`1..max_parallel_tabs`, `AGY_BRIDGE_MAX_HEAVY_TABS`) for `4 Neon` / `XHigh` tasks (acquires heavy lane first, then standard slot; immediately releases heavy fd if standard slots are full). Background job queue is decoupled up to `max_concurrent_bg_jobs=12` (`1..16`).
  - **Cross-process launch pacer & circuit breaker**: `launch_pace_seconds=1.5` (`0.0..10.0`, `AGY_BRIDGE_LAUNCH_PACE_SECONDS`) spaces concurrent tab launches via `launch_pacer.lock`; `circuit_breaker.json` halves capacity down to `2` with a `30s` cooldown on HTTP `429` / challenges or `2` consecutive errors and steps back up after `5` consecutive successes or `900s` decay.
- **Role-aware timeouts, `15s` fast-fail, `120s` auto-promote & `.chat_url` recovery**:
  - Default timeouts: `360s` for deep-thinking (`4 Neon` / `High|XHigh`, `4 Carbon` / `High|XHigh`, or any `XHigh`), `240s` for `4 Hydrogen` / `High` (or `4 Neon` / `Low|Medium`), `180s` for `4 Carbon` / `Low`.
  - MCP `bridge_run` polls saturated slot pools for `15s` (`AGY_BRIDGE_LOCK_FAST_FAIL_S=15`) before returning `queued_async`, and waits up to `120s` (`AGY_BRIDGE_MCP_SYNC_BUDGET_S=120`, `AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE=1`) before auto-promoting to `promoted_to_async`. Early `.chat_url` sidecars (`AGY_BRIDGE_CHAT_URL_FILE`) are surfaced on wait, timeout, promotion, and error payloads.
- **Parallel fan-out (`agy-bridge fanout --specs tasks.json --concurrency 2`)**: Dispatches concurrent tasks across warm pool tabs using per-task scoped leases (`00_STATE/LEASES/<taskId>.json`).
- **Warm daemon lifecycle**: `agy-bridge daemon {start,status,stop,reset}` (auto-started on demand with idle TTL cleanup).
- **Async Drive queue**: `--async-sync` writes to `00_STATE/sync_queue.jsonl` without blocking CLI return; flush via `agy-bridge sync-worker run-once`.
- **GitHub MCP data plane (`--transport github-mcp`)**: Inspects git repo via `github_mcp.py`, fails closed on excluded secrets or non-GitHub/dirty states unless using sanitized `--sync-repo`, wakes `api.githubcopilot.com/mcp/` with pinned SHA (note: add via Web Gemini `Customize -> Connectors -> + Custom` -> `https://api.githubcopilot.com/mcp/`, not only the built-in static code-import GitHub connector), and optionally pulls isolated `agy-bridge/<taskId>` branches via `agy-bridge github-pull --task-id <taskId>`.
- **Antigravity brain session handoff (`--from-brain` / `agy-bridge handoff`)**: Safely bridges active Antigravity IDE/CLI sessions (`~/.gemini/antigravity*/brain/<id>`) to Web Gemini or local clients (Claude Code / Cursor / Gemini CLI) by tail-windowing `transcript.jsonl` (never `transcript_full.jsonl`), stripping secrets/host paths via `sanitizer.py`, and capping size at `<= 24 KiB`:
```bash
agy-bridge handoff --from-brain latest --project <repo> --out HANDOFF.md
agy-bridge run --type research --title "Continue session" --from-brain latest --project <repo> --instructions "Continue next steps."
```

### Step 4: Read ONLY Condensed Result
After `run`, `pull-doc --latest --collect`, `collect --task-id <taskId>`, or `agy-bridge watch --once` finishes, read ONLY `03_ARCHIVE/<taskId>/<taskId>.result.md` into AGY CLI context.

### Step 5: Usage (`bridge-usage`), Analytics, X-Thread Export & Lease Recovery
```bash
bridge-usage                          # Terminal summary: invocations, bridge tokens, AGY savings, auto-triggers
bridge-usage --today                  # Today only
bridge-usage --days 30 --json         # 30-day machine-readable JSON
bridge-usage --include-synthetic      # Include synthetic smoke runs
agy-bridge usage --model "4 Neon"     # Filter by model or --channel
agy-bridge guard everyday on          # Enable/disable everyday conversation auto-triggering
agy-bridge analytics --days 14 --format md
agy-bridge analytics --days 14 --format x-thread
agy-bridge analytics --days 14 --format html
agy-bridge analytics --days 14 --format json
agy-bridge analytics --days 14 --format all --refresh
agy-bridge analytics --init-baseline
agy-bridge guard install
agy-bridge guard doctor
agy-bridge guard status
agy-bridge guard test-prompt "Draft a long-form X article on OpenClaw"
agy-bridge guard funnel --since 14d
agy-bridge status
agy-bridge unlock
agy-bridge stats
```
- `agy-bridge-telemetry.timer` (`systemd --user`, every 30 min) runs `agy-bridge analytics --refresh` to update `telemetry/latest_report.{json,md}`, `telemetry/x_publish_draft.md`, and the Zero-CDN HTML dashboard (`http://127.0.0.1:8791/agy_bridge_analytics_latest.html` when served locally).
- Pass `--include-synthetic` (or set `AGY_BRIDGE_SYNTHETIC=1` for synthetic runs) only when explicitly auditing synthetic test runs.
- **Guard rollout, `hybrid` mode, funnel & scope (`v3.0.0`)**: Run `./install.sh` (or `agy-bridge setup` / `agy-bridge guard install`) once to link `plugins/agy-gemini-bridge` + `skills/agy-gemini-bridge` via symlink SSOT and initialize `~/.config/agy-gemini-bridge/guard.json` in `advisory` mode with safe `browser_policy`, `existing_attached_bg_dispatch=false`, `local_llm_auto=true`, `compact_output_default=true`, `reingest_mode="structured_digest"`, `predispatch_tiers=["everyday","research","heavy_explicit"]`, and `6`-slot / `4`-heavy / `12`-bg-job concurrency defaults, then run `agy-bridge doctor` and restart or resume the session (`agy -r <id>`). Switch anytime to `hybrid` mode (`agy-bridge guard mode hybrid` / `/bridge hybrid` / `bridge_autopilot(action="hybrid")`) for non-blocking prompt nudges combined with strict `PreToolUse` hard-blocking above `3` large files or `2,000` lines / `100 KiB` (plus `0.5x` soft-budget tracking for `>= 8 KiB` search/command outputs). Guard decisions use the v3.0.0 Smart Trigger Engine (covering pasted stacktraces/CI logs, PR diff reviews, engineering test/script drafting, `>= 2`-file `local_multi_doc`, and zero `everyday` -> `heavy` siphoning), `900s` TTL auto-expiry on `in_progress` locks, `90 MiB` (`6 x 15 MiB`) rotated funnel capacity with unified `.guard_funnel.lock`, and `02_OUTBOX/*.result.md` / `bridge_jobs` (`status`/`collect`/`result`/`get`) / `jobs wait|collect` collection recognition. `analytics.py` and `agy-bridge guard funnel` report `readiness` (counting both `would_deny` and `deny`, plus cross-version collection attribution), `advisory_readiness`, `background_in_flight_audits` (excluded from `uncollected_rate`), and `slot_id` / `queue_wait_ms` / `pool` / `preset` telemetry. Codex and Cursor enforce offload via soft rules without hard `PreToolUse` interception.

---

## 5. Mandatory Rules & Red Lines

1. **`--synthetic` Rule for Self-Tests**: ALL smoke tests, unit/E2E probes, and verification runs calling `pack`, `relay`, `submit`, `pull-doc`, or `collect` MUST pass `--synthetic` so `telemetry/offload_events.jsonl` and X publication attribution metrics are NEVER polluted by synthetic test data.
2. **Strict `--task-id` Allowlist & Path Containment**: All commands accepting `--task-id` enforce `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` (no `..`, `/`, or `\`) and verify resolved target paths stay within `bridge_work`.
3. **Never Prompt Web Gemini to Write Drive Files Directly**: Do NOT instruct Web Gemini or Gems to write `.md`/`.py`/`.json` files directly into `02_OUTBOX/`. Always return via **Export to Docs + `pull-doc`**, **Copy + `submit --clipboard`**, **`--mode browser-harness`**, **`--mode cdp`**, or **`--mode ego-browser`**.
4. **No shell combinators in unattended cron / background threads**: NEVER put `&&`, `;`, `||`, `|`, `$(...)`, or `$VAR` inside unattended `schedule` or background `ConversationService` commands. Issue one plain command per call (e.g., `agy-bridge status` or `agy-bridge watch --once`).
5. **Strip secrets before Drive upload**: NEVER upload raw `.git/`, `node_modules/`, `.venv/`, `__pycache__/`, `build/`, `dist/`, `.env*`, `*.pem`, `*.key`, `*adc*.json`, `*rclone.conf*`, `*token*`, or model weights (`*.gguf`, `*.safetensors`, `*.pt`, `*.bin`). Always pack via `agy-bridge pack` (which validates `--extra-context` as well) and verify zero secrets, API keys, refresh tokens, or personal emails exist before syncing.
6. **No Auth/CAPTCHA Bypass**: If `browser-harness`, `cdp`, or `ego-browser` encounters a Google login redirect or anti-bot gate, abort cleanly (`WebRelayAuthError`) and let the user sign in manually in the visible browser window. Never auto-click Allow or bypass Chrome authorization.
7. **Owned-Tab Isolation**: Never close the user's main Chrome or pre-existing tabs. Browser relays may close only the task-owned tab they created; `browser stop` is restricted to the dedicated isolated profile.
8. **Fail-Closed Attachments**: Never submit a prompt after an attachment timeout or partial upload. Do not enable inline fallback for multiple files, binary data, excluded files, or content over `32 KiB`.
9. **Single-writer lease & hygiene**: Respect `00_STATE/LEASE.json` (only the active `task_id` can release the lease on `collect`) and `00_STATE/.bridge.lock`; write `02_OUTBOX/` atomically via `.tmp` -> rename; keep 0 emojis, 0 personal emails, 0 secrets, 0 private LAN IPs, and 0 host-specific paths in bridge docs and outputs.
