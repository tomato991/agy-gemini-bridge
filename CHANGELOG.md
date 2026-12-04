# Changelog

All notable changes to `agy-gemini-bridge` are documented in this file.

## [Unreleased]

### Added
- **Stage-0 telemetry correlation backfill (`mcp_server.py`, 2026-12-04)**: when the calling agent omits `trigger_id`/`decision_id`, `bridge_run` now derives `trigger_id = agent:<first-8-of-ANTIGRAVITY_CONVERSATION_ID>` (or `agent-unknown`) and `decision_id = uuid4().hex[:16]` so every offload is attributable to a session + trigger source in `guard_funnel.jsonl`. Caller-supplied values are respected; the backfill is `try/except`-wrapped and never affects the offload path. No behavior change to dispatch, model routing, or thresholds.

### Documented
- **Agent-initiated offload path (`README.md`)**: clarified that offload is triggered not only by the guard hook or explicit user request, but also by the agent itself via the always-on hard gate (`~/.ai-shared/AGY_GEMINI_BRIDGE_GUARD.md`, "≥3 large files >300 lines for full-text cross-file reasoning"). Added the three coexisting initiators (`user-explicit` / `agent-rule` / `guard-auto`) and the shared atomic dispatch ledger (`session_id + task_fingerprint + context_hash`) that prevents duplicate runs.
- **Known Issues (`README.md`)**: documented 3 Critical defects found by a 2026-12-04 `blind-audit` offload and confirmed by local line-level cross-check — synthetic-flag env pollution (`bridge.py` `_effective_synthetic`), background-job lost update (`autopilot.py`), and sync-queue data loss on crash (`bridge.py` `_flush_sync_queue`).

## [2.7.0] - 2026-12-03

### Added
- **Trigger Engine v2.7.0 (Trigger Engine 2.0 Whole-Prompt, Structural & Session-Context Classifier in `agy_guard.py`)**:
  - Added `<USER_REQUEST>` unwrapping and Markdown blockquote normalization before scoring, expanded Chinese and English Swarm/subagent/daemon brief exemptions (`worker_exempt`), expanded `TRIVIAL_LOCAL_RE` acks and standalone shell commands, expanded `LIGHT_EDIT_ANCHOR_RE` (`file:line-line`, small-fix anchors), and added clause-level `LOCAL_GIT_ONLY_RE` zeroing for pure git merge/branch/push clauses while removing the direct-action splitter from `CLAUSE_SPLIT_RE`.
  - Introduced weak vs. strong signal separation (`WEAK_ACTION_SIGNAL_RE` / `WEAK_OBJECT_SIGNAL_RE` capped at `+1` `weak_action_object` when no strong signal is present), `PLANNING_DOC_MUTATION_RE`, visual QA `STRONG_HEAVY_RE` triggers, expanded `EVERYDAY_OFFLOAD_RE` (decision sanity, ideation, gap/next steps, fault diagnostics), structural bonus (`_compute_structural_bonus` for 3+ clauses, 2+ file/symbol refs, or technical questions), `open_consult_everyday` routing (`4 Hydrogen` / `High`), and single-I/O `session_ctx` pressure bonuses (`cum_read_lines`, `cum_read_bytes`, `large_files_count`, `repo_planning_active`) inside `_handle_prompt_submit`.
  - Fixed `LIGHT_EDIT_ANCHOR_RE` suppression so mixed prompts (e.g., `"fix line 10 AND audit the entire architecture"`) remain `heavy` rather than being downgraded by a minor line anchor.
  - Added `PreToolUse` normalized file-path deduplication (re-reading 1 file multiple times no longer inflates the large-file counter) and a `2`-doc offload threshold when `repo_planning` is active.
