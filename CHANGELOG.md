# Changelog

All notable changes to `agy-gemini-bridge` are documented in this file.

## [2.3.1] - 2026-12-02

### Added
- **Chrome 147+ `DevToolsActivePort` discovery & `browser connect`**: Added loopback `DevToolsActivePort` parsing with HTTP `404`/`403` state mapping, read-only `browser status`, and `agy-bridge browser connect --wait-allow 60` persistent authorization held by `browser-harness` daemon.
- **Existing-Chrome-first `--mode auto` & launch guards**: Prioritized `browser-harness` (`usable` when daemon is alive even before `browser_ready`) and `cdp` over `ego-browser`; added `--reuse-existing`, `--no-launch`, `--attach-existing`, `--wait-allow`, `--devtools-active-port-file`, `--upload-timeout`, `--debug-upload`, and opt-in `--inline-small-attachment-fallback` (`<= 32 KiB` single UTF-8 file).
- **Direct CDP `--attach` & `--thinking` parity**: Unified attachment upload and thinking-level forwarding across `browser-harness`, `cdp`, and `ego-browser`.

### Fixed
- **Eliminated hardcoded `/u/2/app`**: Switched `DEFAULT_GEMINI_APP_URL` to `https://gemini.google.com/app` with clean `/app` or `/u/<n>/app` inheritance from existing tabs, strict owned-tab cleanup (never closing user tabs or main Chrome), and `activate_tab()` foreground activation before readiness polling so Chrome does not throttle Angular hydration.
- **Reliable `.txt` upload staging, sequential multi-file upload & fail-closed diagnostics**: Staged temporary `.txt` upload copies (leaving `SNAPSHOT.md` untouched, cleaned in `finally:`), added upload menu/composer `input[type=file]` scoring (`selectedMultiple`) and sequential single-file upload across `browser-harness`, `cdp`, and `ego-browser` (waiting per chip/spinner settle so single-file Gemini inputs mount every attachment reliably), and surfaced sanitized `--debug-upload` diagnostics without submitting incomplete prompts on upload timeout.

## [2.3.0] - 2026-12-02

### Added
- **Native `--mode ego-browser` channel (Ego Lite v2.2.1)**: Added `relay_via_ego_browser` and `is_ego_browser_available` in `web_relay.py` with automatic `--mode auto` fallback (`cdp -> browser-harness -> ego-browser -> local-llm -> bundle`), multi-file sanitized `--attach`, optional `--tool-mode create_image`, automatic generated-image/chart capture into `02_OUTBOX/<taskId>_assets/` -> `03_ARCHIVE/<taskId>/assets/`, and guaranteed `task.finish({ keep: [] })` cleanup.
- **macOS native compatibility**: Added `pbcopy`/`pbpaste` clipboard support in `bridge.py`, macOS Chrome path detection in `CHROME_BINARY_CANDIDATES`, `Path.home()` exception guard in `detect_display_env`, and `/private/var` symlink-safe assertions in `test_bridge.py`.

### Fixed
- **Live Gemini mode picker DOM selectors**: Updated `_select_gemini_model`, `browser-harness`, and `ego-browser` model switchers to match `<gem-menu-item role="menuitemradio">` and open the `Thinking level` submenu before matching `Low`/`Medium`/`High`.
- **Markdown extractor noise filter**: Ignored `uploader-file-preview`, `sources-list`, `model-response-disclaimers`, `tts-control-v2`, and `message-actions` tags in `EXTRACT_RESPONSE_MARKDOWN_JS`.

## [2.2.0] - 2026-12-02

