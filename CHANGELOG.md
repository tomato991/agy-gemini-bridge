# Changelog

All notable changes to `agy-gemini-bridge` are documented in this file.

## [Unreleased] - v3.6.0 Gemini Web Tools & v4.0-alpha2 Go Single Binary

### Added
- **Go v4.0 Single Binary (Zero Third-Party Dependencies, `go/`)**:
  - **Phase 1 (`v4.0.0-alpha1`, PR #86)**: Zero-dep Go stdlib static binary (`6.6 MB` macOS arm64 / `7.0 MB` Linux amd64) with native RFC 6455 WebSocket CDP client (`go/internal/cdp`), embedded pure-ASCII `AGY_DOM_JS v5` (`go/internal/dom`), `<7ms` fast-exit `guard` hook (`6.56 ms` p50 vs `53.76 ms` Python = `8.2x`), `6.29 ms` `run --preview` (`22.7x`), `7.05 ms` stdio JSON-RPC 2.0 `mcp-server` (4-tool cap), `doctor`, `setup`, and Strangler-Fig Python fallback.
  - **Phase 2 (`v4.0.0-alpha2`)**: Native Go warm-pool CDP tab daemon (`go/internal/daemon` over `0o600` AF_UNIX with P0 foreground seat reservation `POOL_RESERVED_FOR_P0`, 25-turn tab recycle watermark, and hung-renderer quarantine), multi-account waterfill lease router + 429/402 circuit breaker + bounded TTL response cache + loopback-only `oMLX :9999` / `:11435` local LLM client (`go/internal/pool`), and native `daemon`, `pools`, `usage`, `autopilot`, and `--local-llm` / `--daemon-socket` CLI commands.
  - **Phase 3 (5-Platform Release & Contract Parity)**: Added Windows build-tag splits (`*_unix.go` / `*_windows.go`) enabling static zero-dep builds across all 5 targets (`darwin/arm64`, `darwin/amd64`, `linux/amd64`, `linux/arm64`, `windows/amd64`), expanded CI Go matrix to `windows-latest`, added cross-language Go <-> Python JSON contract parity tests (`tests/test_v400_go_contract_parity.py`), SHA-256 verified `install-go.sh`, Homebrew formula (`packaging/homebrew/agy-bridge.rb`), and automated 5-platform GitHub Release workflow (`.github/workflows/release-go.yml`).
- **Tier 1 Gemini Web Native CLI Powers (`v3.6.0`, PR #85)**:
  - Upgraded `AGY_DOM_JS` to `__v: 5` across both `gemini_dom_js.py` and `go/internal/dom/agy_dom.js`: added `enableToolMode` (`create_image`, `deep_research`, `canvas`), 2026 `@` mention skill selection (`selectSkillSlash` + `/` fallback + chip-preserving `append: true` paste), idempotent `confirmResearchPlan`, `extractCitedSources`, and `extractCanvasArtifact` (switching 2026 `inline-preview` to `Code` view, `<= 512 KiB` cap).
  - Added `--skill` (fail-closed SHA-256 verification against `skills/web/*/manifest.json`) and `--tool-mode` (`create_image|deep_research|canvas`, `>= 600s` default timeout floor for `deep_research`) to `bridge.py` with zero new MCP tools.
- **Illustrated Bilingual Visual Documentation (`README.md`, `README.zh-CN.md`, `docs/ONE_CLICK_DEPLOY.md`, `assets/`)**:
  - Added `assets/v400_go_quickstart_and_benchmarks.svg` (Solo vs Heavy Power User tracks + M5 Max Go vs Python latency chart) and `assets/v360_gemini_tools_and_skills_flow.svg` (Deep Research, Canvas, Create Image, and `@Skills` fail-closed pipeline).
- **macOS Gemini.app Roadmap and Companion Documentation (`docs/GEMINI_APP_INTEGRATION_ROADMAP.md`, `integrations/gemini_app_ext/README.md`, `README.md`, `README.zh-CN.md`)**:
  - Added the authoritative Gemini.app integration roadmap and threat model (`app-sandbox=false`, `automation.apple-events=true`, `network.server=true`; sanitized snapshot limits, `airgap=true` hard block, L1-L5 matrix, upstream auto-continue Option A disclosure vs planned PR-3 Option B single-dispatch wrapper, PR #96 `7daa2ea` -> PR #97 -> PR-3 -> PR-4 exit gates, and manual `Settings > Connected Apps` `AllowFullFileAccess: false` checklist).
  - Documented new `gemini_app_controls.swift` actions (`sidebar-filter`, `sidebar-toggle`, `model-prev`, `agent_home` detection, `composer_has_draft` and temp-chat activation/restore guards) and `gemini_readonly_mcp.py` (`ping` protocol/tool support plus bounded `get_capabilities`/`read_public_receipt`), with honest `21/120 LIVE_VERIFIED` status counts and synced bilingual README notes.

### Fixed
- **v3.6.0 Fail-Closed & Reused-Tab Hardening (`bridge.py`, `gemini_dom_js.py`, `relay_daemon.py`, `go/internal/dom/agy_dom.js`)**:
  - Fixed `cmd_relay` overwriting the `deep_research` 600s timeout floor when `timeout_explicit=False`, gated cross-pool failover and explicit `--mode local-llm|http-api|cdp|bundle` against silently dropping `--skill` or `--tool-mode`, reversed `confirmResearchPlan` scan + excluded sidebar buttons for reused SPA tabs, gated `window.monaco.editor.getModels()` on a visible Canvas panel, narrowed `selectSkillSlash` fallback regex to `firstLine`, widened Deep Research spinner detection in `settleCheck`, and fixed `POOL_RESERVED_FOR_P0` when `fg_waiters > 0` in `relay_daemon.py`.

## [3.5.0] - 2026-12-15

### Added
- **Informational Outbound Preview (`agy-bridge run --preview`) & Tighten-Only Session Policy (`bridge.py`, `_bridge_util.py`)**:
  - Added zero-network, zero-browser `agy-bridge run --preview` reporting included/excluded files, sensitive-file diff filtering (`--no-ext-diff --no-textconv`), redaction counts, token estimates, fail-closed `.agy-bridge-policy.toml` airgap & loopback endpoint verification, and deterministic `preview_sha256` digests.
  - Added monotonic tighten-only `resolve_effective_session_policy` (session overrides can only tighten airgap/readonly/approval restrictions, never loosen them) and static, secret-free `ERROR_REMEDIATION_HINTS` / `get_error_remediation_hint`.
- **Doctor Live MCP Stdio Handshake & Explicit Relay State Diagnostics (`dx_ops.py`)**:
  - Added short-lived local `mcp_stdio_handshake` check (`initialize -> notifications/initialized -> tools/list`) with strict `<= 8` hard tool cap, nonzero-exit rejection, pagination/malformed-entry validation, `AGY_BRIDGE_DISABLE_HEALTH_KEEPWARM=1`, and timeout process cleanup.
  - Added `classify_browser_relay_state` distinguishing `ready`, `signed_out`, `wrong_surface`, `tab_unavailable`, `reply_pending`, and unobserved `unknown` with an explicit `transport_reachable` flag.
- **Scoped Gemini Web Fallback Selectors (`gemini_dom_js.py`, `web_relay.py`)**:
  - Added composer-scoped `mat-icon[fonticon="stop"]` stop fallback, `.thinking-block` transient thinking filter, and localized new-chat fallback aria-label selector (MIT-attributed to `zj895168-SHEEP/geminidock-win`).
- **Third-Party MIT Notices, 1-Click AI Setup & Pure-Gemini Ecosystem Credits (`THIRD_PARTY_NOTICES.md`, `README.md`, `README.zh-CN.md`)**:
  - Added `THIRD_PARTY_NOTICES.md` preserving full upstream MIT copyright and license texts for `mingzi206-gh/GemBridge` (`v0.8.0`) and `zj895168-SHEEP/geminidock-win` (`de497b7290ec9b16a88e24546809a3f2e0d5ee80`).
  - Added bilingual **1-Click AI Setup** prompts (with `--dry-run`, explicit approval pause, `agy-bridge doctor`, and platform-specific `--uninstall` rollback) and dedicated **Credits (Code Adapted)** + **Related Gemini Ecosystem Projects** sections.

## [3.4.0] - 2026-12-15

### Added
- **Proactive Research-to-Execution Intel Bus (`intel_bus.py`, `bridge.py`, `_bridge_util.py`, `plugins/agy-gemini-bridge/scripts/agy_guard.py`, `tests/test_intel_bus.py`)**:
  - Added `agy-bridge intel {sync,list,review,promote}` CLI (zero new MCP tools, preserving `MCP_TOOL_CAP <= 8`) to ingest external Gemini Scheduled / Deep Research reports from `--file`, `--dir`, or Google Drive `--from-doc`, sanitize secrets/host paths, quarantine Indirect Prompt Injection payloads, and promote human-approved cards into `<repo>/docs/INTEL_ROADMAP.md` (14-day TTL auto-archiving) and `<repo>/docs/intel/<slug>.md`.
  - Added opt-in `guard.json` toggle `intel_brief_inject` (`AGY_BRIDGE_INTEL_BRIEF_INJECT=1`, `intel_brief_max_chars <= 1200` / `<= 400 tokens`) so `SessionStart` surfaces only active approved pointers without bloating context.
  - Added 2 pinned read-only Gemini Web Skills under `skills/web/`: `paper-anatomy-extractor` and `tech-breakthrough-radar` (SHA-256 & YAML frontmatter verified by `bridge_lint.py`).

### Fixed
- **Dual-Gen Gemini Web React + StyleX + Base UI DOM Compatibility (`gemini_dom_js.py`, `web_relay.py`, `relay_daemon.py`, `tests/test_p0_agent_guard_and_scheduled.py`)**:
  - Added dual-generation selector support for Google's React/StyleX rollout alongside legacy Angular (`model-response, [data-test-id="model-response"]`, `user-query, [data-test-id="user-query"]`, `[data-test-id="prompt-input"][contenteditable="true"]`, `Open input menu` / `upload types`, Base UI portal menus, and `ul[aria-label="Attached files"] li` attachment preview chips), bumped `window.__agyDom.__v` from `3 -> 4` for live tab hot-upgrade, and added idempotent `user-query` count confirmation to prevent duplicate re-sends.
  - Fixed `_BaseTransport.call_js` to invoke zero-argument arrow-function expressions (`() => { ... }`) under CDP `browser-harness`, resolving Linux file-input discovery and real attachment uploads on both React/StyleX and Angular frontends.

## [3.3.0] - 2026-12-15

### Added
- **2-Tab Parallel Warm Pool & Config Persistence (`relay_daemon.py`, `_bridge_util.py`, `test_perf_and_safety.py`)**:
  - Raised default warm browser pool concurrency from `1` to `2` (`relay_pool_size` persisted in `guard.json`, bounded `1..8`, precedence: explicit > `AGY_BRIDGE_RELAY_POOL_SIZE` > `guard.json` > default `2`) and expanded dynamic `acquire_timeout` from `30s` to `60..90s`.
  - Fixed multi-tab `ego-browser` initialization to adopt unclaimed pages via `task.pages()` or create real extra tabs via `await task.newPage()` (with lazy recovery in `handleRelay`), eager-prewarming `p1` while lazy-warming `p2..pN` on first concurrent burst, and fixed a `shutdown(keep_tabs=true)` close-event race.
- **Gemini Agent Guard, 100-Point Agent Scorecard & Daily Dev Relay (`agent_guard.py`, `gemini_dom_js.py`, `web_relay.py`, `bridge.py`, `skills/web/`)**:
  - Added `<7ms` Chat-surface safety preflight (`probeSurfaceGuard`, `clickChatSurface`, `__agyDom` v3) across `browser-harness`, `ego-browser`, and `ego-browser-warm` with `PYTEST_CURRENT_TEST` host isolation.
  - Added 4 pinned read-only Web Skills under `skills/web/` (`agy-bridge-auditor`, `migration-evidence-packer`, `upstream-fix-tracer`, `workspace-acceptance-extractor`) with YAML frontmatter enforcement in `bridge_lint.py`.
  - Added `agy-bridge scheduled {init,allow,import,record-skip,digest,rate,scorecard,pack-context,intake,approve,dispatch}` covering 100-point `A1-A4` scoring, 10-handoff kill-switch, Google Docs `--from-doc` intake, and human-approved dispatch with `DISPATCHING` mutex and `git HEAD` binding.
- **Bilingual Launch-Ready Documentation Overhaul (`README.md`, `README.zh-CN.md`, `docs/benchmarks/README.md`)**:
  - Rewrote English and Simplified Chinese READMEs for external developer clarity: removed internal PR/SHA/Wave jargon from top-level landing pages, added category-based "Where It Fits" ecosystem comparison, labeled benchmark denominators explicitly, documented 2-tab warm pool and Gemini Agent relay, and updated offline test badge to `1,070`.
- **Wave 14 Open-Source Launch Polish & 4-OS CI (`.github/workflows/ci.yml`, `README.md`, `README.zh-CN.md`, `docs/ARCHITECTURE_DEEP_DIVE.md`, `SECURITY.md`, `CONTRIBUTING.md`, `bridge_lint.py`, `agy_guard.py`)**:
  - Rewrote `README.md` (`66.7 KB -> 12.6 KB`) into an Inverted-Pyramid product showcase leading with a direct **Without Bridge (Stock Agent) vs With `agy-gemini-bridge`** comparison + reproducible sample benchmark statistics, extracted full deep-dive specs to `docs/ARCHITECTURE_DEEP_DIVE.md`, and shipped native Simplified Chinese `README.zh-CN.md` (with `_LOCALE_MD_EXEMPT` support in `bridge_lint.py`).
  - Added cross-platform GitHub Actions CI (`ubuntu-latest` Py3.11/3.12, `macos-latest` Py3.12, `windows-latest` Py3.12 + Node 20 — 4/4 green), `SECURITY.md`, and `CONTRIBUTING.md`; fixed native Windows `os.getuid()` guard in `agy_guard.py`, Windows CRLF frontmatter stripping in OpenCode/Pi plugins, and trimmed `plugins/agy-gemini-bridge/rules/AGENTS.md` to `1,427 B`.
- **Wave 13.1 Telemetry Closure (`agy_guard.py`, `usage_report.py`, `tests/test_wave13_telemetry_closure.py`)**:
  - Logged `session_arm_assigned` once per session on `SessionStart` (covering subagents), joined immutable pre-window A/B arm assignments across reporting windows, tightened `deny_followup_audit` to exclude soft advisory nudges, and surfaced `Multi-Host Saved` (`opencode`, `pi`, `omp`) in `agy-bridge usage`.
- **Wave 13 Google AI Ultra Pilot Multi-Host Ecosystem (`plugins/opencode-agy-bridge/`, `plugins/pi-agy-bridge/`, `dx_ops.py`, `install.sh`, `install.ps1`, `docs/ONE_CLICK_DEPLOY.md`)**:
  - Upgraded the OpenCode V2 native server plugin (`plugins/opencode-agy-bridge/`) with `<2ms` Sidecar `by_sha` pre-warmed digest reuse, live `guard.json` sync (`mode=off`, `output_discipline_guard`, `16 KiB` read floor), and zero-config native `agy_bridge_offload` + `agy_bridge_status` Code Mode tools via `ctx.tool.transform` (zero edits to `opencode.json`).
  - Added zero-dependency native Pi & omp (`oh-my-pi`) TypeScript/ESM extension (`plugins/pi-agy-bridge/`) supporting `before_agent_start`, `tool_result` Sidecar digest hit & compaction, and pure JSON Schema `agy_bridge_offload` + `agy_bridge_status` tools (`pi.registerTool`).
  - Expanded `dx_ops.py` / `install.sh` / `install.ps1` auto-detection, `--hosts ultra|all|auto`, `agy-bridge doctor`, and clean `--uninstall` to cover **all 7 Google AI Ultra pilot coding agents** (`opencode`, `pi`, `omp`, `amp` MCP+skill, `hermes` YAML MCP+skill, `openclaw` skill, `fx` skill) alongside `agy` and `claude`.
- **Wave 12 One-Click Multi-Host Deployment (`install.sh`, `install.ps1`, `dx_ops.py`, `guard_ops.py`, `docs/ONE_CLICK_DEPLOY.md`)**:
  - Upgraded `install.sh` and `install.ps1` to support true remote one-line bootstrap (`curl -fsSL .../install.sh | bash` and `irm .../install.ps1 | iex`), added `--mode hybrid` + Wave 10/11 production defaults (`--wave11-defaults`), `--hosts auto|all|agy,opencode,claude` auto-detection and idempotent wiring (AGY + OpenCode V2 symlink/copy fallback + Claude Code `settings.json` hook merge with `.bak` and clean `--uninstall`), default-ON cross-platform background autostart (Linux `systemd --user` + macOS `launchd` plists under `deploy/launchd/`, opt-out via `--no-autostart`), and `multi_host` check in `agy-bridge doctor`.
- **Wave 11 AST Navigation, Structured Handoff, Local 4B Triage, Output Discipline & OpenCode V2 Plugin (`agy_guard.py`, `brain_handoff.py`, `pool_router.py`, `usage_report.py`, `plugins/opencode-agy-bridge/`)**:
  - Delivered `W11-1` `build_symbol_line_range_index` inside `[Digest View]` + per-file `recent_edited_files` passthrough, `W11-2` deterministic `build_structured_handoff_template` & `recommend_adaptive_handoff_cap`, `W11-3` GTX 1080 Ti `:11435` `local_4b_triage_only` + Web circuit-breaker outage fallback (live measured `0.75-1.72s`, `59.9 tok/s`), `W11-4` `output_discipline_guard` + `output_discipline_audit`, and `W11-5` OpenCode V2 native `Plugin.define` / `ctx.tool.hook("execute.after")` compactor plugin.
- **Wave 10 Red-Blue Consensus Upgrade Plan (`docs/WAVE10_RED_BLUE_UPGRADE_PLAN.md`)**:
  - Recorded the 2-round Blue (`Gemini 4 Neon xhigh`) x Red (`Kiro Claude Opus 5.5`) adversarial review over the `5.19h` Wave 9.8 production window (`$204.14`, `U 42.7% / C 30.8% / O 26.5%`), W10-0 empirical denominator probes (`45-60s` cache cliff, `76.74%` `medium -> xhigh` thinking-switch miss, `46.0%` deny-to-shell bypass vs `4.8%` bridge follow), Stop-Doing guardrails, and the Wave 10/11 CPT-centered roadmap (`W10-0..W10-9`, `W11-1..W11-5`).
- **Wave 6 Parallel Worktree Collaboration & Sidecar Worktree Guard (`collab_sessions.py`, `bin/agy-bridge`, `fast_cli.py`, `bridge.py`, `swarm_sidecar.py`, `pyproject.toml`)**:
  - Wired lazy zero-`bridge.py`-import CLI dispatch for `agy-bridge collab {start,report,finish,list,render,wt}` in `bin/agy-bridge`, `fast_cli.py` (exit-2 on missing module), and `bridge.py`, and registered `collab_sessions` in `pyproject.toml` (`version = "3.2.0"`, `dependencies = []`).
  - Documented Wave 6 pure-stdlib SQLite WAL `ACTIVE_SESSIONS.md` + `.worktrees/<task>` manager with MIT attribution to `mingzi206-gh/GemBridge` v0.8.0.
  - Added pre-dispatch `os.path.isdir` guard for queued `p1_audit` items in `swarm_sidecar.py` to drop/skip deleted worktrees cleanly and increment `counts["skipped"]`.
- **Wave 5.1 Zero-LLM Log Compactor, Gentler Sidecar Pacing, Worktree Interop & Patch Verify (`log_compactor.py`, `swarm_sidecar.py`, `patch_applier.py`, `bridge.py`, `analytics.py`, `autopilot.py`, `usage_report.py`, `pyproject.toml`)**:
  - Added deterministic zero-LLM framework-aware `log_compactor.py` (adapted from MIT-licensed `mingzi206-gh/GemBridge` v0.8.0) cutting noisy Web `p1_log` traffic and registered `log_compactor` in `pyproject.toml`.
  - Tuned Web Swarm Sidecar pacing to gentler limits (`25s` P1 / `30s` P2, `180s` per-conv Web log cooldown, `<=10 KiB` inline audit diff cap) and added `.worktrees/` + `ACTIVE_SESSIONS.md` worktree interoperability.
  - Wired `patch-apply --verify` (`--verify-timeout`, `--no-rollback`, `--no-compact-verify`) in `bridge.py` for atomic post-apply verification & rollback-on-fail.
  - Propagated `source` through `autopilot.py` (`AGY_BRIDGE_SOURCE`) and `bridge.py` into `analytics.record_event` / `offload_events.jsonl` and `record_bridge_run_event`, and updated `usage_report.py` to report `Swarm Sidecar` `by_source` plus `state.json` counts (`p1_audit`, `p1_log`, `p1_log_offline`, `p2_digest`) with zero warm-cache regression.
- **Wave 5 Out-of-Band Swarm Sidecar & Systemd Service (`swarm_sidecar.py`, `bin/agy-bridge`, `fast_cli.py`, `bridge.py`, `usage_report.py`, `deploy/agy-bridge-sidecar.service`)**:
  - Added `agy-bridge sidecar {start,stop,status,once}` fast-path CLI dispatch, `pyproject.toml` module registration, `usage_report` sidecar status + source attribution (`swarm_sidecar_audit`, `swarm_sidecar_log`, `swarm_sidecar_digest`, `caller_kind="swarm_sidecar"`), and `Swarm Sidecar` summary line under `3d. Utilization & Swarm Adoption`.
  - Implemented 3 opportunistic producers: **P1** Active Worktree Incremental Diff Blind-Audit (`>=60` lines or new `HEAD`, archived to `00_STATE/swarm_sidecar/audits/`, surfaced once per session in `agy_guard` `PreInvocation`), **P1** Worker Failed-Command Log Compression (`>4 KiB` read-only tail of `transcript.jsonl` + step `output.txt`, routed Local `<=4500c` / Web `4 Hydrogen` `>4500c`), and **P2** Idle-Only Hot-File Rolling Digest Pre-Warming (`>=2` reads of `>250L` files when `free_slots >= 2 & P0 == 0 & P1 == 0`).
  - Added fail-closed Anti-Rate-Limit Governor splitting `web_allowed` vs `local_allowed`, pausing globally on `mode=off`/`autopilot=false`/`sidecar_enabled=false`, pausing Web on Chrome unreachable/`legacy_lock_held`/`free_slots < 2`/account cooldowns, enforcing `>=8s` P1 & `>=20s` P2 pacing, forcing `reuse_existing=True` + `no_launch=True`, stripping `AGY_BRIDGE_COLD`, and using `4 Hydrogen / High` (0 heavy slots).
  - Added portable systemd `--user` unit template `deploy/agy-bridge-sidecar.service` (`%h/.local/bin/agy-bridge sidecar start --foreground --interval 5`, `AGY_BRIDGE_NO_LAUNCH=1`).
- **Wave 4 Worktree-Safe M2 Pre-Digest, Dynamic Slot Borrow & Code-First Stop Blind-Audit (`agy_guard.py`)**:
  - Resolved `/tmp/*-wt-*` worktree paths sharing `git_common_dir` and mentioned repo dirs in `_build_swarm_m2_footer` (`<80ms` p95) while rejecting unrelated paths and secrets.
  - Added token-threshold M2 routing (`<=1800`-tok files to Local `:11435` when healthy, `>1800`-tok to Web `4 Hydrogen / High`), dynamic P0-preserving slot borrow (`min(3, free_slots - 1)` when `heavy_busy == 0`, preserving `>=1` P0 slot), and locked `m2_inflight.json` `(rel, sha)` deduplication.
  - Upgraded post-commit `stop_blind_audit` to rank source/test files ahead of docs (`README`/`CHANGELOG`), guarantee real `git diff HEAD~1 HEAD` inclusion (or emit `stop_blind_audit_skipped` on empty diff), and avoid `rem2` starvation.
- **Wave 3 Two-Lane Model Routing & Elastic Fast-Lane Allocation (`autopilot.py`, `pool_router.py`, `bridge.py`)**:
  - Routed Heavy Lane (`4 Neon` / `XHigh`, `360s`–`900s`, `max_heavy_tabs = 2` per account) for `architecture`, `blind-audit` (`>=400L`), `repo_planning`, `--files`/`--diff`, and multi-file deep analysis, while dedicating Fast Lane (`4 Hydrogen` / `High`, `240s`, `2` reserved / up to `4` elastic slots) to `digest`, `read-digest`, `log-compress` (`4501..16000` chars or local overflow), M2 `hot_file_predigest` (`>8 KiB`), `<400L` `stop_blind_audit`, lightweight non-`repo_planning` `research` pre-dispatch, and fallback (`4 Carbon` retired from automatic defaults/cascades).
- **Local `:11435` Context Overflow Guard & Transparent Failover (`pool_router.py`, `bridge.py`)**:
  - Added `DEFAULT_LOCAL_SMALL_FILE_MAX_BYTES = 8192`, conservative `1800`-token input pre-check for `n_ctx=4096`, and `BridgeContextOverflowError` transparent `--mode auto` failover to Web `4 Hydrogen / High` without marking `:11435` unhealthy.
- **Guard Wave 3 Upgrades (`plugins/agy-gemini-bridge/hooks.json`, `plugins/agy-gemini-bridge/scripts/agy_guard.py`)**:
  - Expanded `PostToolUse` matcher to cover `mcp_agy-fast_fast_run_checks` / `fast_run_checks` with `log_compress` routing (`<=4500` chars local / `4501..16000` Web `4 Hydrogen`).
  - Added post-commit `stop_blind_audit` (`<=900s` fresh-commit fallback, `>=50L`, secret-filtered diff scoping, `<400L` -> `4 Hydrogen` / `>=400L` -> `4 Neon`), `PreInvocation` inline `<=1200`-char redacted completed-job excerpt surfacing, tightened per-file slice promotion (`180` lines or `>=3` slices), and M2 multi-file pre-digest + warm UDS CLI guidance.
- **Wall-Clock & Lane Occupancy KPIs (`analytics.py`, `usage_report.py`)**:
  - Added `Wall-Clock Occ.` (`1-tab`, `total-tabs`) and `Lane Occupancy` (`Heavy-Lane` vs `Fast-Lane`) metrics to `bridge-usage` alongside legacy JSON keys.
- **Composer-Scoped DOM SSOT & Zero-Playwright Regression Matrix (`gemini_dom_js.py`, `tests/test_gemini_dom_js.py`, `bridge_lint.py`)**:
  - Centralized clean-room composer-scoped Send/Stop selectors (`resolveComposerRoot` up to 10 hops excluding `bard-sidenav`/`mat-sidenav` drawers while avoiding page-wrapping `mat-sidenav-container`/`mat-sidenav-content`, `isButtonEnabled`, multilingual `POSITIVE_SEND_RE`, and `NEGATIVE_SEND_BTN_RE`) plus `check_no_unscoped_send_stop_selectors` in `bridge_lint.py`.
  - Added bounded `<= 4 MiB` `div[xapfileselectordropzone]` drag-drop and `ClipboardEvent('paste')` upload fallback strictly gated by `PROBE_UPLOAD_STATE_JS` chip settle (`AGY_ENABLE_DROPZONE_UPLOAD`), `isExplicitlyHidden` accessibility-mirror pruning, `O(1)` signature-only delta probes with scoped `MutationObserver` and line-anchored 8s code-fence stall latch, hybrid `WeakSet` + tail-fingerprint turn tracking, and `<1s` Node DOM tests.
- **Official AGY Analytics Alignment (`analytics.py`, `usage_report.py`, `mcp_server.py`)**:
  - Removed synthetic `4x` multiplier fields (`compounded_tokens_saved_est`, `reuse_multiplier`, `AGYSaved4x`) while keeping legacy JSONL readers backward-compatible; aligned `PRICING_RATES_PER_1M` (`hydrogen`, `carbon`, `neon`, `opus_5_5`, optional `usage_pricing.json` override) with `api_equiv_cost_usd` (`0.0` for `local-llm`), `avg_input_per_task`, and optional `official_agy_snapshot`.
- **Dynamic Unknown-Tool Hints & Pure-Python Log Compactor (`mcp_server.py`, `sanitizer.py`)**:
  - Added `difflib.get_close_matches` tool suggestions and valid `TOOL_DEFINITIONS` listing to MCP `-32602` `Unknown tool` responses.
  - Replaced `AGY_USE_RTK` subprocess invocation in `compact_tool_stdout` with deterministic pure-Python ANSI/progress stripping, JSON/JSONL/diff pass-through, and diagnostic failure-context retention.

### Changed
- **Single-Account Anti-Rate-Limit Safe Defaults & Multi-Account Scaling (`web_relay.py`, `pool_router.py`, `autopilot.py`, `_bridge_util.py`, `dx_ops.py`, `guard_ops.py`)**:
  - Tightened single-account defaults to `max_parallel_tabs = 4` (`1..8` initially, raised to `1..12` in Wave 7, `AGY_BRIDGE_MAX_PARALLEL_TABS`), `max_heavy_tabs = 2` (`1..max_parallel_tabs`, `AGY_BRIDGE_MAX_HEAVY_TABS`), `per_account_max_tabs = 4` (`1..12`), `per_account_max_heavy_tabs = 2`, `launch_pace_seconds = 3.0` (`0.0..10.0`, `AGY_BRIDGE_LAUNCH_PACE_SECONDS`), and `warm_tabs_max = 4` (`0..8` initially, raised to `0..12` in Wave 7, `AGY_BRIDGE_WARM_TABS_MAX`) to prefer warm-tab reuse and avoid `/sorry` / upstream rejections above ~4 concurrent tabs per account.
  - Scale horizontally to `6..12` parallel slots via `gemini_account_indices` / `gemini_account_urls` (`per_account_max_tabs = 4`, `per_account_max_heavy_tabs = 2` per account), or `6..10` single-account tabs with unified residential egress + warm-tab reuse + `launch_pace_seconds >= 3.0` (avoiding `AGY_BRIDGE_COLD=1` bursts).

### Fixed
- **HTTP 402 Billing Cooldown Isolation (`bridge.py`, `pool_router.py`)**:
  - Added pre-socket & pre-hop skip when HTTP API pool is in 402 cooldown while preserving primary `browser-harness` errors (`last_non_billing_exc`) so 402 cooldown never masks transport/timeout diagnostics.
- **Structured Failover Guard, Pool Reset, Carbon UI & Guard Pre-Dispatch (`bridge.py`, `pool_router.py`, `web_relay.py`, `upgrade_ops.py`, `agy_guard.py`, `autopilot.py`)**:
  - Guarded `_is_failover_eligible_error` against structured validation/caller faults (`ValueError`/`TypeError`/`KeyError`, `-32600..-32602`, `invalid params`/`unknown tool`) and restricted `429` matching to status-prefixed HTTP/rate-limit contexts so `429` numbers in logs do not trigger false account cooldowns.
  - Fixed single-account `consecutive_errors` / `cooldown_until_ts` reset on success, `4 Carbon` UI picker polling/retries, upload shadow-DOM/hook mounting with cascade wall-clock budget and `upgrade_ops.py` dynamic `server_version`, and semantic skip guards preventing false-positive zero-context pre-dispatch on session-referential and mutation prompts.
- **Wave 4 Worker, Watchdog, UDS Context & Hot-MCP Fixes (`agy_guard.py`, `autopilot.py`, `mcp_server.py`)**:
  - Fixed `_build_uds_ctx` ancestor PID resolution, `autopilot._reap_spawned_workers` `waitpid` vs `Popen.poll()` race, `_start_worker_watchdog` bounded non-blocking lock (`timeout_s=2.0`) before `os._exit(124)`, and `mcp_server` single-flight key `(thinking, mode, compact)` + env lookups inside `_scoped_ctx_env`.

## [3.2.0] - 2026-12-05

### Added
- **Wave 7 Quill Fast Paste, CDP Breaker Isolation & 12-Tab Ceiling (PR #30 `5dfede4`, PR #31 `e59c478`)**:
  - **O(1) Quill Editor Fast Paste & TrustedHTML-Safe Clear (`gemini_dom_js.py`, `web_relay.py`)**: Replaced slow `execCommand("insertText")` / `execCommand("delete")` (which froze Chrome's shared `gemini.google.com` renderer for `>30s` on multi-hundred-line inline prompts/diffs) with O(1) `.ql-editor` `<p>` `replaceChildren` + `InputEvent` insertion (`dom_text_fast`) and TrustedHTML-safe `<p><br></p>` DOM clear, plus single-`<p>` fallback avoiding `Input.insertText` on multiline/`>2048`-char payloads.
  - **Local CDP Timeout Isolation & Auth-Challenge Circuit Breaker (`web_relay.py`)**: Separated local daemon/CDP timeouts (`is_local_cdp_error`) from Google rate-limit circuit-breaker state while tightening `_RATE_LIMIT_RE` (`sorry/index|/sorry\b`, excluding incidental `bodyLen=429`) and ensuring real `WebRelayAuthError` `/sorry/index` and CAPTCHA challenges immediately halve `effective_max_tabs`. Also added `Page.setInterceptFileChooserDialog(enabled=True)`, extended `detached_hook`, preserved `captured_chat_url` on outer exceptions, guarded `mid_stop` & `_close_tab_now` tab-unmark, and made `_loopback_no_proxy_env` thread-safe (stripping proxy env vars + adding `::1`).
  - **Configurable Concurrency Ceiling `8 -> 12` (`_bridge_util.py`, `web_relay.py`, `autopilot.py`, `guard_ops.py`, `mcp_server.py`)**: Raised configurable upper bounds for `max_parallel_tabs`, `per_account_max_tabs`, and `warm_tabs_max` from `8` to `12` (`1..12` / `0..12`), while keeping safe single-account defaults at `4 / 2 / 3.0s / warm=4`.
- **Unified Stream Settling, 4-Tier DOM/SVG Extraction & Native Upload (`web_relay.py`, `relay_daemon.py`)**:
  - Consolidated `StreamSettleTracker` across CDP, `browser-harness`, and `WarmPoolDaemon` (`relay_daemon.py` imports directly from `web_relay.py`): `ack = (response_count > baseline_count) or stop_visible`, settling only when `not stop_visible`, `stable_hits >= 3`, and `stable_span_s >= 2.0`, normalizing `"Show thinking"` collapse/toggle state to avoid flicker resets or premature settles.
  - Established `EXTRACT_RESPONSE_MARKDOWN_JS` in `web_relay.py` as single source of truth with 4 extraction tiers: (1) `code-block pre code`, (2) inline `<svg viewBox>` serialized via `XMLSerializer` into fenced `svg` blocks, (3) `immersive-entry-chip` / `design-canvas` / `content-draft` card DOM extraction, and (4) text fallback with bare `"SVG"` / `"Code"` sentinel retry.
  - Added native Playwright `page.expect_file_chooser()` upload fallback in `_upload_playwright_attachments` with upload chip verification, plus offline `file://` DOM fixture tests (`tests/test_stream_settle.py`, `tests/test_dom_fixtures.py`).
- **Stdlib Log Compaction & Declarative Auto File Bundling (`sanitizer.py`, `bridge.py`)**:
  - Added `compact_tool_stdout(text, *, is_diff=False, max_bytes=8192)` leaving diffs (`is_diff=True`) and `<= 8192`-byte outputs untouched while compacting oversized non-diff CLI/log outputs to head, tail, and key failure lines (`FAILED|ERROR|Traceback|AssertionError|panic:`), with opt-in `AGY_USE_RTK=1` support.
  - Added passive declarative `AGY_NEED_FILES: [...]` extraction (`extract_need_files_marker`, `resolve_need_files_safe`) validated against repo root, `.agy-bridge-policy.toml`, secret exclusions, and size bounds behind opt-in `AGY_ENABLE_AUTO_FILE_BUNDLE=1` (max `1` follow-up hop).
- **Visual Artifact Guard, Long-Session Hint & Structural SSOT Lints (`agy_guard.py`, `bridge_lint.py`)**:
  - Added `_LazyRegex`-backed `detect_visual_artifact_intent(prompt)` routing diagram/SVG/architecture/illustration requests to `design-canvas`, plus compact `REMINDER_DRIFT_HINT` (`<= 180` chars) emitted on long sessions (`> 6` turns).
  - Added `single_extract_js_ssot` (banning duplicate `EXTRACT_RESPONSE_MARKDOWN_JS` in `relay_daemon.py`) and `mcp_tool_cap_yagni` (`<= 8` MCP tools, no `tool_lookup` meta-tool bloat) checks to `bridge_lint.py` alongside `3.2.0` lockstep.
- **Round 5 Packaging, Cross-Platform Utilities, Waterfill Quotas & Discovery (`_bridge_util.py`, `pool_router.py`, `autopilot.py`, `install.ps1`, `Dockerfile`, `server.json`, `smithery.yaml`, `glama.json`, `llms.txt`)**:
  - Extracted cross-platform file locking, safe `realpath`, non-interactive git, and deduplicated helper utilities into `_bridge_util.py`; wired `fast_cli.py` `gc` and complete `pyproject.toml` `py-modules`.
  - Added clean-room waterfill quota balancing, multi-job `bridge_jobs(action="wait", job_ids=[...])` support, Swarm worker CLI guidance in `plugins/agy-gemini-bridge/rules/AGENTS.md` within the `<= 1,800 B` budget, Windows PowerShell installer (`install.ps1`), `Dockerfile`, MCP discovery manifests (`server.json`, `smithery.yaml`, `glama.json`), `llms.txt`, and `test_v320_invariants.py` + `tests/test_r5_invariants.py` (`478` offline pytest cases).

### Fixed
- **Relay, Guard & Telemetry Root-Cause Hardening (`web_relay.py`, `pool_router.py`, `agy_guard.py`, `autopilot.py`, `analytics.py`, `bridge.py`, `usage_report.py`)**:
  - Added HTTP `402` billing cooldown circuit breaker (`billing_cooldown_402`), fast CDP probe avoiding duplicate TCP pre-probes after `discover_cdp_endpoint`, and `Runtime.evaluate` timeout resilience.
  - Enriched read-budget hard-deny messages with real tracked file paths for `bridge_run(files=...)`, expanded local-context pre-dispatch skip filters, and fixed telemetry scenario/model/local-llm classification, `reingest_saved_tokens_est` attribution, and `usage_report.py` count conservation.

### Changed
- **Version Lockstep (`3.2.0`)**:
  - Synchronized `3.2.0` across `bridge.py`, `autopilot.py`, `dx_ops.py`, `guard_ops.py`, `mcp_worker.py`, `network_profile.py`, `relay_daemon.py`, `plugins/agy-gemini-bridge/scripts/agy_guard.py`, `mcp_server.py`, `mcp_shim.py` (`118 <= 120` lines), `pyproject.toml`, `server.json`, `plugin.json`, rules, skills, `README.md`, `CHANGELOG.md`, and `assets/*.svg`.

## [3.1.0] - 2026-12-05

### Added
- **Poteto 4-Step Context Audit & Structural Enforcement (`bridge_lint.py`, `eval_context_ablation.py`, `bridge.py`)**:
  - Added `bridge_lint.py` (`agy-bridge lint [--json] [--skip-version-lockstep]`) mechanically enforcing 7 invariants: `prose_byte_budgets`, `mcp_shim_cap` (`<= 120` lines, valid AST, zero heavy imports), `public_repo_hygiene` (`CJK_HITS=0`, `EMOJI_HITS=0`, `HOST_HITS=0`), `fast_import_hygiene`, `plugin_schema_integrity`, `airgap_policy_contract`, and `version_lockstep`.
  - Added `eval_context_ablation.py` (`agy-bridge eval-context`) implementing `inventory_agent_text()`, `audit_transcript_leaks()`, and `run_blinded_ablation()` with pre-registered prune threshold, randomized blind IDs, stripped identifiers, and Markdown/JSON scorecards.
- **Hot-Path Performance (`analytics.py`, `fast_cli.py`, `agy_guard.py`)**:
  - Incremental rotation-safe funnel caching (`.guard_funnel_cache.v1.json`) keyed by `(st_ino, st_size, st_mtime_ns, offset)`, lightweight `fast_cli.py` subcommand dispatch without importing `bridge.py`, and `_LazyRegex` + early-exit fast-path in `agy_guard.py`.
- **Edge-Case & Diet Hardening (`web_relay.py`, `relay_daemon.py`, `mcp_shim.py`, `mcp_worker.py`, `upgrade_ops.py`, `network_profile.py`, `patch_applier.py`, `patch_factory.py`)**:
  - `35.0s` Gemini readiness with one-time reload recovery & structured DOM diagnostics, `<= 103`-byte macOS `AF_UNIX` `safe_uds_sock_path` with `0o600` socket perms, exact `Content-Length` pipe reads in `mcp_shim.py`, UTF-16 surrogate unit counting, CRLF/BOM preservation, symlink-parent containment, `task_id` validation, and `try/finally` worktree cleanup.

### Changed
- **>= 60% Agent-Facing Prose Pruning**:
  - Pruned `plugins/agy-gemini-bridge/rules/AGENTS.md` (`5,202 B -> <= 1,500 B`), `skills/agy-gemini-bridge/SKILL.md` (`11,203 B -> <= 3,200 B`), `plugins/agy-gemini-bridge/skills/bridge/SKILL.md` (`3,735 B -> <= 1,600 B`), `skills/agy-gemini-bridge/references/MANUAL.md` (`37,126 B -> <= 13,500 B`), and `WEB_GEMINI_SETUP_AND_PLAYBOOK.md` (`33,344 B -> <= 11,500 B`, translated to English-only).
- **Version Lockstep & Visual Documentation (`3.1.0`)**:
  - Synchronized `3.1.0` across `bridge.py`, `autopilot.py`, `pool_router.py`, `prompt_presets.py`, `plugins/agy-gemini-bridge/plugin.json`, rules, skills, `README.md`, `CHANGELOG.md`, and `assets/*.svg`.
  - Added 3 vector SVG architecture, benchmark, and value-pillar diagrams (`assets/hot_mcp_and_patch_factory.svg`, `assets/v310_performance_benchmarks.svg`, `assets/why_agy_bridge_advantages.svg`) and synced `README.md`, `MANUAL.md`, and `WEB_GEMINI_SETUP_AND_PLAYBOOK.md` with standalone `v3.1.0` absolute benchmarks.

## [3.0.0] - 2026-12-05

### Added
- **Zero-Restart Hot-MCP & XDG/Symlink Deploy (`mcp_shim.py`, `mcp_worker.py`, `upgrade_ops.py`, `pyproject.toml`, `install.sh`, `dx_ops.py`)**:
  - Introduced frozen `<= 120`-line `mcp_shim.py` managing `stdio` MCP handshakes across per-epoch Unix domain sockets (`epoch_<id>.sock`), `notifications/tools/list_changed` epoch-flip notifications, `notifications/cancelled` forwarding, and fail-closed EOF fuses (`SAFE_RETRY_TOOLS` single retry with `flock` stampede protection; `-32098` immediate failure on mutating calls).
  - Added multi-threaded per-epoch `mcp_worker.py` with `SchemaCompatAdapter` (N-1 backward argument compatibility) and `DrainController` (`SIGUSR1` graceful in-flight drain before socket unlink).
  - Added XDG directory separation (`XDG_CONFIG_HOME`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR`), symlink SSOT installation (`./install.sh --symlink`), PEP 621 `pyproject.toml` packaging, and `agy-bridge upgrade [--dry-run] [--skip-pull] [--json]` with `py_compile` + smoke pre-gate and automatic `PREV_HEAD` rollback on failure.
- **Transport Hardening (`network_profile.py`, `web_relay.py`, `relay_daemon.py`)**:
  - Unified proxy routing (`AGY_BRIDGE_PROXY_PROFILE`, `AGY_BRIDGE_GEMINI_PROXY`, `AGY_BRIDGE_GITHUB_PROXY`, `HTTPS_PROXY`/`HTTP_PROXY`/`ALL_PROXY`) across Chromium launch args and reachability probes while always enforcing `--disable-quic`.
  - Added isolated page-context `ClipboardEvent('paste')` injection up to `85,000` UTF-16 chars / `96 KiB` UTF-8 (`INLINE_PASTE_MAX_UTF16_CHARS`, `INLINE_PASTE_MAX_UTF8_BYTES`) with `16 KB` chunked `Input.insertText` fallback, fail-closed `AGY_EOF` canary verification, single-`.txt` bundle aggregation (`<= 350 KiB`), and `12.0s` upload stall fallback.
- **Dual-End Git Co-Maintenance & Parallel Patch Factory (`patch_applier.py`, `patch_factory.py`, `github_mcp.py`, `prompt_presets.py`, `bridge.py`)**:
  - Added `AGY_PATCH_V1` zero-escape anchored patch parser/applier (`agy-bridge patch-apply`) with strict path containment, anti-lazy-elision gate (`LAZY_ELISION_REJECTED`), and 3-tier deterministic apply (exact substring -> AST symbol-scoped whitespace-normalized -> `git show` + `git merge-file -p` 3-way fallback).
  - Added `PatchFactoryOrchestrator` (`agy-bridge factory --spec ...`) enforcing `.agy-bridge-policy.toml` security tiers (hard-blocking private corporate / RFC1918 / `airgap` remotes), 6 quantitative routing gates, compact AST interface stubs (`<= 90 KB`), isolated detached worktree compile-repair loops, Octopus pre-merge batch validation into `refs/bridge/verified/<task_id>`, and `agy-bridge land <task_ids...>`.
  - Added `"wish-patch"` Poteto-Mode preset in `prompt_presets.py` and `--preset wish-patch` / `_FALLBACK_PRESETS` / CLI subcommands (`upgrade`, `patch-apply`, `factory`, `land`) in `bridge.py`.
- **Version Lockstep (`3.0.0`)**:
  - Synchronized version constants and documentation across `bridge.py`, `autopilot.py`, `mcp_server.py`, `relay_daemon.py`, `guard_ops.py`, `dx_ops.py`, `agy_guard.py`, `pool_router.py`, `prompt_presets.py`, `plugins/agy-gemini-bridge/plugin.json`, rules, skills, `README.md`, and `CHANGELOG.md`.

## [2.11.0] - 2026-12-05

### Added
- **Multi-Pool Gemini Router (`pool_router.py`, `web_relay.py`, `bridge.py`)**:
  - Unified pure-stdlib router dispatching across three execution pools without eager heavy imports (`<5ms`): **Local `:11435`** OpenAI-compatible sentinel, **Web Gemini multi-account pool**, and **opt-in HTTP API pool** (`api_pool_enabled`, `api_pool_base_url`, `api_pool_key_env`, `api_pool_key_env_fallbacks`: `AGY_GEMINI_API_KEY` -> `GEMINI_API_KEY` -> `GOOGLE_API_KEY`, `api_pool_model`), plus a cross-session TTL response cache (`response_cache_ttl_s=900`, bypass via `--no-cache` or `bridge_run(no_cache=True)`).
  - **Local `:11435` Zero-Cloud-Token Fast-Path**: Enabled by default (`local_llm_auto=true`, `local_llm_max_chars=6000`, `local_llm_short_qa_max_chars=2500`, `local_llm_health_ttl_s=30`) with TTL-cached health probes for lightweight `everyday`, `summarize`, `translate`, `commit-msg`, `boilerplate`, `read-digest`, and `wish-compress` prompts when no attachments are present.
  - **Web Gemini Multi-Account `/u/{i}/app` Rotation, Intra-Pool & Model Cascade Failover**: Rotates across configured `gemini_account_indices` / `gemini_account_urls` with `fcntl.flock`-safe per-account leases, crash-safe dead-PID/TTL lease reaping, per-`(account, model)` rate-limit cooldowns, automatic intra-pool `browser-harness -> cdp -> http-api` failover on daemon startup errors, and `build_model_cascade` across accounts and model tiers (`4 Neon` -> `4 Carbon` -> `4 Hydrogen` -> `Pro` -> `Thinking` -> `Fast` -> optional HTTP API / local fallback).
  - **Pool Readiness Inspection**: Added `agy-bridge pools` CLI subcommand, `bridge_autopilot(action="pools")` MCP action, and `local_llm_11435` / account checks in `agy-bridge doctor`.
- **Poteto-Mode (`@poteto`) Wish-Driven Prompt Harness & Re-Ingestion Compaction (`prompt_presets.py`, `bridge.py`, `autopilot.py`, `mcp_server.py`)**:
  - Added 5 Inverse-Pyramid wish-driven presets (`wish-plan`, `wish-audit`, `wish-implement`, `wish-debug`, `wish-compress`), exposed via `agy-bridge presets`, CLI `--preset` / `--compact` / `--no-compact`, and MCP `bridge_run(preset=..., compact=...)`.
  - Added a strict `~78`-token `OUTPUT CONTRACT (STRICT):` footer (skipped automatically for `design-canvas` unless an explicit preset is requested), code-fence-aware conversational filler stripping, and mechanical `file:line` + `VERIFY:` output linting.
  - Added **AGY Re-Ingestion Compaction** (`reingest_mode="structured_digest"`, `reingest_max_chars=6000`, `compact_output_default=true`): oversized results remain archived verbatim on disk while CLI stdout / MCP responses return a structured heading+head+tail digest with archive pointers unless `--full-stdout` or `include_full_text=true` is passed.
- **Smart `<48 KiB` Auto-Inline & Hybrid-Single-Bundle Attachments (`bridge.py`, `web_relay.py`, `relay_daemon.py`)**:
  - Raised `DEFAULT_INLINE_TRANSPORT_BYTES` to `49152` (`48 KiB`) and added `plan_bundle_attachments()` (`all-inline` when text attachments fit `<= 48 KiB` with zero browser upload, or `hybrid-single-bundle` inlining small files `<= 16 KiB` and merging larger text files into a single sanitized upload bundle). Added `upload_stall_fast_fail_s=12` fast-fail detection on stalled uploaders.
- **3-Tier `<2ms` PreInvocation Pre-Dispatch (`agy_guard.py`, `autopilot.py`)**:
  - Unlocked configurable `predispatch_tiers` (`["everyday", "research", "heavy_explicit"]`) using fast `<2ms` cached local-health checks (`local_llm_health.json`) to pre-dispatch self-contained everyday/research prompts (Local `:11435` or Web Gemini) and explicit existing-file heavy requests safely.
- **Multi-Pool & Poteto Telemetry (`analytics.py`, `usage_report.py`, `mcp_server.py`, `guard_ops.py`)**:
  - Tracked `pool`, `account_index`, `cascade_hops`, `preset`, and `reingest_saved_tokens_est` across offload events, MCP response headers, and `agy-bridge usage` / `analytics` reports.
- **Version Lockstep (`2.11.0`)**: Synchronized version constants and documentation across `bridge.py`, `autopilot.py`, `mcp_server.py`, `relay_daemon.py`, `guard_ops.py`, `dx_ops.py`, `agy_guard.py`, plugin manifests, rules, skills, SVG diagrams, `README.md`, and `CHANGELOG.md`.

## [2.10.1] - 2026-12-05

### Added
- **Adaptive Mid-Stream Generating Grace & Volume-Aware Timeouts (`web_relay.py`, `autopilot.py`, `mcp_server.py`)**:
  - Extended all three relay wait loops (Python Playwright, CDP JS, and Node Playwright `waitResponseEventDriven`) with adaptive mid-stream grace up to `min(360, max(120, timeout))` seconds (`AGY_BRIDGE_STREAM_GRACE_SECONDS`) whenever the stop button remains active and output keeps growing within a `60s` idle window, preventing premature mid-stream timeouts on active deep-thinking generations while preserving fast timeout failure on stalled runs and full `partial_md` capture.
  - Unified `is_heavy_model_request` / `is_heavy_request` across `web_relay.py`, `autopilot.py`, and `mcp_server.py` (covering `4 Neon`, `XHigh` thinking, and `4 Carbon` with `High`/`XHigh`), added file-size timeout compensation (`+60s` per `64 KiB` beyond `64 KiB`, capped at `900s`), and preserved `partial_chars` / `partial_path` / `partial_preview` on worker timeout records.
- **Expanded 90 MiB Funnel Capacity & Unified `.guard_funnel.lock` (`agy_guard.py`, `analytics.py`, `guard_ops.py`)**:
  - Raised `DEFAULT_FUNNEL_MAX_BYTES` to `15 MiB` (`15 * 1024 * 1024`) and expanded rotation retention to `5` archives (`.1`..`.5`, configurable via `AGY_GUARD_FUNNEL_MAX_ARCHIVES`, `6 x 15 MiB = 90 MiB` total capacity).
  - Unified `analytics.record_bridge_run_event` onto `telemetry/.guard_funnel.lock` with size-based rotation under lock, matching `agy_guard.py`.
- **Analytics Read-Path Speedup & Ops Contract Alignment (`analytics.py`, `guard_ops.py`, `bridge.py`)**:
  - Added fast PII pre-screening (`_needs_line_sanitize`) in `_read_guard_funnel_files` to bypass redundant per-line deep dict sanitization on clean lines, plus `cutoff_date_str` archive sampling to skip rotated archives strictly older than the requested window.
  - Added `"dispatch_action"` compatibility alias to `guard_test_prompt`, `.1..5` archive inspection in `_inspect_funnel_files`, non-fatal stray `*.bak*` telemetry warnings in `guard_status` / `guard_doctor`, and cache/backup directory exclusions during `bridge.py` project snapshot packing.
- **Version Lockstep (`2.10.1`)**: Synchronized version constants and documentation across `bridge.py`, `autopilot.py`, `mcp_server.py`, `relay_daemon.py`, `guard_ops.py`, `dx_ops.py`, `agy_guard.py`, plugin manifests, rules, skills, `README.md`, and `CHANGELOG.md`.

### Fixed
- **`hybrid` Readiness & Cross-Version Collection Attribution (`analytics.py`)**:
  - Counted `action="deny"` alongside `would_deny` in `_evaluate_guard_readiness` (`would_deny_decisions` and `signal_hits_gte_5`) so `hybrid`/`enforce` runs accurately advance readiness checks without altering `shadow`-mode metrics.
  - Fixed cross-version `bridge_collection_rate = 0.0` by recognizing matching `(workspace_hash, episode_id)` `stop_audit(result="collected")` and cross-version `bridge_collected` events for episodes started under the active `policy_version`.
- **Non-Error `jobs wait` While Running & Heavy-Slot / Sidecar Hardening (`autopilot.py`, `mcp_server.py`)**:
  - Updated `bridge_jobs(action="wait")` to return `isError=False` with `status="still_running"` when a background job is still queued or running past the wait slice, rather than reporting a spurious MCP error.
  - Fixed `get_browser_slot_pool_status` fallback missing `heavy_*.lock` metrics, upgraded legacy non-explicit `timeout_source` worker timeouts to current defaults, and cleaned up `.chat_url` / unheld `.lock` sidecars in `_prune_old_jobs()`.

## [2.10.0] - 2026-12-04

### Added
- **`hybrid` Guard Mode & Optional Attached-Chrome Pre-Dispatch (`agy_guard.py`, `guard_ops.py`, `autopilot.py`, `dx_ops.py`, `mcp_server.py`, `bridge.py`)**:
  - Added `mode="hybrid"` combining non-blocking `PreInvocation` prompt nudges with strict `PreToolUse` hard-blocking when cumulative read budgets exceed `3` large files or `2,000` lines / `100 KiB`.
  - Exposed `hybrid` in CLI (`agy-bridge guard mode hybrid`, `agy-bridge autopilot on --mode hybrid`), MCP (`bridge_autopilot(action="hybrid")`), and slash commands (`/bridge hybrid`).
  - Strengthened 2-step prompt nudge instructions for `repo_planning` and heavy audits, and added opt-in `existing_attached_bg_dispatch` (default `false`) with fast `probe_existing_chrome_ready()` readiness probing.
- **Smart Trigger Engine v2.10.0 (`agy_guard.py`)**:
  - Eliminated `everyday` -> `heavy` siphoning under session read pressure and tightened `local_multi_doc` to require `>= 2` distinct file references (zero false positives on weak checks or single-file edits).
  - Unlocked high-value `action + object`, engineering consultation, and dual-bonus deep follow-up recall.
  - Added pasted stacktrace / CI log detection (`PASTED_LOG_STACK_RE`), PR diff review signals, engineering test/script writing signals, and `0.5x` soft-budget tracking for large search/command outputs (`>= 8 KiB`).
- **Version Lockstep (`2.10.0`)**: Synchronized version constants and documentation across CLI (`bridge.py`), daemon (`relay_daemon.py`), guard (`agy_guard.py`), ops/MCP modules, plugin manifests, skills, `README.md`, and `CHANGELOG.md`.

### Fixed
- **Guard State Machine & Telemetry Hardening (`agy_guard.py`, `analytics.py`)**:
  - Fixed zombie `bridge_status="in_progress"` lock via `900s` TTL auto-expiry (`BRIDGE_IN_PROGRESS_TTL_SECONDS = 900`).
  - Removed false-negative `"Error:"` substring body scan in `_post_tool_succeeded` so valid reports containing `"Error:"` inside Markdown no longer fail collection checks.
  - Added `02_OUTBOX/*.result.md`, `bridge_jobs` (`status`/`collect`/`result`/`get`), and CLI `jobs wait|collect` collection recognition.
  - Added `background_in_flight` stop-audit classification in `agy_guard.py` and `analytics.py` (excluded from `pack_or_relay_uncollected` failure rate) and deduplicated repeated non-nudged `PreInvocation` telemetry events per episode.

## [2.9.1] - 2026-12-04

### Added
- **Smart 6-Slot Concurrency Scheduler (`web_relay.py`, `autopilot.py`, `guard_ops.py`, `dx_ops.py`)**:
  - Added a two-tier deadlock-free slot pool (`max_parallel_tabs=6`, clamped `1..8`, `AGY_BRIDGE_MAX_PARALLEL_TABS`; `max_heavy_tabs=4`, clamped `1..max_parallel_tabs`, `AGY_BRIDGE_MAX_HEAVY_TABS`) where heavy `4 Neon` / `XHigh` tasks acquire a heavy lane first and then a standard slot, immediately releasing the heavy fd if standard slots are busy.
  - Decoupled the background job queue up to `max_concurrent_bg_jobs=12` (clamped `1..16`).
  - Added a cross-process `1.5s` wall-clock launch pacer (`launch_pace_seconds=1.5`, clamped `0.0..10.0`, `AGY_BRIDGE_LAUNCH_PACE_SECONDS`) via `launch_pacer.lock` / `launch_pacer.json` with bounded jitter.
  - Added a lightweight adaptive step-down circuit breaker (`circuit_breaker.json`) that halves effective capacity down to `CIRCUIT_BREAKER_MIN_TABS=2` with a `30s` cooldown on HTTP `429` / challenge or `2` consecutive errors, and steps back up after `5` consecutive successes or `900s` decay.
  - Added live slot-pool telemetry (`parallel_tabs=6 (busy=X/6, heavy=Y/4)`) to `agy-bridge doctor` and `guard_ops.py`.
- **Version Lockstep (`2.9.1`)**: Synchronized version constants and documentation across CLI, plugin manifests, skills, `README.md`, and `CHANGELOG.md`.

### Changed
- **`360s` deep-thinking timeout (`autopilot.py`)**: Raised default execution timeout to `360s` for deep-thinking tiers (`4 Neon` / `High` or `XHigh`, `4 Carbon` / `High` or `XHigh`, and any `XHigh`), keeping `4 Hydrogen` / `High` at `240s` and `4 Carbon` / `Low` at `180s`.

### Fixed
- **Worker error `NameError` & `.chat_url` recovery (`autopilot.py`, `mcp_server.py`)**: Fixed `NameError` in `_mark_error` / `_mark_dead_pid` and surfaced `.chat_url` sidecars across wait, timeout, promotion, and error payloads.
- **Blind-audit FD cleanup & read-only probe purity (`web_relay.py`)**: Hardened `BaseException` file-descriptor cleanup in `_try_acquire_nb_lock` / `_acquire_pool_slot_nb` and kept `get_effective_parallel_tabs` / `get_browser_slot_pool_status` strictly read-only when `browser_slots/` does not yet exist.

## [2.9.0] - 2026-12-04

### Added
- **Multi-Tab Parallel Relay (`web_relay.py`, `bridge.py`, `mcp_server.py`, `analytics.py`)**:
  - Replaced `browser-harness` single-tab focus-stealing with explicit per-task CDP `session_id` targeting (`Target.createTarget(..., background=True)` + `Target.attachToTarget(..., flatten=True)` + `Emulation.setFocusEmulationEnabled` + `Page.setWebLifecycleState`), preserving `AGY_BRIDGE_LEGACY_SINGLE_TAB=1` as a fallback.
  - Introduced parallel slot locking (`00_STATE/browser_slots/slot_*.lock`) and a decoupled background job queue.
  - Isolated concurrent `run` / `fanout` project snapshots under `04_SNAPSHOTS/_tasks/<taskId>/<repo>/` (cleaned up in `finally:`) to prevent cross-task snapshot races.
  - Added `slot_id` and `queue_wait_ms` slot occupancy/wait telemetry across `analytics.py`, `autopilot.py`, and `mcp_server.py`.

## [2.8.0] - 2026-12-04

### Added
- **Stage-0 attribution, multi-session locking & 120s async promotion (`mcp_server.py`, `agy_guard.py`, `autopilot.py`, `dx_ops.py`, `conftest.py`)**:
  - Added automatic `trigger_id` (`agent:<first-8-of-ANTIGRAVITY_CONVERSATION_ID>`) and `decision_id` backfill in `mcp_server.py` so every offload is attributable in `guard_funnel.jsonl`.
  - Added `(agy_pid, starttime)` multi-session attribution (`session_map/<agy_pid>_<starttime>.json`) in `agy_guard.py` and `fcntl.flock` sidecar locking in `autopilot.py` / `agy_guard.py`.
  - Added `15s` busy-slot fast-fail pre-check (`AGY_BRIDGE_LOCK_FAST_FAIL_S=15`), `120s` automatic async promotion (`AGY_BRIDGE_MCP_SYNC_BUDGET_S=120`, `AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE=1`), early `.chat_url` sidecar persistence (`AGY_BRIDGE_CHAT_URL_FILE`), and `agy-bridge doctor` `Stale MCP Processes` detection.
  - Added `conftest.py` (`AGY_BRIDGE_DEFAULT_TELEMETRY_DIR`) so pytest suites never write to production telemetry paths.

### Documented
- **Agent-initiated offload path (`README.md`)**: Documented the three coexisting initiators (`user-explicit` / `agent-rule` / `guard-auto`) triggered via always-on workspace/agent rules and the shared atomic dispatch ledger (`session_id + task_fingerprint + context_hash`) that prevents duplicate runs.

### Fixed
- **`_effective_synthetic()` process-env pollution (`bridge.py`)**: Made `_effective_synthetic()` side-effect free so synthetic-flagged requests never contaminate later real offloads in long-lived MCP processes.
- **Background-job lost-update race (`autopilot.py`)**: Re-read the freshest job record under lock and only attach `pid` after `Popen`, preventing terminal-state regression and `wait_job` hangs.
- **Sync-queue crash loss (`bridge.py`)**: Upgraded `_flush_sync_queue()` to a WAL claim (atomic rename to inflight, per-line ack with `fsync`, and crash recovery) with at-least-once semantics.

### Notes
- Telemetry JSONL schema, CLI subcommands, MCP tool schemas, and job JSON format remain backward compatible across `v2.8.0`–`v2.9.1`.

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