- **Tunable `trigger_sensitivity` (`conservative` | `balanced` | `proactive`)**:
  - Exposed via `guard.json` (`AGY_BRIDGE_TRIGGER_SENSITIVITY`), `agy-bridge setup --trigger-sensitivity`, `agy-bridge guard sensitivity`, `autopilot`, and `mcp_server`.
  - Displayed in `agy-bridge doctor` (`Guard Config`: `mode=..., browser_policy=..., sensitivity=..., auto_warm_daemon=..., hook=...ms`) and `agy-bridge guard test-prompt` (strictly read-only clause, signal, penalty, role, and rendered-nudge breakdown).
- **Safe `existing-only` Nudge-Only `PreInvocation` & Role-Aware Guidance**:
  - Enforced zero background Chrome / `WarmPoolDaemon` pre-dispatch under `existing-only` and `existing-first` `browser_policy` (eliminating background Chrome contention) with clear role-aware nudges (`4 Neon` / `XHigh` for planning & concise verdicts, `4 Hydrogen` / `High` default for everyday doc/comparison/explanation/Q&A and code/prose writing, optional manual `4 Carbon` / `Low` override).
  - Updated built-in everyday routing defaults (`autopilot.py`, `agy_guard.py`, `guard_ops.py`, `bridge.py` `fanout`, and `mcp_server.py` schema) from `4 Carbon` / `Low` (180s) to `4 Hydrogen` / `High` (240s), while keeping explicit manual `model="4 Carbon"` overrides defaulting to `Low` (180s).
  - Extended `analytics.py` trigger and role observability (`by_reason`, `by_role`, `bg_skip_reasons`, `conversion_rate_pct`) and `mcp_server.py` correlation telemetry.
- **Version Lockstep (`2.7.0`)**: Synchronized version constants and documentation across CLI (`bridge.py`), daemon (`relay_daemon.py`), DX (`dx_ops.py`), guard/control modules, plugin metadata, `skills/agy-gemini-bridge/SKILL.md`, `README.md`, and `CHANGELOG.md`.

## [2.6.0] - 2026-12-03

### Added
- **Standalone cross-platform `./install.sh` (Linux & macOS)**: One-command installer checking `python3 >= 3.8`, symlinking `agy-bridge` and `bridge-usage` into `--prefix` (default `~/.local/bin`), linking the AGY plugin and skills (`--legacy-skill`), optionally installing Linux `systemd --user` units (`--systemd`), supporting `--with-drive`, `--offline`, `--force`, `--dry-run`, and non-destructive `--uninstall` (preserving user `bridge_work/` archives and `guard.json`). Handles read-only repo mounts gracefully.
- **New `dx_ops.py` & top-level `agy-bridge setup` / `agy-bridge doctor`**:
  - `agy-bridge setup`: Auto-detects existing Chrome / `browser-harness` (defaulting to `existing-only` + `auto_warm_daemon=False` when present, else `existing-first`), initializes the local 7-folder bus without requiring `rclone`, installs plugin/skills, writes `browser_policy` into `guard.json`, previews conflicting symlinks cleanly in `--dry-run` (`would_require_force=True`), and prints the minimal smoke command (`agy-bridge run "Reply with exactly: BRIDGE_OK"`).
  - `agy-bridge doctor`: Strictly read-only diagnostic checklist (zero browser launches, zero cache/funnel file writes via pure `classify_prompt_intent`) covering Python `>= 3.8`, `PATH`, AGY plugin/MCP/skill/version lockstep (`[WARN]` on version mismatch), `guard.json` policy, browser channels (`browser-harness`, `DevToolsActivePort`, CDP, Playwright, optional `ego-browser`/`:11435`/`rclone`), and live `https://gemini.google.com/app` reachability with proxy credential redaction and explicit Google `/sorry/index` CAPTCHA & `HTTP 429` detection.