### Security & Reliability
- **Strict `task_id` allowlist & path containment (`P0-1`)**: Enforced `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` in `_validate_task_id` and verified `target.resolve().relative_to(base.resolve())` across `relay`, `submit`, `pull-doc`, `collect`, and `watch`.
- **Safe lease release (`P0-2`)**: Restricted `_collect_task` so `LEASE.json` resets to `idle` only when `lease.get("task_id") == task_id`.
- **Expanded secret & path redaction (`P1-1`, `P2-1`)**: Fixed prefixed environment variable redaction (e.g., `GEMINI_API_KEY=`, `GOOGLE_CLIENT_SECRET=`, `DB_PASSWORD=`), added Google OAuth refresh token (`1//...`) redaction, enforced exclusion/binary checks on `--extra-context`, redacted telemetry `note` fields, and expanded `_HOST_PATH_RE` before path leaf extraction in `sanitize_repo_name`.
- **Verified `pull-doc` import (`P1-2`)**: Switched doc discovery to `rclone lsjson` filtered strictly to `MimeType == "application/vnd.google-apps.document"` and required `# Result: <taskId>` header verification before writing `02_OUTBOX/` (override with `--allow-unmatched-header`).
- **Advisory locking, sync freshness, and slot reset (`P1-3`)**: Added `fcntl.flock` on `00_STATE/.bridge.lock`, removed the `+0.5s` mtime skip on state JSON pulls, and reset `06_GEM_SLOTS/` (`02..05`) to idle placeholders upon `collect` and `unlock`.
- **`rclone` argument injection guard (`P2-2`)**: Rejected leading `-` arguments passed to `rclone` paths/remotes.

### Relay, Analytics & Open-Source Packaging
- **Native `--mode browser-harness` relay (`P1-5`)**: Integrated live-verified `browser-harness` automation using `activate_tab`, `DOM.setFileInputFiles` (`upload_file`), cascade model fallback, upstream error detection, and `20 KiB` chunked DOM Markdown retrieval.
- **CDP hygiene & timeout safety (`P1-5`, `P2-3`)**: Snapshot pre-submit `model-response` count (`initial_count`), raise explicit error on mid-stream timeout while generation is active, and always close CDP browser handles in `finally:`.
- **Consistent telemetry & dashboard units (`P1-4`, `P2-3`)**: Require `collect` for realized savings by default, unify `bridge.py` token estimation with `analytics.estimate_tokens()`, preserve immutable `baseline_date`, scope `before_after` to `--days`, and render cache-hit-rate deltas with `pp` suffix.
- **Portable OSS distribution**: Added `bin/agy-bridge` wrapper, `LICENSE` (MIT), `.gitignore`, portable `%h/` `systemd --user` units, portable `skills/agy-gemini-bridge/SKILL.md`, and bilingual `README.md`.

## [2.1.0] - 2026-12-02

### Added
- **7-folder relay bus (`06_GEM_SLOTS/`)**: Added five fixed-filename `.txt` slots synced in-place via `rclone copyto` to keep Google Drive File IDs constant for one-time `AGY-Bridge-Auditor` Gem binding.
- **`pull-doc` command**: Added `rclone --drive-export-formats md` retrieval for Web Gemini Export-to-Docs workflows, with `--latest`, `--doc-name`, `--search-root`, and `--collect`.
- **Clipboard submission**: Added `agy-bridge submit --clipboard` with display environment detection (`xclip`, `xsel`, `wl-paste`).
- **Expanded task types & context**: Added `data-analysis`, `design-canvas`, and `--extra-context` (sanitized into `05_CONTEXT_EXTRA.txt`).
- **Authoritative Web Gemini playbook**: Documented asymmetric Drive read/write boundaries, Gem setup, Scheduled Actions, and 4 offload SOPs in `WEB_GEMINI_SETUP_AND_PLAYBOOK.md`.

## [2.0.0] - 2026-12-01

### Added
- **Isolated Chrome CDP relay (`web_relay.py`)**: Added dedicated `chrome-profile` lifecycle (`browser start|status|stop`), login/CAPTCHA fail-closed guards, model cascade fallback, and Markdown extraction.
- **Local 4B sentinel (`--mode local-llm`)**: Added loopback `http://127.0.0.1:11435` routing with `MAX_LOCAL_LLM_PROMPT_CHARS = 10000` guard and `--mode auto` waterfall.
- **Before/After telemetry (`analytics.py`)**: Added frozen pre-bridge baseline tracking, `1x` direct vs `4.0x` multi-turn compounded token savings, `--synthetic` isolation, X-thread export, and Zero-CDN HTML dashboard.
