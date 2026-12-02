---
name: agy-gemini-bridge
description: >-
  MANDATORY pre-flight offload gate for heavy reading (>=3 large files >300 lines),
  repo-wide architecture exploration, blind code audits, external Deep Research,
  Python-sandbox data analysis, Canvas design/content drafting, and daily intelligence
  that would push AGY CLI input context >100K tokens/step. Offloads via agy-bridge
  (v2.2.0) to Web Gemini (06_GEM_SLOTS Gem + pull-doc / submit --clipboard /
  --mode browser-harness / --mode cdp) or local :11435 4B LLM (<=10K chars, 0 cloud
  tokens), keeping only condensed results in AGY context.
---

# AGY <-> Gemini Bridge Skill (`agy-gemini-bridge`, v2.2.0 Mandatory Gate)

Use this skill to enforce compact AGY CLI context (`< 100K/step`) while offloading heavy reading, repo-wide exploration, blind audits, Deep Research, Python data analysis, Canvas design/content drafting, and daily intelligence via `agy-bridge` (`~/.local/bin/agy-bridge`).
For complete Chinese-first Web Gemini setup, `06_GEM_SLOTS/` Gem binding, 4 offload SOPs, and cross-machine playbooks, see `~/.local/share/agy-gemini-bridge/WEB_GEMINI_SETUP_AND_PLAYBOOK.md` (or `<repo>/WEB_GEMINI_SETUP_AND_PLAYBOOK.md`).

---

## 1. Mandatory Pre-Flight Offload Gate

**MANDATORY RULE**: BEFORE reading `>= 3` large files or docs (`> 300 lines` each) into AGY context, performing repo-wide architecture exploration, running blind code/architecture audits, executing external research, analyzing large CSV/log datasets, drafting long-form specs/prototypes, or gathering daily intelligence that would push AGY CLI input context **`> 100K tokens/step`**, ALL AGY conversations **MUST**:

