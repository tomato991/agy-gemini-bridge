# Web Gemini Capability Boundaries, Cross-Machine Setup & Playbook (`agy-bridge` v3.2.0)

> Applies across Linux, macOS, WSL, and browser endpoints sharing your Google account. Workspace extensions, Gem bindings, and Cloud Scheduled Actions roam with the signed-in Google account.

---

## 1. Web Gemini Asymmetric Drive Boundary & System Architecture

Web Gemini (`https://gemini.google.com`) has asymmetric Google Drive access:

1. **Strong Read (Input)**:
   - Direct upload or Drive attach for docs, PDFs, CSVs, and sanitized `.txt` bundles.
   - `@Google Drive` cross-folder retrieval across Docs, Sheets, Slides, and PDFs.
   - **Gems Dynamic Binding (`06_GEM_SLOTS/`, up to 10 Drive files per Gem)**: `agy-bridge pack` uses `rclone copyto` to overwrite 5 fixed slots (`01_PROTOCOL.txt`, `02_ACTIVE_TASK.txt`, `03_CODE_SNAPSHOT.txt`, `04_LATEST_DIFF.txt`, `05_CONTEXT_EXTRA.txt`) in-place, preserving Drive File IDs with zero re-binding.
2. **Restricted Write (Output)**:
   - Native output export is limited to **Export to Docs** (and Canvas / Sheets export).
   - **Hard Boundary**: Web Gemini cannot directly write `.py`, `.ts`, `.json`, or `.md` files into `02_OUTBOX/`. Never prompt Gems or Web Gemini to write files directly into Drive folders.
3. **Three Verified Return Channels**:
   - **Return 1 (Cross-Machine, Recommended)**: Click **Export to Docs**, then run `agy-bridge pull-doc --task-id <taskId> --latest --collect` (filters `MimeType == "application/vnd.google-apps.document"`, verifies `# Result: <taskId>`, archives, resets `06_GEM_SLOTS/`, releases lease).
   - **Return 2 (Fast Text)**: Click **Copy**, then run `agy-bridge submit --task-id <taskId> --clipboard` (or `--file -` over SSH) and `agy-bridge collect --task-id <taskId>`.
   - **Return 3 (Automated Local Relay)**: `--mode browser-harness` (explicit CDP `session_id` tab on existing Chrome, closes only its owned tab), `--mode cdp` (`DevToolsActivePort` / `:9222`), or `--mode ego-browser` (`--tool-mode create_image` asset archive). All channels upload attachments sequentially and fail closed on timeout.

```text
[AGY CLI / IDE] (surgical edits, unit tests, git)
   |  (>=3 large files >300L, repo_planning, blind-audit, research)
   v
[7-Folder Bus] (~/.local/share/agy-gemini-bridge/bridge_work | gdrive:AGY_GEMINI_BRIDGE)
   00_STATE/ (PROTOCOL.md, LEASE.json, MANIFEST.json, browser_slots/)
   01_INBOX/ -> 02_OUTBOX/ -> 03_ARCHIVE/ | 04_SNAPSHOTS/ | 05_SCHEDULED/ | 06_GEM_SLOTS/
   |
   +--> Web Gemini (Gems / Deep Research / Python Sandbox / Canvas) -> pull-doc / submit
   +--> Existing Chrome CDP / browser-harness (<=85k paste + AGY_EOF, --disable-quic)
   +--> Local :11435 Sentinel (<=10,000 chars, 0 cloud tokens)
```

---

## 2. One-Time Setup (10 Minutes)

### 2.0 Prerequisites & AGY CLI Versions

- Standalone `agy-bridge` requires Python 3.8+ (stdlib only; `rclone` optional for Drive sync).
- `agy >= 1.5.16`: `~/.agents/skills` auto-discovery (`--legacy-skill` for older builds).
- `agy >= 1.5.22`: native eager MCP tools, `/bridge` slash routing, OAuth refresh, `agy conversations compact`. Restart active sessions (`agy -r <id>`) after updating.

Initialize the local/Drive bus:

```bash
agy-bridge init
```

### 2.1 Enable Google Workspace Extension

1. Sign into `https://gemini.google.com`.
2. Open **Settings -> Extensions / Connected Apps** and enable **Google Workspace** (Drive / Docs / Gmail).
3. Verify `@Google Drive` access in a test chat.

### 2.2 Create `AGY-Bridge-Auditor` Gem (`06_GEM_SLOTS/`)

1. Open **Gem Manager -> New Gem** and name it `AGY-Bridge-Auditor`.
2. Add the 5 knowledge files from `Google Drive -> AGY_GEMINI_BRIDGE/06_GEM_SLOTS/`:
   `01_PROTOCOL.txt`, `02_ACTIVE_TASK.txt`, `03_CODE_SNAPSHOT.txt`, `04_LATEST_DIFF.txt`, `05_CONTEXT_EXTRA.txt`.
3. Paste system instructions:
   - Always read `01_PROTOCOL.txt` and `02_ACTIVE_TASK.txt` first; inspect `03_CODE_SNAPSHOT.txt`, `04_LATEST_DIFF.txt`, and `05_CONTEXT_EXTRA.txt`.
   - Start every answer with `# Result: <taskId>` (exact `taskId` from `02_ACTIVE_TASK.txt`).
   - Cite `file:line` and `symbol`; rank findings `P0`/`P1`/`P2` with minimal patches and `VERIFY:` commands.
   - Never claim to write files directly into Drive; format output for **Export to Docs** or **Copy**.