- **Ergonomic `agy-bridge run "<prompt>"` & graceful no-`rclone` local mode**: Added optional positional `prompt` argument (auto-generating `--title` when omitted) and automatic local-only fallback when `rclone` is not installed (unless `--remote` or explicit Drive commands are invoked).
- **Cross-platform Chrome/Chromium/Brave/Canary/Snap/WSL discovery & `browser-harness` serialization lock**: Expanded `DevToolsActivePort` and Chrome binary discovery across macOS, Linux, Snap, and WSL, and added an `fcntl.flock` lock (`browser_harness.lock`) around `relay_via_browser_harness()` to prevent concurrent tab collisions.
- **Persistent `browser_policy` (`existing-only` | `existing-first` | `warm-pool`)**: Configured in `guard.json` (`agy-bridge guard browser-policy ...`, `AGY_BRIDGE_BROWSER_POLICY`, `AGY_BRIDGE_NO_LAUNCH=1`) and enforced across `bridge.py`, `mcp_server.py`, `autopilot.py`, and `agy_guard.py`.
- **3-Tier Model & Thinking Routing (`4 Neon` + `XHigh` / `4 Hydrogen` + `High` / `4 Carbon` + `Low`)**: Routed `architecture`, `blind-audit`, `files`, and `diff` (and concise final review verdicts) to `model="4 Neon", thinking="XHigh"` (with ordered `XHigh` -> `Extra High` -> `High` Web Gemini UI fallback in `web_relay.py`), routed `content-draft`, `design-canvas`, and `data-analysis` to `model="4 Hydrogen", thinking="High"` (`default_execution_model` / `default_execution_thinking`), and kept everyday `research` Q&A on `model="4 Carbon", thinking="Low"`.
- **Mid-stream timeout partial output recovery**: Added `WebRelayTimeoutError` carrying partial Markdown and `chat_url`, persisting non-empty partial output to `02_OUTBOX/<taskId>.partial.md` with actionable recovery hints.

### Fixed
- **`browser status` false-negative (`ready_for_relay`) & Playwright-only `authorization_required` loop**: Distinguished idle attached-tab state (`tab_attached`) from persistent daemon authorization (`ready_for_relay`) and avoided endless `browser connect` loops for Playwright-only setups.
- **MCP & autopilot `task_id` / `elapsed_ms` reporting**: Fixed `task_id=None` and `elapsed_ms=None` in `mcp_server.py` and `autopilot.py`.
- **Test-suite browser isolation & `/tmp/` whitelist test fix**: Guarded `trigger_background_warm_daemon()` and isolated test `setUp` fixtures (plus non-`/tmp/` temp dirs in `test_usage_and_autotriggers.py`) to eliminate orphan `EgoBrowser` Chrome leaks and reach 100% unit test pass.
- **English-first launch polish & version lockstep**: Scrubbed internal/corporate test references, removed mixed non-English snippets from English docs/skills/rules, and synchronized version strings across all modules, plugin manifests, skills, `README.md`, and `CHANGELOG.md` to `2.6.0`.

## [2.5.0] - 2026-12-02

### Added
- **Native AGY CLI v1.5.22 plugin & eager MCP tools**: Added `plugins/agy-gemini-bridge/scripts/mcp_server.py` exposing `autopilot`, `run`, `jobs`, and `usage` tools, `/bridge` slash routing, persistent background job queue (`~/.cache/agy-guard/jobs/`), speculative background dispatch for everyday queries, and the standalone `bridge-usage` CLI.
- **Token-budget optimization**: Slimmed `skills/agy-gemini-bridge/SKILL.md` for minimal per-session token overhead and added `WarmPoolDaemon` UDS fast-path pre-warming.

## [2.4.0] - 2026-12-02

### Added
- **10x fast path & multi-transport relay**: Added single-process `run` / `ask` fast path, scoped parallel `fanout`, `inline` / `bundle` / `github-mcp` transports, `handoff --from-brain`, and `--async-sync` Drive queueing.
- **Guard v2.4.0 advisory escalation & ops**: Added multi-signal prompt intent classifier, cumulative read-budget tracking, and `agy-bridge guard` subcommands (`status`, `funnel`, `mode`, `install`, `uninstall`, `doctor`, `test-prompt`, `reset-env`).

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