1. Activate `agy-gemini-bridge` immediately (do NOT bulk-read `>= 3` large files with `read_file` directly into AGY conversation history).
2. Run `agy-bridge pack` to create a sanitized task package (`01_INBOX/<taskId>.md`, `04_SNAPSHOTS/<repo>/`, and in-place refreshed `06_GEM_SLOTS/*.txt` preserving Drive File IDs).
3. Offload execution through the best available channel (respecting Web Gemini's asymmetric Drive write boundary—Web Gemini reads Drive strongly via `06_GEM_SLOTS/` and `@Google Drive`, and returns results via **Export to Docs + `pull-doc`**, **Copy + `submit --clipboard`**, **`--mode browser-harness`**, or **`--mode cdp`**, NEVER by prompting Web Gemini to write `.md`/`.py` files directly into `02_OUTBOX/`):
   - First check `agy-bridge browser status`:
     - If Playwright CDP `127.0.0.1:9222` is ready and `gemini_logged_in: true`, run `agy-bridge relay --task-id <taskId> --mode cdp`;
     - Else if the live `browser-harness` daemon is available, run `agy-bridge relay --task-id <taskId> --mode browser-harness` (native file upload via `DOM.setFileInputFiles` + `activate_tab`);
   - Else if prompt length is `<= 10,000` chars (`MAX_LOCAL_LLM_PROMPT_CHARS`, ~2.5K tokens) and `:11435` is reachable, run `agy-bridge relay --task-id <taskId> --mode local-llm` (0 cloud tokens);
   - Else offload via cross-machine Web Gemini (`AGY-Bridge-Auditor` Gem bound to `06_GEM_SLOTS/`, Deep Research, Python sandbox, or Canvas) and return via `agy-bridge pull-doc --task-id <taskId> --latest --collect` (after Export to Docs) OR `agy-bridge submit --task-id <taskId> --clipboard` (after Copy).
4. Run `agy-bridge collect --task-id <taskId>` (unless `pull-doc --collect` or `agy-bridge watch` already collected) and **read ONLY the condensed result file (`03_ARCHIVE/<taskId>/<taskId>.result.md`)** into AGY CLI context before performing surgical edits (`agy-fast-cli`), verification, and Git commits.

When NOT to use `agy-bridge`:
- Small targeted edits (`<= 1-2` files) where `~/.local/bin/agy-fast-cli` (`snapshot` / `batch_search` / `outline` / `read_slices`) already keeps AGY context compact.

---

## 2. Bus Layout, Browser Profile & Telemetry Defaults

- **AGY CLI Version Requirement**: Standalone `agy-bridge` requires only Python 3.8+ and `rclone`; for AGY CLI skill auto-discovery (`~/.agents/skills`), **`agy >= 1.5.16`** is the minimum recommended version (for `< 1.5.16`, place `SKILL.md` under `~/.gemini/config/skills/agy-gemini-bridge/`). **`agy >= 1.5.20`** (verified baseline: `1.5.21`) is recommended for long-turn OAuth refresh, `503` stream resume, background task auto-resume, and `agy conversations compact`. Existing sessions must be restarted (`agy -r <id>`) after upgrading `agy` or updating this skill.
- **CLI**: `agy-bridge` (`~/.local/bin/agy-bridge`, pure Python 3, preserves proxy env vars for `rclone`, bypasses proxy for loopback `127.0.0.1`).
- **Local bus root**: `~/.local/share/agy-gemini-bridge/bridge_work` (override via `AGY_GEMINI_BRIDGE_ROOT` or `--bridge-root`).
- **Drive remote**: `gdrive:AGY_GEMINI_BRIDGE` (override via `AGY_GEMINI_BRIDGE_REMOTE` or `--remote`; pass `--no-sync` for offline runs).
- **Isolated CDP Chrome profile**: `~/.config/agy-gemini-bridge/chrome-profile` (mode `0700`, port `127.0.0.1:9222`; never touches personal Chrome).
- **Telemetry directory**: `~/.local/share/agy-gemini-bridge/telemetry/` (override via `AGY_BRIDGE_TELEMETRY_DIR`), holding `baseline_before_bridge.json`, `offload_events.jsonl`, `latest_report.{json,md}`, and `x_publish_draft.md`.
- **HTML Dashboard**: Generated locally (default `agy_bridge_analytics_latest.html` or `--html-out <path>`), serveable locally at `http://127.0.0.1:8791/agy_bridge_analytics_latest.html`.
- **7-folder relay bus**:
  - `00_STATE/`: `PROTOCOL.md`, `LEASE.json` (`idle` / `agy` / `gemini`), `MANIFEST.json` (task ledger & cumulative `estimated_saved_tokens`), `.bridge.lock` (`fcntl.flock` advisory lock).
  - `01_INBOX/`: `<taskId>.md` (written by AGY, read-only for Gemini).
  - `02_OUTBOX/`: `<taskId>.result.md` (written atomically via `.tmp` -> rename by `pull-doc`, `submit`, `browser-harness`, `cdp`, or `local-llm`).
  - `03_ARCHIVE/`: `<taskId>/` (archived by `collect` / `watch`).
  - `04_SNAPSHOTS/`: `<repo>/` (sanitized code/diff snapshots; never raw `.git/` or secrets).
  - `05_SCHEDULED/`: `SCHEDULED_TEMPLATES.md` (cloud Scheduled Actions prompts).
  - `06_GEM_SLOTS/`: 5 canonical fixed-filename `.txt` slots synced in-place via `rclone copyto` to keep Google Drive File IDs constant for one-time Gem binding (`01_PROTOCOL.txt`, `02_ACTIVE_TASK.txt`, `03_CODE_SNAPSHOT.txt`, `04_LATEST_DIFF.txt`, `05_CONTEXT_EXTRA.txt`). Slots `02..05` are automatically reset to idle placeholders on `collect` and `unlock`.

---

## 3. Four High-ROI Offload Task Types (`agy-bridge pack --type`)

Select `--type` from `research`, `architecture`, `blind-audit`, `data-analysis`, `design-canvas`, `content-draft`, `scheduled-digest`:

1. **`architecture` / `blind-audit`** -> **Long-Context + `AGY-Bridge-Auditor` Gem (`06_GEM_SLOTS/`) or `--mode browser-harness`**:
   - `pack` refreshes `06_GEM_SLOTS/` in-place with zero re-upload; Gem reads `01_PROTOCOL.txt`..`05_CONTEXT_EXTRA.txt` -> Export to Docs -> `agy-bridge pull-doc --task-id <taskId> --latest --collect` (or run `agy-bridge relay --task-id <taskId> --mode browser-harness` to upload snapshot directly).
2. **`research`** -> **Web Gemini `Deep Research` Agent**:
   - Offloads multi-step web search, spec comparison, and documentation synthesis -> Export to Docs -> `agy-bridge pull-doc --task-id <taskId> --latest --collect`.
3. **`data-analysis`** -> **Web Gemini Built-in Python Sandbox**:
   - Pass sanitized CSV/logs via `--extra-context <path>` (updates `05_CONTEXT_EXTRA.txt`, validated against exclusions and binary bytes) or attach sanitized tables directly in Web Gemini -> run Python cleaning/charts -> Export to Sheets / Export to Docs -> `pull-doc` or `submit --clipboard`.
4. **`design-canvas` / `content-draft`** -> **Web Gemini `Canvas` Split-Screen Collaboration**:
   - Iterate PRDs, RFCs, API contracts, or frontend prototypes in Canvas -> Export to Docs -> `agy-bridge pull-doc --task-id <taskId> --latest --collect` -> AGY CLI implements from `03_ARCHIVE/<taskId>/<taskId>.result.md`.

---

## 4. Standard End-to-End Workflow

### Step 1: Initialize Bus & Check Browser Readiness
```bash
agy-bridge init
agy-bridge browser status
```
If you want local full-auto CDP offload and `browser status` shows `gemini_logged_in: false`, start the dedicated browser window once and log in with `<your-google-account>`:
```bash
agy-bridge browser start
```
To stop only the dedicated bridge browser later (leaving your personal Chrome untouched):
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

3. **Channel C — Live `browser-harness` Native Upload Relay (`--mode browser-harness`)**:
   - Uses an existing `browser-harness` daemon (`AGY_BRIDGE_BROWSER_HARNESS` or `PATH`), opens and activates a foreground tab (`activate_tab` so Chrome does not pause Angular rendering), selects model (`[model, "4 Carbon", "4 Hydrogen"]` cascade fallback) and thinking depth, uploads sanitized snapshot via `DOM.setFileInputFiles` (`upload_file`), detects upstream generation errors for immediate fallback, reads back rendered DOM Markdown in `20 KiB` chunks, and closes its tab in `finally:`:
   ```bash
   agy-bridge relay --task-id <taskId> --mode browser-harness --model "4 Neon" --thinking High
   agy-bridge collect --task-id <taskId>
   ```

4. **Channel D — Automated CDP Browser Relay (`--mode cdp` / `--mode auto`)**:
   - Uses isolated Chrome on `http://127.0.0.1:9222` (`gemini_logged_in: true`), records pre-submit response count (`initial_count`), errors explicitly on mid-stream timeout, extracts clean Markdown with fenced code blocks, writes `02_OUTBOX/<taskId>.result.md` atomically, and closes its page and browser handle in `finally:`.
   - `--mode auto` routes in order: `cdp` -> `browser-harness` -> `local-llm` (`<= 10,000` chars) -> `bundle`.
   ```bash
   agy-bridge relay --task-id <taskId> --mode cdp --model "4 Neon" --thinking High
   agy-bridge collect --task-id <taskId>
   ```

5. **Channel E — Local `:11435` Sentinel (`--mode local-llm`, `<= 10,000` chars, 0 cloud tokens)**:
   - Calls `http://127.0.0.1:11435/v1/chat/completions` (`Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M`).
   - Enforces `MAX_LOCAL_LLM_PROMPT_CHARS = 10000` in `--mode auto` so oversized prompts never hit `:11435` `n_ctx=4096` overflow.
   ```bash
   agy-bridge relay --task-id <taskId> --mode local-llm
   agy-bridge collect --task-id <taskId>
   ```

6. **Channel F — Cloud Scheduled Actions (`https://gemini.google.com/scheduled`)**:
   - Use templates in `05_SCHEDULED/SCHEDULED_TEMPLATES.md` for recurring daily research, weekly repo audits, or CI/benchmark radar with 0 local CPU/GPU and 0 AGY CLI token burn.

### Step 4: Read ONLY Condensed Result
After `pull-doc --latest --collect`, `collect --task-id <taskId>`, or `agy-bridge watch --once` finishes, read ONLY `03_ARCHIVE/<taskId>/<taskId>.result.md` into AGY CLI context.

### Step 5: Analytics, X-Thread Export & Lease Recovery
```bash
agy-bridge analytics --days 14 --format md
agy-bridge analytics --days 14 --format x-thread
agy-bridge analytics --days 14 --format html
agy-bridge analytics --days 14 --format json
agy-bridge analytics --days 14 --format all --refresh
agy-bridge analytics --init-baseline
agy-bridge status
agy-bridge unlock
agy-bridge stats
```
- `agy-bridge-telemetry.timer` (`systemd --user`, every 30 min) runs `agy-bridge analytics --refresh` to update `telemetry/latest_report.{json,md}`, `telemetry/x_publish_draft.md`, and the Zero-CDN HTML dashboard (`http://127.0.0.1:8791/agy_bridge_analytics_latest.html` when served locally).
- Pass `--include-synthetic` only when explicitly auditing synthetic test runs.

---

## 5. Mandatory Rules & Red Lines

1. **`--synthetic` Rule for Self-Tests**: ALL smoke tests, unit/E2E probes, and verification runs calling `pack`, `relay`, `submit`, `pull-doc`, or `collect` MUST pass `--synthetic` so `telemetry/offload_events.jsonl` and X publication attribution metrics are NEVER polluted by synthetic test data.
2. **Strict `--task-id` Allowlist & Path Containment**: All commands accepting `--task-id` enforce `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` (no `..`, `/`, or `\`) and verify resolved target paths stay within `bridge_work`.
3. **Never Prompt Web Gemini to Write Drive Files Directly**: Do NOT instruct Web Gemini or Gems to write `.md`/`.py`/`.json` files directly into `02_OUTBOX/`. Always return via **Export to Docs + `pull-doc`**, **Copy + `submit --clipboard`**, **`--mode browser-harness`**, or **`--mode cdp`**.
4. **No shell combinators in unattended cron / background threads**: NEVER put `&&`, `;`, `||`, `|`, `$(...)`, or `$VAR` inside unattended `schedule` or background `ConversationService` commands. Issue one plain command per call (e.g., `agy-bridge status` or `agy-bridge watch --once`).
5. **Strip secrets before Drive upload**: NEVER upload raw `.git/`, `node_modules/`, `.venv/`, `__pycache__/`, `build/`, `dist/`, `.env*`, `*.pem`, `*.key`, `*adc*.json`, `*rclone.conf*`, `*token*`, or model weights (`*.gguf`, `*.safetensors`, `*.pt`, `*.bin`). Always pack via `agy-bridge pack` (which validates `--extra-context` as well) and verify zero secrets, API keys, refresh tokens, or personal emails exist before syncing.
6. **No Auth/CAPTCHA Bypass**: If `browser-harness` or CDP encounters a Google login redirect or anti-bot gate, abort cleanly (`WebRelayAuthError`) and let the user sign in manually in the visible browser window.
7. **Single-writer lease & hygiene**: Respect `00_STATE/LEASE.json` (only the active `task_id` can release the lease on `collect`) and `00_STATE/.bridge.lock`; write `02_OUTBOX/` atomically via `.tmp` -> rename; keep 0 emojis, 0 personal emails, 0 secrets, 0 private LAN IPs, and 0 host-specific paths in bridge docs and outputs.