### 2.3 Cloud Scheduled Actions (`https://gemini.google.com/scheduled`)

Use the templates in `05_SCHEDULED/SCHEDULED_TEMPLATES.md` (Daily AI/LLM Research Digest, Weekly Repo & Architecture Audit, CI/Benchmark Regression Radar) and import completed runs via `agy-bridge submit --task-id <id> --file -`.

---

## 3. Four High-ROI Offload SOPs

1. **Architecture & Blind Audit (`--type architecture` / `blind-audit`)**:
   `agy-bridge pack --type blind-audit --project <repo> --files ... --diff --model "4 Neon" --thinking High` -> run `AGY-Bridge-Auditor` Gem or `agy-bridge relay --mode auto` -> `pull-doc --latest --collect` -> AGY reads `03_ARCHIVE/<taskId>/<taskId>.result.md` only.
2. **External Research (`--type research`)**:
   Pack research prompt -> run Web Gemini **Deep Research** -> **Export to Docs** -> `agy-bridge pull-doc --task-id <taskId> --latest --collect`.
3. **Data Cleaning & Analysis (`--type data-analysis`)**:
   Pass sanitized CSV/logs via `--extra-context` or `--attach` -> run Web Gemini Python sandbox -> Export to Sheets/Docs -> `pull-doc` or `submit --clipboard`.
4. **Specs, Diagrams & Visual Artifacts (`--type design-canvas` / `content-draft`)**:
   Iterate RFCs, UI specs, SVG diagrams, and architecture illustrations in Web Gemini **Canvas** (`detect_visual_artifact_intent` routes diagram/SVG prompts automatically to `design-canvas`); local extraction captures inline `<svg viewBox>` via `XMLSerializer` and `immersive-entry-chip` / `design-canvas` DOM cards, or export to Docs -> `pull-doc --latest --collect`.

---

## 4. Cross-Machine & Local Channel Quick Reference

```bash
# 0. Setup, lint & Chrome 147+ authorization
agy-bridge setup
agy-bridge doctor
agy-bridge lint
agy-bridge browser status
agy-bridge browser connect --wait-allow 60

# 1. Single-process fast path (v3.2.0 multi-pool + Poteto presets)
agy-bridge run "Audit module boundaries" --project <repo> --files bridge.py \
  --model "4 Neon" --thinking XHigh --preset wish-audit --compact

# 2. Classic pack -> return -> collect
agy-bridge pack --type research --title "Topic" --instructions "Start with # Result: <taskId>."
agy-bridge pull-doc --task-id <taskId> --latest --collect
# OR:
agy-bridge submit --task-id <taskId> --clipboard && agy-bridge collect --task-id <taskId>

# 3. Auto relay & background watch
agy-bridge relay --task-id <taskId> --mode auto --reuse-existing
agy-bridge watch --once

# 4. Dual-end Git patch factory (--preset wish-patch)
agy-bridge factory --spec factory_spec.json --repo .
agy-bridge land <taskId> --repo . --verify-cmd "pytest -q"
```

- **Transport, Streaming & Extraction Hardening (`network_profile.py`, `web_relay.py`, `relay_daemon.py`, v3.2.0)**: Enforces unified proxy routing + `--disable-quic`, `<=85k` UTF-16 (`96 KiB` UTF-8 exact surrogate counting) isolated `ClipboardEvent('paste')` with `16 KB` chunk fallback and fail-closed `AGY_EOF` canary, single-`.txt` bundle aggregation (`<=350 KiB`, `12.0s` stall fallback), native Playwright `page.expect_file_chooser()` upload fallback with chip verification, unified `StreamSettleTracker` with `"Show thinking"` flicker normalization (`stable_hits >= 3`, `stable_span_s >= 2.0`), 4-tier `EXTRACT_RESPONSE_MARKDOWN_JS` SSOT (`code-block pre code` -> inline `<svg viewBox>` -> `immersive-entry-chip` / `design-canvas` / `content-draft` -> text + bare `"SVG"`/`"Code"` sentinel retry), and `35.0s` `_wait_ready` with `15s` soft-reload recovery.

---

## 5. Telemetry, Context Ablation & Troubleshooting

```bash
bridge-usage --days 14
agy-bridge analytics --days 14 --format all --refresh
agy-bridge analytics --days 14 --format x-thread
agy-bridge eval-context --replicates 3
```

- **HTTP `403` / Allow pending on Chrome 147+**: Run `agy-bridge browser connect --wait-allow 60` and click **Allow** in Chrome.
- **Unwanted isolated browser spawns**: Set `agy-bridge guard browser-policy existing-only` or pass `--reuse-existing`.
- **Mid-stream timeout**: Check `02_OUTBOX/<taskId>.partial.md` or recover from the surfaced `chat_url` via **Copy** -> `submit --clipboard` / **Export to Docs** -> `pull-doc`.
- **HTTP `302` / `429` CAPTCHA/rate-limit**: Switch to a clean proxy egress IP and re-run `agy-bridge doctor`; never bypass CAPTCHAs programmatically.
- **Public repo hygiene**: Keep `0` CJK characters, `0` emojis, `0` secrets, and `0` host-specific paths in all outputs (`agy-bridge lint`).
