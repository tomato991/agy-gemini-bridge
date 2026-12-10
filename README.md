# agy-gemini-bridge

[![Release](https://img.shields.io/badge/release-v3.2.0-blue.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB.svg)](https://www.python.org/)
[![Platform: Linux | macOS | Windows](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey.svg)](#reference)
[![Tests: 478 Offline](https://img.shields.io/badge/tests-478%20offline-brightgreen.svg)](#reference)

Offload heavy repository reading, multi-document planning, blind code audits, deep research, and everyday technical reasoning from **Antigravity (AGY) CLI/IDE** (or terminal coding agents) to **Web Gemini** in your existing Chrome session — or an optional local sentinel on `127.0.0.1:11435` (zero cloud tokens) — and return only a condensed Markdown report (`~14 KB` digest in `~200 KB` core-module self-audits) so your coding agent stays fast and lean.

[Advantages](#why-agy-gemini-bridge-and-measured-impact) · [Quickstart](#60-second-quickstart) · [Architecture](#system-architecture) · [Hot-MCP & Patch Factory](#zero-restart-hot-mcp-and-dual-end-git-patch-factory) · [Hybrid Guard](#smart-trigger-engine-and-hybrid-guard) · [Routing](#3-tier-model-routing-and-quota-offload) · [Reference](#reference)

---

## Why agy-gemini-bridge and Measured Impact

![Why agy-gemini-bridge v3.2.0](assets/why_agy_bridge_advantages.svg)

Reading large files, exploring repositories, or running long RFC iterations inside an agent session inflates context to hundreds of thousands of tokens per turn. `agy-gemini-bridge` enforces **quota separation** across four engineering pillars:

1. **Zero-Restart Hot-MCP & Symlink SSOT**: A frozen `118`-line stdio shim (`mcp_shim.py`) holds `initialize` and `tools/list_changed` across upgrades while routing RPCs to a shared per-epoch UDS worker (`mcp_worker.py`, `SchemaCompatAdapter`, `SIGUSR1` `DrainController`, `0o600` UDS, macOS `<=103`-byte path fallback). `agy-bridge upgrade` runs a `py_compile` + `<1 ms` ping pre-gate (`0.87 ms` live on `main`) before flipping `active_epoch.json` (`51.35 ms` end-to-end) with `PREV_HEAD` rollback, achieving `29.45 ms` cold 4-RPC startup, `1.61 ms` warm UDS RPCs, and `141.4 MiB` total `VmRSS` across `10` concurrent sessions (`12.05 MiB` per shim + `20.93 MiB` shared worker).
2. **Hardened Web Transport & Single-Bundle Delivery**: `network_profile.py` enforces unified proxy routing and `--disable-quic`, injects isolated `ClipboardEvent('paste')` (`<=85k` UTF-16 / `96 KiB` UTF-8 exact surrogate counting) with `16 KB` chunked fallback and fail-closed `AGY_EOF` canary verification (`16.31s` live `4 Hydrogen` smoke), consolidates multi-file uploads into one `.txt` bundle (`<=350 KiB`, `0.65 ms` build for `5` files / `142,540 B`), and backs readiness with a `12.0s` stall fallback plus `35.0s` `_wait_ready` (`15s` soft-reload + DOM diagnostics).
3. **Dual-End Git Co-Maintenance (`AGY_PATCH_V1` Patch Factory)**: `patch_factory.py` (`676` LOC pure stdlib) enforces `.agy-bridge-policy.toml` private-remote hard-blocks (`*.wd.in`, RFC1918, `airgap`), 6 routing gates, `<=90 KB` AST interface stubs, isolated worktree compile-repair loops, and Octopus batch pre-merge verification before publishing `refs/bridge/verified/<id>` for `agy-bridge land`. `patch_applier.py` (`403` LOC pure stdlib) applies diffs in `0.31 ms` across 3 tiers (`Exact` -> `AST` -> `git merge-file`) with `LAZY_ELISION_REJECTED`, CRLF/BOM preservation, and symlink-parent containment.
4. **Ablation-Proven Context Diet & Sub-Millisecond Hot Paths**: Blinded 9-run (`3x3`) context ablation (`eval_context_ablation.py`) scored pruned domain docs `100.00 / 100` (`KEEP B_pruned_domain`) vs `67.18` (`A_full`, `87,053 B`) and `59.00` (`C_minimal_root`, `269 B`) within a `<= 1,800 B` resident `AGENTS.md` and `<= 3,500 B` `SKILL.md` budget enforced by `9` `bridge_lint.py` invariants (`single_extract_js_ssot`, `mcp_tool_cap_yagni` `<= 8` tools, zero CJK/Emoji/host paths, and `3.2.0` lockstep). Incremental funnel caching scans `8.59 MB` of logs in `0.53 ms` warm (`66.9 ms` CLI end-to-end), `fast_cli.py` dispatches `presets` in `37.92 ms`, and lazy `agy_guard.py` regexes cold-import in `25.49 ms` (`12.18 ms` cached).

### Wave 10 & Wave 11: Red-Blue Consensus CPT, Zero-Step Guard & OpenCode V2 Plugin (Unreleased)

- **Authoritative Plan & W10-0 Empirical Probes ([docs/WAVE10_RED_BLUE_UPGRADE_PLAN.md](docs/WAVE10_RED_BLUE_UPGRADE_PLAN.md))**: Converged via 2-round adversarial review (`Gemini 4 Neon` x `Kiro Claude Opus 5.5`) over `5.19h` / `76` live transcripts (`$204.14`: `U 42.7% / C 30.8% / O 26.5%`), proving the `45-60s` cache-miss cliff, `76.74%` mid-session `medium -> xhigh` thinking-switch miss rate, and `46.0%` hard-deny shell bypass rate. Shifts North Star to real `CPT` (`$/accepted task`) + `15%` holdout `eta_net`, delivering zero-step `PostToolUse overwriteResult` read-digest replacement with AST symbol-to-line-range navigation (`W10-7`/`W11-1`), `<=45s` sync offload cap + zero-context Swarm watcher (`W10-1`/`W10-4`), mid-session model/thinking switch guard (`W10-5`), `180K` adaptive boundary handoff + deterministic state templates (`W10-6`/`W11-2`), local `:11435` 4B triage/outage fallback (`W11-3`, GTX 1080 Ti `0.75-1.72s`), routine output discipline (`W11-4`), and the OpenCode V2 native server plugin (`W11-5`, [plugins/opencode-agy-bridge/](plugins/opencode-agy-bridge/README.md)).

### Wave 6: Parallel Worktree Collaboration & Session Board (Unreleased)

- **SQLite WAL Session Board & `.worktrees/<task>` Manager (`collab_sessions.py`, `agy-bridge collab`, `swarm_sidecar.py`)**: Pure stdlib (`dependencies = []`, adapted from MIT-licensed `mingzi206-gh/GemBridge` v0.8.0) SQLite WAL cross-agent registry (`00_STATE/collab_sessions.db`) rendering `ACTIVE_SESSIONS.md` (`## Active` table directly discovered by `swarm_sidecar`) and managing `.worktrees/<task>` (`create`/`list`/`diff`/`clean` with `.git/info/exclude` and protected-branch guards). `swarm_sidecar.py` also adds a pre-dispatch `os.path.isdir(project)` guard to cleanly drop/skip deleted worktrees before spawning jobs.

### Wave 4 & Wave 5: Continuous Web Swarm Co-Processor (Unreleased)

- **Wave 4 Worktree-Safe M2 Pre-Digest, Dynamic Borrow & Code-First Stop Blind-Audit (`agy_guard.py`, `autopilot.py`, `mcp_server.py`)**: `_build_swarm_m2_footer` now resolves sibling worktrees (`/tmp/*-wt-*` sharing `git_common_dir`) and mentioned repo dirs while rejecting unrelated paths/secrets; `_fire_and_forget_uds_digest` routes `<=1800`-tok files to Local `:11435` (when healthy) and `>1800`-tok files to Web `4 Hydrogen / High`, dynamically borrows up to `min(3, free_slots - 1)` slots when `heavy_busy == 0` (preserving `>=1` P0 slot), and deduplicates `(rel, sha)` via locked `m2_inflight.json`. Post-commit `stop_blind_audit` ranks source/test files ahead of docs, guarantees `git diff HEAD~1 HEAD` (or emits `stop_blind_audit_skipped` on empty diff), and avoids `rem2` starvation. Fixed `_build_uds_ctx` ancestor PID, `autopilot._reap_spawned_workers` `waitpid` vs `Popen.poll()` race, `_start_worker_watchdog` bounded `timeout_s=2.0` lock before `os._exit(124)`, and `mcp_server` single-flight key `(thinking, mode, compact)` + env lookups inside `_scoped_ctx_env`.
- **Wave 5 Out-of-Band Swarm Sidecar (`swarm_sidecar.py`, `agy-bridge sidecar`, `usage_report.py`, `deploy/agy-bridge-sidecar.service`)**: Runs continuously out-of-band with **P1** Active Worktree Incremental Diff Blind-Audit (`>=60` lines or new `HEAD`, archived under `00_STATE/swarm_sidecar/audits/`, surfaced once per session in `agy_guard` `PreInvocation`), **P1** Worker Failed-Command Log Compression (`>4 KiB` read-only tail of `transcript.jsonl` + step `output.txt`, routed Local `<=4500c` / Web `4 Hydrogen` `>4500c`), and **P2** Idle-Only Hot-File Rolling Digest Pre-Warming (`>=2` reads of `>250L` files when `free_slots >= 2 & P0 == 0 & P1 == 0`). A fail-closed Anti-Rate-Limit Governor splits `web_allowed` vs `local_allowed`, pauses globally on `mode=off`/`autopilot=false`/`sidecar_enabled=false`, pauses Web on Chrome unreachable/`legacy_lock_held`/`free_slots < 2`/account cooldowns, enforces `>=8s` P1 & `>=20s` P2 pacing, forces `reuse_existing=True` + `no_launch=True`, strips `AGY_BRIDGE_COLD`, and runs solely on `4 Hydrogen / High` (0 heavy slots). Manage via `agy-bridge sidecar {start,stop,status,once}` or install the user unit:
  `mkdir -p ~/.config/systemd/user && cp deploy/agy-bridge-sidecar.service ~/.config/systemd/user/ && systemctl --user daemon-reload && systemctl --user enable --now agy-bridge-sidecar.service`.
- **Wave 5.1 Zero-LLM Log Compaction, Gentler Sidecar Pacing & Atomic Verify (`log_compactor.py`, `swarm_sidecar.py`, `patch_applier.py`, `analytics.py`, `usage_report.py`)**: Added deterministic zero-LLM framework-aware `log_compactor.py` (adapted from MIT-licensed `mingzi206-gh/GemBridge` v0.8.0) cutting noisy Web `p1_log` traffic; tuned Web sidecar pacing (`25s` P1 / `30s` P2, `180s` per-conv Web log cooldown, `<=10 KiB` inline audit diff cap); added `.worktrees/` and `ACTIVE_SESSIONS.md` worktree interoperability; wired `patch-apply --verify` (`--verify-timeout`, `--no-rollback`, `--no-compact-verify`) for atomic post-apply verification & rollback-on-fail; and propagated `source` into `offload_events.jsonl` alongside `state.json` counts (`p1_audit`, `p1_log`, `p1_log_offline`, `p2_digest`) in `bridge-usage`.

### Wave 3 & Safe Single-Account Concurrency Updates (Unreleased)

- **Two-Lane Model Routing & Retired `4 Carbon` (`autopilot.py`, `pool_router.py`, `bridge.py`)**: Dedicated **Heavy Lane** (`4 Neon` / `XHigh`, `360s`–`900s`, up to `max_heavy_tabs=2` per account) handles `architecture`, `blind-audit` (`>=400L`), `repo_planning`, `--files`/`--diff`, and multi-file deep analysis. Dedicated **Fast Lane** (`4 Hydrogen` / `High`, `240s`, `2` reserved / up to `4` elastic slots) handles `digest`, `read-digest`, `log-compress` (`4501..16000` chars or local overflow), M2 `hot_file_predigest` (`>8 KiB`), `<400L` `stop_blind_audit`, lightweight non-`repo_planning` `research` pre-dispatch, and cascade fallback (`4 Carbon` retired from automatic defaults and cascades).
- **Single-Account Anti-Rate-Limit Safe Defaults & Multi-Account Scaling (`web_relay.py`, `pool_router.py`, `autopilot.py`, `_bridge_util.py`, `gemini_dom_js.py`)**: Keeps safe single-account defaults at `max_parallel_tabs = 4` (`1..12`), `max_heavy_tabs = 2` (`1..max_parallel_tabs`), `per_account_max_tabs = 4` (`1..12`), `per_account_max_heavy_tabs = 2`, `launch_pace_seconds = 3.0` (`0.0..10.0`), and `warm_tabs_max = 4` (`0..12`, preferring warm-tab reuse over cold `/app` loads). Scaling above 4 tabs per account (`6..10` tabs) requires a unified single-egress residential IP + warm-tab reuse + staggered pacing (`launch_pace_seconds >= 3.0s`, no `AGY_BRIDGE_COLD=1` bursts), and any `/sorry` or `429` automatically halves `effective_max_tabs` (or scale horizontally across accounts via `gemini_account_indices` / `gemini_account_urls`). Quill `.ql-editor` uses O(1) `<p>` `replaceChildren` fast paste (`dom_text_fast`) + TrustedHTML-safe `<p><br></p>` clear, while local CDP/daemon timeouts (`is_local_cdp_error`) stay isolated from `/sorry`/`429` circuit-breaker halving.
- **Local `:11435` Context Overflow Guard & HTTP 402 Isolation (`pool_router.py`, `bridge.py`)**: Added `DEFAULT_LOCAL_SMALL_FILE_MAX_BYTES = 8192`, conservative `1800`-token input pre-check for `n_ctx=4096`, and `BridgeContextOverflowError` transparent `--mode auto` failover to Web `4 Hydrogen / High` without marking `:11435` unhealthy. HTTP 402 billing cooldown skips `http-api` pre-socket and pre-hop while preserving primary `browser-harness` errors (`last_non_billing_exc`).
- **Guard Wave 3 & Wall-Clock / Lane Occupancy KPIs (`agy_guard.py`, `hooks.json`, `analytics.py`, `usage_report.py`)**: `PostToolUse` now covers `mcp_agy-fast_fast_run_checks` / `fast_run_checks` with `log_compress` routing (`<=4500` chars local / `4501..16000` Web `4 Hydrogen`); `Stop` adds `<=900s` fresh-commit fallback (`>=50L`, secret-filtered diff, `<400L` -> `4 Hydrogen` / `>=400L` -> `4 Neon`); `PreInvocation` surfaces `<=1200`-char redacted completed-job excerpts; per-file slice promotion tightens to `180` lines or `>=3` slices; M2 injects pre-digest maps + warm UDS CLI hints; `bridge-usage` adds `Wall-Clock Occ.` (`1-tab`, `total-tabs`) and `Lane Occupancy` (`Heavy-Lane` vs `Fast-Lane`) alongside legacy JSON keys.

### Recent Reliability & Official Telemetry Updates (Post-`v3.2.0` Unreleased)

- **Official AGY Analytics Alignment (`analytics.py`, `usage_report.py`, `mcp_server.py`)**: Removed the synthetic `4x` multiplier (`compounded_tokens_saved_est`, `AGYSaved4x`) across events, JSON/Markdown/X-thread/HTML/SVG reports, and CLI tables while staying 100% backward-compatible with legacy JSONL rows. Aligned `PRICING_RATES_PER_1M` (`hydrogen`, `carbon`, `neon`, `opus_5_5`, optional `usage_pricing.json` override), added `api_equiv_cost_usd` (`0.0` for `local-llm`), `avg_input_per_task`, and optional `official_agy_snapshot` integration.
- **Composer-Scoped DOM SSOT, Turn Identity & Streaming Hardening (`gemini_dom_js.py`, `web_relay.py`, `relay_daemon.py`)**: Centralized composer-scoped Send/Stop primitives (`gemini_dom_js.py`, avoiding sidebar `"More options ... Stop"` and `"Send feedback"` traps and `mat-sidenav-content` wrappers), added `<= 4 MiB` bounded dropzone + paste upload fallback gated by `PROBE_UPLOAD_STATE_JS`, `isExplicitlyHidden` accessibility-mirror pruning, `O(1)` signature-only delta probes + scoped `MutationObserver` + 8s line-anchored code-fence stall latch, hybrid `WeakSet` + tail-fingerprint turn tracking, and `<1s` zero-Playwright Node DOM tests (`tests/test_gemini_dom_js.py`).
- **Pool, Carbon UI, Guard, Compactor & Structured Failover Hardening (`bridge.py`, `pool_router.py`, `sanitizer.py`, `agy_guard.py`, `autopilot.py`)**: Fixed single-account `consecutive_errors` / `cooldown_until_ts` reset on success, hardened `4 Carbon` UI menu polling/retries, added structured `-32602` / `ValueError` failover guard with status-prefixed `429` matching, dynamic `Unknown tool` close-match hints in `mcp_server.py`, pure-Python deterministic log compaction in `compact_tool_stdout` (removing `AGY_USE_RTK`), and semantic pre-dispatch skip guards for session-referential and mutation prompts.

### What's New in v3.2.0: Unified Stream Settling, 4-Tier DOM/SVG Extraction & Guard Diet

- **Unified `StreamSettleTracker` & Thinking-Flicker Normalization (`web_relay.py`, `relay_daemon.py`)**: Shared across CDP, `browser-harness`, and `WarmPoolDaemon` (`relay_daemon.py` imports directly from `web_relay.py`). Sets `ack = (response_count > baseline_count) or stop_visible`, settles only when `not stop_visible`, `stable_hits >= 3`, and `stable_span_s >= 2.0`, and normalizes `"Show thinking"` collapse/toggle state so thinking-panel flicker triggers neither false resets nor premature settles.
- **4-Tier DOM/SVG Extraction SSOT & Native File Chooser Upload (`web_relay.py`)**: `EXTRACT_RESPONSE_MARKDOWN_JS` lives in `web_relay.py` as single source of truth (`single_extract_js_ssot`) with 4 tiers: `code-block pre code` -> inline `<svg viewBox>` serialized via `XMLSerializer` into fenced `svg` blocks -> `immersive-entry-chip` / `design-canvas` / `content-draft` card DOM extraction -> text fallback with bare `"SVG"` / `"Code"` sentinel retry. `_upload_playwright_attachments` adds native Playwright `page.expect_file_chooser()` upload fallback with upload chip verification.
- **Stdlib Log Compaction, Declarative `AGY_NEED_FILES`, Visual Artifact Routing & Lints (`sanitizer.py`, `bridge.py`, `agy_guard.py`, `bridge_lint.py`)**: `compact_tool_stdout(text, *, is_diff=False, max_bytes=8192)` leaves diffs (`is_diff=True`), valid JSON/JSONL, and `<= 8,192 B` payloads untouched while compacting oversized non-diff CLI logs via pure-Python ANSI/progress stripping and failure-context retention (`FAILED|ERROR|Traceback|AssertionError|panic:`). `extract_need_files_marker` / `resolve_need_files_safe` handle passive `AGY_NEED_FILES: [...]` requests under repo-root/`.agy-bridge-policy.toml`/secret/size validation gated by `AGY_ENABLE_AUTO_FILE_BUNDLE=1` (max `1` hop). `detect_visual_artifact_intent(prompt)` routes diagram/SVG/architecture/illustration requests to `design-canvas`, long sessions (`> 6` turns) emit `REMINDER_DRIFT_HINT` (`<= 180` chars), and `bridge_lint.py` enforces `single_extract_js_ssot`, `check_no_unscoped_send_stop_selectors`, and `mcp_tool_cap_yagni` (`<= 8` MCP tools).
- **Relay, Pool & 402 Circuit-Breaker Hardening (`web_relay.py`, `pool_router.py`, `relay_daemon.py`, `bridge.py`)**: Adds an automatic HTTP `402` billing cooldown circuit breaker (`billing_cooldown_402`) to prevent repeated failed API fallbacks, fast CDP pre-probing without duplicate TCP probes after `discover_cdp_endpoint`, `Runtime.evaluate` timeout resilience, and clean-room waterfill quota scheduling.
- **Guard, Swarm CLI & Telemetry Accuracy (`agy_guard.py`, `autopilot.py`, `analytics.py`, `usage_report.py`, `plugins/agy-gemini-bridge/rules/AGENTS.md`)**: Hard-deny read-budget blocks emit concrete `bridge_run(files=...)` templates populated with the session's actual read paths; pre-dispatch skips local telemetry/status/mutation queries more accurately; Swarm workers receive concise CLI offload instructions within the `<= 1,800 B` `AGENTS.md` budget; `bridge_jobs(action="wait", job_ids=[...])` supports multi-job waits in one round-trip; and telemetry fixes restore accurate scenario/model attribution plus `reingest_saved_tokens_est` accounting.
- **Cross-Platform Packaging, Shared Utilities & MCP Discovery (`_bridge_util.py`, `install.ps1`, `Dockerfile`, `server.json`, `smithery.yaml`, `glama.json`, `llms.txt`, `pyproject.toml`)**: Consolidates shared helpers and cross-platform file locking into `_bridge_util.py`, adds Windows PowerShell installer (`install.ps1`), container image (`Dockerfile`), MCP registry discovery manifests (`server.json`, `smithery.yaml`, `glama.json`, `llms.txt`), `fast_cli.py` `gc` support, and `478` offline tests (`test_v320_invariants.py`, `tests/test_r5_invariants.py`).

### Previous Release Highlights (`v3.1.0`): Measured Runtime, Context Budget & Hardening Specs

![v3.1.0 Absolute Latency, Memory and Footprint Profile](assets/v310_performance_benchmarks.svg)

- **Poteto 4-Step Context Audit & Structural Enforcement (`bridge_lint.py`, `eval_context_ablation.py`)**: Enforced strict byte budgets (`AGENTS.md <= 1,800 B`, `SKILL.md <= 3,500 B`, `bridge/SKILL.md <= 1,800 B`) scoring `100.00 / 100` in blinded ablation, backed by `agy-bridge lint` and `agy-bridge eval-context` (blinded 3-condition ablation & transcript leak audit).
- **Sub-Millisecond Hot Paths & Low-Latency CLI/Hook Startup (`analytics.py`, `fast_cli.py`, `agy_guard.py`)**: Incremental inode/size/mtime/offset funnel caching (`.guard_funnel_cache.v1.json`) with rotation safety (`0.53 ms` warm scan on `8.59 MB` logs; `609.34 ms` cold parse; `66.9 ms` `guard funnel --json` CLI), zero-heavy-import `fast_cli.py` dispatch (`37.92 ms` `presets`; `177.75 ms` `pools`; `443.01 ms` `lint`), and 45 lazy-compiled regexes (`_LazyRegex`) + early-exit fast-path in `agy_guard.py` (`25.49 ms` isolated cold import; `12.18 ms` cached; `0` eager prompt regexes).
- **Transport, Hot-MCP & Patch-Factory Edge-Case Hardening**: `35.0s` Gemini readiness with `15s` soft-reload recovery & DOM diagnostics, macOS `<=103`-byte `AF_UNIX` socket fallback with `0o600` perms, `_read_exact` `Content-Length` pipe reads + `_CTX_ENV` cache, exact UTF-16 surrogate counting, CRLF/BOM preservation, symlink-parent containment, `task_id` ref-injection validation, and `try/finally` worktree cleanup.

### Previous Release Highlights (`v3.0.0`): Zero-Restart Hot-MCP, Transport Hardening & Parallel Patch Factory

- **Zero-Restart Hot-MCP & XDG/Symlink Deploy (`mcp_shim.py`, `mcp_worker.py`, `upgrade_ops.py`)**: A frozen `<= 120`-LOC `mcp_shim.py` keeps the AGY `stdio` MCP handshake alive across worker upgrades over per-epoch Unix sockets (`epoch_<id>.sock`), enforces safe-read vs fail-closed mutating EOF fuses (`-32098`), emits `notifications/tools/list_changed` on epoch flips, and pairs with `./install.sh --symlink` + `agy-bridge upgrade [--dry-run] [--skip-pull]` (staged `py_compile`/smoke pre-gate with automatic `PREV_HEAD` rollback).
- **Transport Hardening (`network_profile.py`, `web_relay.py`, `relay_daemon.py`)**: Unifies Chromium and HTTPS reachability proxy routing while always enforcing `--disable-quic`, injects isolated page-context `ClipboardEvent('paste')` up to `85,000` UTF-16 chars / `96 KiB` UTF-8 with fail-closed `AGY_EOF` canary verification, and consolidates multi-file text uploads into a single `.txt` bundle with `12.0s` stall fallback.
- **Dual-End Git Co-Maintenance & Parallel Patch Factory (`patch_applier.py`, `patch_factory.py`, `prompt_presets.py`)**: Adds `--preset wish-patch` (`AGY_PATCH_V1` zero-escape anchored diffs banning lazy `# ... existing code` elisions), `agy-bridge patch-apply` (3-tier exact -> AST symbol -> `git merge-file` 3-way apply), `agy-bridge factory --spec ...` (`.agy-bridge-policy.toml` private-remote hard-block, 6 routing gates, isolated detached worktree compile-repair loop, and Octopus pre-merge gate into `refs/bridge/verified/<id>`), and `agy-bridge land <task_ids...>`.

### Previous Release Highlights (`v2.11.0`): Multi-Pool Mobilization & Poteto-Mode Presets

- **Multi-Pool Gemini Router (`pool_router.py`, `agy-bridge pools`)**: Automatically routes across **Local `:11435`** (`local_llm_auto: true`, zero cloud tokens via TTL-cached health probes for short `everyday`/`summarize`/`translate`/`wish-compress` prompts), **Web Gemini multi-account `/u/{i}/app` rotation** (`gemini_account_indices` / `gemini_account_urls` with `flock` + crash-safe PID/TTL lease reaping and per-`(account, model)` cooldowns), **intra-pool `browser-harness -> cdp -> http-api` + model cascade failover** (`4 Neon -> 4 Hydrogen -> Pro -> Thinking -> Fast`), an **opt-in HTTP API pool** (`AGY_GEMINI_API_KEY -> GEMINI_API_KEY -> GOOGLE_API_KEY` env fallback chain), and a **cross-session TTL response cache** (`response_cache_ttl_s: 900`, bypass with `--no-cache` or `no_cache=True`).
- **Poteto-Mode (`@poteto`) Wish-Driven Presets (`prompt_presets.py`, `agy-bridge presets`)**: Pass `--preset wish-plan|wish-audit|wish-implement|wish-debug|wish-compress` and `--compact` (or `bridge_run(preset=..., compact=...)`) to frame prompts in Inverse Pyramid form, append a `~78`-token `OUTPUT CONTRACT (STRICT):` footer, strip conversational filler outside code fences, and compact oversized outputs on AGY re-ingestion (`reingest_mode: "structured_digest"`, override with `--full-stdout` or `include_full_text=true`).
- **Smart `<48 KiB` Auto-Inline & 3-Tier `<2ms` Pre-Dispatch**: Payloads `<= 48 KiB` (`49152` bytes) inline directly with zero browser file upload (`all-inline`), while larger multi-file sets inline small files `<= 16 KiB` and merge remaining text into a single upload (`hybrid-single-bundle`). `PreInvocation` uses `<2ms` cached health reads across 3 configurable `predispatch_tiers` (`everyday`, `research`, `heavy_explicit`).

| Benchmark / Capability | Measured Value (`v3.1.0`) | Condition & Engineering Mechanism |
| :--- | ---: | :--- |
| Funnel Analytics Scan | **`0.53 ms`** warm / **`609.34 ms`** cold | `8.59 MB` synthetic log corpus (`66.9 ms` `guard funnel --json` CLI; `analytics.py` rotation-safe cache) |
| Fast CLI Dispatch | **`37.92 ms`** (`presets`) / **`177.75 ms`** (`pools`) | Zero-heavy-import `fast_cli.py` direct dispatch (`443.01 ms` `agy-bridge lint --json`) |
| Cold 4-RPC MCP Startup | **`29.45 ms`** | `initialize` + `notifications/initialized` + `tools/list` + `autopilot(status)` (`mcp_shim.py` -> `mcp_worker.py`) |
| Warm UDS MCP RPC Round-Trip | **`1.61 ms`** | Steady-state call over `0o600` per-epoch Unix domain socket (`mcp_worker.py`) |
| 10-Session Total MCP RSS (`VmRSS`) | **`141.4 MiB`** | `10 x 12.05 MiB` (`mcp_shim.py`) + `1 x 20.93 MiB` shared per-epoch `mcp_worker.py` |
| Zero-Restart Epoch Hot-Swap | **`51.35 ms`** (`0.87 ms` ping) | Live `agy-bridge upgrade --skip-pull --json` (`py_compile` + ping pre-gate + `SIGUSR1` drain) |
| Guard Hook Cold Import | **`25.49 ms`** (`12.18 ms` cached) | Isolated `PYTHONPYCACHEPREFIX` import (`0` eager regexes via `45` `_LazyRegex` rules; `32.28 ms` live probe) |
| Live Chrome Canary Relay | **`16.31s`** (`16.308s`) | `4 Hydrogen High` round-trip via `browser-harness`, `<=85k` UTF-16 isolated paste + `AGY_EOF` canary |
| Multi-File Text Bundle Build | **`0.65 ms`** (`1` `.txt` bundle) | `5` source files (`142,540 B` total) packed under `<=350 KiB` cap with `12.0s` stall fallback |
| Git Patch Apply & Factory Core | **`0.31 ms`** / **`403`** + **`676`** LOC | Pure stdlib 3-tier apply (`Exact -> AST -> 3-way`) + isolated worktree compile-repair (`<=90 KB` AST stubs) |
| Agent-Facing Context Footprint | **`1,483 B`** `AGENTS.md` / **`23,145 B`** total | `5` tracked instruction docs (`5,780 B` plugin context) enforced by `7` `bridge_lint.py` invariants |
| Blinded 9-Run Context Ablation | **`100.00 / 100`** (`B_pruned_domain`) | Objective rubric vs `67.18` (`A_full`, `87,053 B`) and `59.00` (`C_minimal_root`, `269 B`) (`eval-context`) |
| Isolated Pytest Regression Suite (`v3.2.0`) | **`478`** passed in **`59.00s`** | Clean isolated test run (`0` failed, `0` skipped, `9/9` `bridge_lint.py` invariants incl. Round 5 property & invariant tests) |
| Dogfooding Self-Audit Output | **`~14 KB`** digest (`~4K` tokens) | Condensed Markdown report returned after auditing `~200 KB` core modules externally (`~55K` AGY tokens saved) |
| 24-Prompt Smart Trigger Eval | **`100.0%`** recall / **`0.0%`** FP | Zero everyday-to-heavy misrouting on the `24`-prompt classification benchmark |

Run `agy-bridge usage --days 14` on your own workspace for locally measured telemetry.

---

## Zero-Restart Hot-MCP and Dual-End Git Patch Factory

![Zero-Restart Hot-MCP and Dual-End AGY_PATCH_V1 Factory](assets/hot_mcp_and_patch_factory.svg)

- **Zero-Restart Hot-MCP (`mcp_shim.py` -> `mcp_worker.py` -> `agy-bridge upgrade`)**: Every AGY session connects to a frozen `118`-line stdio shim (`mcp_shim.py`) with zero business imports. The shim holds `initialize` and `notifications/tools/list_changed`, reads `Content-Length` pipes atomically via `_read_exact`, forwards calls over `0o600` per-epoch Unix sockets (`<=103`-byte macOS safe), retries `SAFE_RETRY_TOOLS` once with `flock` stampede protection, and fails closed (`-32098`) on mutating EOFs. `agy-bridge upgrade` validates new code, spawns the new `EpochWorker`, flips `active_epoch.json`, and drains in-flight requests on the old worker via `SIGUSR1`.
- **Dual-End Git Co-Maintenance (`patch_factory.py` + `patch_applier.py`)**: Local AGY locks interfaces/contracts at `base_commit` and routes disjoint leaf work (`<=90 KB` AST stubs, `<=350` est. LOC, `<=4` files) to Web Gemini (`--preset wish-patch`), which emits `AGY_PATCH_V1` zero-escape anchored diffs. Locally, `patch_applier.py` applies patches deterministically across 3 tiers (`Exact` -> `AST symbol` -> `git merge-file` 3-way) with `LAZY_ELISION_REJECTED` and CRLF/BOM/symlink-parent protections inside detached worktrees, runs compile-repair loops + Octopus batch pre-merge verification, publishes `refs/bridge/verified/<id>`, and lands cleanly via `agy-bridge land`. `.agy-bridge-policy.toml` hard-blocks `*.wd.in`, RFC1918, and `airgap` repos from external sync.

---

## 60-Second Quickstart

**Prerequisites**: Python `3.8+` (pure stdlib core — zero third-party deps for CLI or local `:11435`), `git`, Linux / macOS / Windows, and Chrome `147+` with remote debugging enabled (or Playwright / Docker / optional `rclone` for Drive).

```bash
# Linux / macOS (true one-line install: auto-detects & wires AGY, Claude Code, and all 7 Google AI Ultra pilot agents: OpenCode, Pi, omp, Amp, Hermes, OpenClaw, fx)
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash

# Preview first, wire all 7 Google AI Ultra pilot hosts explicitly, or opt out of autostart:
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --dry-run
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --hosts ultra
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --no-autostart

# Smoke test
agy-bridge doctor
agy-bridge run "Explain this repo" --project .

# Windows (PowerShell one-liner)
irm https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.ps1 | iex
```

Full deployment options (`--hosts`, `--prefix`, `--uninstall`, rollback) live in [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md). If `~/.local/bin` is not on your `PATH`, `install.sh` prints the exact `export PATH=...` snippet to add.

**Chrome 147+ Setup**: Open `chrome://inspect/#remote-debugging`, enable remote debugging, check `agy-bridge browser status`, and if authorization is needed run `agy-bridge browser connect --wait-allow 60` and click **Allow** (or run `agy-bridge browser start` for an isolated `127.0.0.1:9222` profile). Persistent `browser_policy` in `guard.json` controls browser behavior:

| Policy | Behavior | Warm Daemon | Best For |
| :--- | :--- | :--- | :--- |
| **`existing-only`** | Reuses already-running Chrome (`browser-harness` / CDP) only; blocks isolated launches | Blocked | Chrome already open (`setup --browser-policy auto` picks this) |
| **`existing-first`** *(default)* | Prefers existing Chrome; `PreInvocation` stays nudge-only with zero background spawns | Off | Safe cross-machine default when Chrome may be closed |
| **`warm-pool`** *(optional)* | Pre-warmed `WarmPoolDaemon` UDS tabs (`~10-11s` persistent tab reuse; avoids `~12-65s` cold browser launches); auto-falls back to `browser-harness` | Opt-in | High-frequency unattended `/bridge on` workloads |

---

## System Architecture

![System Architecture](assets/architecture.svg)

- **Host Hooks & Native MCP**: 5 lifecycle hooks (`agy_guard.py`) + 4 eager MCP tools (`mcp_server.py`) + `/bridge` / `/bridge-usage` slash commands coexist with agent-initiated offloads (`>= 3` large files `>300` lines) over one atomic dispatch ledger (`session_id + task_fingerprint + context_hash`).
- **Core Stdlib Engine & 7-Folder Bus**: Pure Python `3.8+` engine (`bridge.py`, `pool_router.py`, `prompt_presets.py`, `web_relay.py`, `autopilot.py`, `agy_guard.py`, `sanitizer.py`, `dx_ops.py`, `guard_ops.py`, `analytics.py`) writing to `bridge_work` (`00_STATE/`..`06_GEM_SLOTS/`) with `fcntl.flock` locks and secret/path redaction.
- **Execution Channels & Multi-Pool Router (`--mode auto`)**: `pool_router.py` + `select_auto_mode()` resolve Local `:11435` (`local_llm_auto=true` for eligible short tasks, zero cloud tokens) -> Web Gemini multi-account `/u/{i}/app` via `browser-harness` / Playwright `cdp` / `ego-browser` (`WarmPoolDaemon`) with model cascade failover -> opt-in `http-api` -> `bundle` (offline export), failing closed when `--reuse-existing` or `--no-launch` is set.

<details>
<summary>Mermaid Architecture Source & 7-Folder Relay Bus</summary>

```mermaid
flowchart LR
    subgraph HOST["AGY CLI / IDE Host"]
        HOOKS["5 Lifecycle Hooks (agy_guard.py)"]
        MCP["4 Eager MCP Tools (mcp_server.py)"]
    end

    subgraph ENGINE["Core Python 3.8+ Engine (Stdlib Only)"]
        GUARD["Trigger Engine & Read Budget"]
        AUTO["Autopilot, Queue & 3-Tier Routing"]
        SAN["sanitizer.py (Redaction & Exclusions)"]
        ANA["analytics.py (Funnel & HTML Dashboard)"]
    end

    subgraph BUS["7-Folder Relay Bus (~/.local/share/agy-gemini-bridge/bridge_work)"]
        B0["00_STATE, 01_INBOX, 02_OUTBOX, 03_ARCHIVE, 04_SNAPSHOTS, 05_SCHEDULED, 06_GEM_SLOTS"]
    end

    subgraph CHAN["Execution Channels (--mode auto)"]
        CH1["1. browser-harness (4-Slot Two-Lane CDP session_id)"]
        CH2["2. Playwright CDP (DevToolsActivePort / :9222)"]
        CH3["3. ego-browser (WarmPoolDaemon UDS)"]
        CH4["4. Local 4B Sentinel (:11435 <= 10K chars)"]
        CH5["5. Offline Bundle / github-mcp / rclone Drive"]
    end

    HOOKS --> GUARD --> AUTO --> SAN --> B0 --> CHAN
    MCP --> AUTO
    AUTO --> ANA
```

Default bus root: `~/.local/share/agy-gemini-bridge/bridge_work` (override via `AGY_GEMINI_BRIDGE_ROOT` or `--bridge-root`).

| Folder / Transport | Contents & Purpose |
| :--- | :--- |
| `00_STATE/` | `PROTOCOL.md`, `LEASE.json`, `LEASES/<taskId>.json`, `MANIFEST.json`, `sync_queue.jsonl` (WAL-claimed), `.bridge.lock`, `browser_slots/` |
| `01_INBOX/` | `<taskId>.md` sanitized task briefs (read-only for Web Gemini) |
| `02_OUTBOX/` | `<taskId>.result.md` (atomic `.tmp` -> rename) or `<taskId>.partial.md`, plus `<taskId>_assets/` |
| `03_ARCHIVE/` | `<taskId>/<taskId>.result.md` archived by `collect` / `run` / `watch` |
| `04_SNAPSHOTS/` | `<repo>/` or `_tasks/<taskId>/<repo>/` (isolated parallel `run` / `fanout` snapshots) with `SNAPSHOT.md` & `LATEST_DIFF.patch` |
| `05_SCHEDULED/` | `SCHEDULED_TEMPLATES.md` for Web Gemini cloud Scheduled Actions |
| `06_GEM_SLOTS/` | 5 fixed-ID `.txt` slots synced in-place via `rclone copyto` for one-time Gem binding (`02..05` reset on `collect` & `unlock`) |
| Data-Plane Transports | `--transport inline` (`<= 48 KiB` `all-inline`), `hybrid-single-bundle` (`<= 16 KiB` small files inlined + single merged upload), `github-mcp` (`https://api.githubcopilot.com/mcp/` + `--writeback github` -> `agy-bridge github-pull`) |

</details>

---

## Smart Trigger Engine and Hybrid Guard

![Smart Trigger Engine and Hybrid Guard](assets/trigger_hybrid_guard.svg)

- **Guard Modes (`advisory` | `hybrid` | `enforce` | `shadow` | `off`)**: Recommended `mode="hybrid"` pairs non-blocking `PreInvocation` role-aware nudges with strict `PreToolUse` hard-blocking once cumulative reads exceed `3` large files or `2,000` lines / `100 KiB` (soft warning at `1,200` lines / `60 KiB`, per-file slice promotion at `180` lines or `>= 3` slices).
- **4-Layer Classifier (`100.0%` recall, `0.0%` FP)**: Unwraps `<USER_REQUEST>` & blockquotes, skips Layer-0 exemptions (worker briefs, trivial acks, slash commands, local git-only clauses), requires `>= 2` distinct files for `local_multi_doc`, eliminates `everyday -> heavy` siphoning, and detects pasted stacktraces/CI logs (`PASTED_LOG_STACK_RE`), PR/`git diff` reviews, and engineering test/script drafting.
- **Budget, Log Compression & Post-Commit Audit Hardening**: Deduplicates normalized read paths across `read_file`, `Read`, `mcp_agy-fast_fast_read_slices`, and `view_file`; covers `mcp_agy-fast_fast_run_checks` / `fast_run_checks` in `PostToolUse` (`log_compress`: `<=4500` chars local / `4501..16000` Web `4 Hydrogen`); tracks `0.5x` soft-budget on `>= 8 KiB` search/command outputs; auto-expires zombie `in_progress` locks after `900s` TTL; runs `stop_blind_audit` (`>=50L`, `<=900s` fresh-commit fallback with secret-filtered diff scoping, `<400L` -> `4 Hydrogen` / `>=400L` -> `4 Neon`); surfaces `<=1200`-char redacted completed-job excerpts in `PreInvocation`; and pairs M2 pre-digest maps (`>8 KiB` / `>=150L`) with warm UDS CLI hints.

<details>
<summary>Mermaid Trigger & Hybrid Guard Flowchart</summary>

```mermaid
flowchart TD
    IN["Raw Prompt (Unwrap USER_REQUEST & Blockquotes)"] --> L0{"Layer-0 Exempt: Worker brief, trivial op, slash cmd?"}
    L0 -- "Yes" --> SKIP["No Nudge (Local Execution)"]
    L0 -- "No" --> SCORE["Clause Split + 4-Layer Scoring (Stacktraces, PR Diffs, >=2 Docs)"]
    SCORE --> SENS{"Apply trigger_sensitivity & Session Read Pressure"}
    SENS -- "Below Threshold / Light Edit Anchor" --> SKIP
    SENS -- "Heavy (planning / audit / diff)" --> TIER1["Heavy Lane: 4 Neon / XHigh (360s-900s, Cap 2)"]
    SENS -- "Fast / Everyday / Utility" --> TIER2["Fast Lane: 4 Hydrogen / High (240s, 2 Reserved / 4 Elastic)"]
    TIER1 --> GUARD{"PreToolUse in hybrid / enforce"}
    TIER2 --> GUARD
    GUARD -- "<= 3 Large Files & <= 2000 Lines / 100 KiB" --> ALLOW["Allow Read (+0.5x Soft Budget on >=8 KiB Search/Cmd)"]
    GUARD -- "Exceeded (900s Zombie TTL Checked)" --> BLOCK["Hard-Block Read -> Require bridge_run Offload"]
```

</details>

---

## Multi-Tab Parallel Relay and Streaming Resilience

![Multi-Tab Parallel Relay and Mid-Stream Grace](assets/parallel_streaming_flow.svg)

- **Deadlock-Free Two-Lane Pool (`1..12`), Quill Fast Paste & Multi-Account Scaling**: Single-account safe defaults remain `max_parallel_tabs = 4` (`1..12`, `AGY_BRIDGE_MAX_PARALLEL_TABS`) and `max_heavy_tabs = 2` (`1..max_parallel_tabs`, `AGY_BRIDGE_MAX_HEAVY_TABS`) — keeping Heavy Lane (`4 Neon` or `XHigh`) at `2` slots while reserving `2` dedicated Fast Lane slots (which elastically borrow up to all `4` slots when the heavy lane is idle). Per-account defaults mirror these limits (`per_account_max_tabs = 4` [`1..12`], `per_account_max_heavy_tabs = 2`), paced at `launch_pace_seconds = 3.0` (`0.0..10.0`, `AGY_BRIDGE_LAUNCH_PACE_SECONDS`) with `warm_tabs_max = 4` (`0..12`, `AGY_BRIDGE_WARM_TABS_MAX`) to reuse warm tabs instead of frequent cold `/app` loads. Scaling above 4 tabs per account (`6..10` tabs) requires a unified single-egress residential IP + warm-tab reuse + staggered pacing (`launch_pace_seconds >= 3.0s`, no `AGY_BRIDGE_COLD=1` bursts), or horizontal scaling via `gemini_account_indices` / `gemini_account_urls`. The background queue holds up to `max_concurrent_bg_jobs = 12` (`1..16`) with an adaptive circuit breaker (`CIRCUIT_BREAKER_MIN_TABS = 2`, `30s` cooldown on `/sorry` or `429` or `2` upstream errors that immediately halves `effective_max_tabs`, recovery after `5` successes or `900s`) that isolates local CDP/daemon timeouts (`is_local_cdp_error`) from rate-limit halving. Prompt injection uses O(1) Quill `.ql-editor` `<p>` `replaceChildren` fast paste (`dom_text_fast`) + TrustedHTML-safe `<p><br></p>` clear, avoiding `execCommand` renderer stalls and multiline/`>2048`-char `Input.insertText` hangs.
- **Zero OS Focus Stealing**: `relay_via_browser_harness()` attaches explicit CDP `session_id` handles (`Target.createTarget(..., background=True)` + `Target.attachToTarget(..., flatten=True)` + `Emulation.setFocusEmulationEnabled` + `Page.setWebLifecycleState("active")`), cleaning only its own tab in `finally:` (`AGY_BRIDGE_LEGACY_SINGLE_TAB=1` reverts to legacy single-tab switching). Concurrent tasks isolate snapshots in `04_SNAPSHOTS/_tasks/<taskId>/<repo>/`.
- **Adaptive Mid-Stream Grace & Fail-Closed Recovery**: All 3 relay wait loops extend active streaming up to `min(360, max(120, timeout))` seconds (`AGY_BRIDGE_STREAM_GRACE_SECONDS`) while the stop button stays active and output grows monotonically within `60s` idle windows, plus file-size compensation (`+60s` per `64 KiB` above `64 KiB`, capped at `900s`). Timeouts preserve `partial_md` (`partial_chars`, `partial_path`, `partial_preview`) in `02_OUTBOX/<taskId>.partial.md` and `.chat_url` sidecars. `bridge_run` fast-fails saturated pools at `15s` (`queued_async`), auto-promotes at `120s` (`promoted_to_async`), and supports `<2ms` cached 3-tier PreInvocation pre-dispatch (`predispatch_tiers`: `everyday`, `research`, `heavy_explicit`).

<details>
<summary>Mermaid Parallel Scheduler & Recovery Sequence</summary>

```mermaid
sequenceDiagram
    participant A as AGY / MCP Server
    participant P as Slot Pool (4 Slots / 2 Heavy)
    participant C as Chrome CDP (session_id)
    participant B as 02_OUTBOX & 03_ARCHIVE

    A->>P: bridge_run (15s Fast-Fail Pre-Check)
    alt Slots Saturated > 15s
        P-->>A: Return queued_async + job_id
    else Slot Acquired (3.0s Pacer)
        P->>C: Target.createTarget(background=True) + attachToTarget(flatten=True)
        C-->>P: Persist early .chat_url sidecar
        alt Normal Stream Completion (20 KiB DOM Chunks)
            C-->>B: Atomic 02_OUTBOX/taskId.result.md -> collect to 03_ARCHIVE
        else Mid-Stream Timeout After Adaptive Grace (<= 360s)
            C-->>B: Save 02_OUTBOX/taskId.partial.md + chat_url for pull-doc / submit
        end
        Note over A,C: Sync > 120s auto-promotes to promoted_to_async with chat_url
    end
```

</details>

---

## Two-Lane Model Routing and Quota Offload

![Two-Lane Model Routing and Quota Separation](assets/routing_quota_matrix.svg)

| Lane / Tier | Model & Thinking | Default Timeout | Scope & Concurrency |
| :--- | :--- | ---: | :--- |
| **Heavy Lane** *(deep plan & audit)* | `4 Neon` / `XHigh` *(UI fallback `XHigh -> Extra High -> High`)* | `360s`–`900s` | `repo_planning` (`files=[...]`), `architecture`, `blind-audit` (`>=400L`), `--files`, `--diff`, multi-file deep analysis (`max_heavy_tabs=2` / account) |
| **Fast Lane** *(dedicated & elastic)* | `4 Hydrogen` / `High` | `240s` | `digest`, `read-digest`, `log-compress` (`4501..16000` chars or `:11435` overflow), M2 `hot_file_predigest` (`>8 KiB`), `<400L` `stop_blind_audit`, lightweight non-`repo_planning` `research` pre-dispatch, and fallback (`2` reserved / up to `4` elastic slots; `4 Carbon` retired) |
| **Local Sentinel** | `127.0.0.1:11435` OpenAI-compatible (`local_llm_auto=true`) | `30s`–`60s` | Zero-cloud fast-path (`<= 6000` auto / `<= 10000` explicit chars, `<= 1800`-token pre-check for `n_ctx=4096`, `DEFAULT_LOCAL_SMALL_FILE_MAX_BYTES = 8192`); `BridgeContextOverflowError` transparently fails over in `--mode auto` to Web `4 Hydrogen / High` without marking `:11435` unhealthy |
| **HTTP API Pool** *(opt-in fallback)* | `api_pool_enabled` (`gemini-2.5-pro`) | `120s` | Pre-socket & pre-hop skip during HTTP `402` billing cooldown; preserves primary `browser-harness` errors (`last_non_billing_exc`) |

`trigger_sensitivity` presets: `conservative` (explicit / heaviest prompts only), **`balanced`** *(default, precision-first calibration)*, and `proactive` (earlier multi-doc & action triggering while preserving Layer-0 exemptions).

<details>
<summary>Mermaid Routing Decision Flow</summary>

```mermaid
flowchart LR
    REQ["Classified Task + Attachments"] --> HEAVY{"Heavy: repo_planning, architecture, blind-audit >=400L, files/diff?"}
    HEAVY -- "Yes" --> T1["Heavy Lane: 4 Neon / XHigh (360s-900s, Cap 2/acct)"]
    HEAVY -- "No" --> LOC{"Local :11435 Eligible (<=1800 tok, <=8 KiB small file)?"}
    LOC -- "Yes" --> T4["Local 4B :11435 (Overflow -> Web 4 Hydrogen)"]
    LOC -- "No" --> T2["Fast Lane: 4 Hydrogen / High (240s, 2 Reserved / 4 Elastic)"]
```

</details>

---

## AGY CLI Plugin, Native MCP Tools, and Telemetry

Recommended AGY versions: **`agy >= 1.5.16`** for `~/.agents/skills` (`--legacy-skill` for older) and **`agy >= 1.5.22`** for native eager MCP tools and `/bridge` slash commands (`plugins/agy-gemini-bridge/scripts/mcp_server.py`).

| MCP Tool | Purpose | Key Parameters |
| :--- | :--- | :--- |
| `mcp_agy-gemini-bridge_bridge_autopilot` | Control Autopilot, guard mode, pools, warm pool, sensitivity & browser policy | `action` (`on`, `off`, `status`, `pools`, `hybrid`, `enforce`, `advisory`, `sensitivity`, `daemon_start`, `daemon_stop`, `daemon_reset`), `everyday`, `background_dispatch`, `warm_daemon`, `existing_attached_bg_dispatch`, `browser_policy`, `trigger_sensitivity`, `stop_daemon` |
| `mcp_agy-gemini-bridge_bridge_run` | Offload prompt, files, or diff to Local `:11435`, Web Gemini, or HTTP API | `prompt` *(required)*, `title`, `task_type` (`research`, `architecture`, `blind-audit`, `data-analysis`, `design-canvas`, `content-draft`), `project`, `files`, `diff`, `from_brain`, `model`, `thinking`, `mode`, `transport`, `preset` (`wish-plan`..`wish-compress`), `compact`, `include_full_text`, `no_cache`, `background`, `reuse_existing`, `no_launch`, `timeout_seconds`, `trigger_id`, `decision_id`, `role` |
| `mcp_agy-gemini-bridge_bridge_jobs` | Inspect, wait on (`still_running` non-error), or cancel async jobs; export brain handoff | `action` (`list`, `status`, `wait`, `cancel`, `handoff`), `job_id`, `status_filter`, `limit`, `timeout_seconds`, `include_full_text`, `from_brain`, `project`, `out_path` |
| `mcp_agy-gemini-bridge_bridge_usage` | Query invocations, token spend, direct `1x` offload & official AGY analytics, pools & guard funnel | `days` (`14` default, `0` = all-time), `today`, `model`, `channel`, `task_type`, `include_synthetic`, `format` (`summary` \| `json`) |

- **Stage-0 Attribution & Slash Commands**: `mcp_server.py` auto-backfills missing `trigger_id` (`agent:<first-8-of-ANTIGRAVITY_CONVERSATION_ID>`) and `decision_id` inside `try/except`. Use `/bridge` (or `/agy-gemini-bridge`) for single-call autopilot/offload control and `/bridge-usage` (`today`, `<days>`, `all`, `json`) for terminal telemetry.
- **5-Hook Lifecycle (`hooks.json` -> `agy_guard.py`)**: `SessionStart` (`3s`, probes channels via zero-`Popen` `libSystem`/`libproc` on macOS into `env_<hash>.json`), `PreInvocation` (`3s`, Smart Trigger + `detect_visual_artifact_intent` + `<2ms` cached 3-tier pre-dispatch + `<=1200`-char redacted completed-job excerpt surfacing + `REMINDER_DRIFT_HINT` on `> 6` turns), `PreToolUse` (`3s`, deduped read budget + `180`-line / `>=3`-slice promotion + `900s` lock TTL), `PostToolUse` (`3s`, `run_command` & `mcp_agy-fast_fast_run_checks` / `fast_run_checks` `log_compress` routing + `0.5x` soft budget + `02_OUTBOX`/`03_ARCHIVE`/`jobs` collection), and `Stop` (`4s`, `stop_audit` telemetry + `stop_blind_audit` with `<=900s` fresh-commit fallback `>=50L`).
- **Telemetry & Funnel Retention (`v3.2.0`)**: `agy-bridge usage`, `agy-bridge analytics` (Zero-CDN HTML dashboard & X-thread export), and `agy-bridge guard funnel` report Pure-Tokens `1x` direct offload & official AGY analytics alignment, `Wall-Clock Occ.` (`1-tab`, `total-tabs`) & `Lane Occupancy` (`Heavy-Lane` vs `Fast-Lane`) KPIs alongside legacy JSON keys, multi-pool/account/cascade/preset/re-ingest counters, `(agy_pid, starttime)` session attribution, incremental `.guard_funnel_cache.v1.json` caching (`0.53 ms` warm scan on `8.59 MB` logs), and `6 x 15 MiB = 90 MiB` `.guard_funnel.lock`-synchronized rotation (`.1..5`).

---

## Reference

<details>
<summary><strong>Installation Options & Full CLI Reference (36 Subcommands)</strong></summary>

```bash
./install.sh [OPTIONS]
  --prefix <dir>              Install agy-bridge & bridge-usage symlinks into <dir>/bin (default: ~/.local)
  --symlink                   Link plugins/agy-gemini-bridge & skills directly for zero-drift SSOT (default when safe)
  --copy                      Force file-copy plugin install instead of symlink SSOT
  --mode <mode>               Guard mode: advisory | hybrid | shadow | enforce | off (default: advisory)
  --browser-policy <policy>   auto | existing-only | existing-first | warm-pool (default: auto)
  --legacy-skill              Also symlink ~/.gemini/config/skills/agy-gemini-bridge
  --systemd                   Install & enable systemd --user units (Linux only)
  --with-drive                Initialize optional rclone Google Drive bus during setup
  --offline                   Skip live HTTPS reachability check during post-setup doctor
  --force                     Back up & replace conflicting symlinks/files and update guard.json mode
  --dry-run                   Preview all actions without modifying disk
  --uninstall                 Remove repo-owned CLI/plugin/skill symlinks (preserves archives & guard.json)
```

**Upgrading (Zero-Restart Hot-MCP)**: Short-lived CLI calls, hooks, and new background `_worker` subprocesses pick up pulled changes immediately; long-lived MCP sessions stay connected through the frozen `mcp_shim.py` while `agy-bridge upgrade` boots a new per-epoch `mcp_worker.py` socket, flips `active_epoch.json`, drains the old worker via `SIGUSR1`, and notifies `notifications/tools/list_changed` without restarting AGY.

Global flags before or after subcommands: `--bridge-root <dir>`, `--remote <rclone_remote>`, `--no-sync`. Standalone telemetry alias: `bridge-usage`.

| Command | Category | Purpose & Key Flags |
| :--- | :--- | :--- |
| `setup` | DX & Setup | Link plugin/skills, write `guard.json`, init local bus, run `doctor` (`--mode`, `--browser-policy`, `--trigger-sensitivity`, `--with-drive`, `--legacy-skill`, `--offline`, `--dry-run`, `--force`, `--workspace`, `--json`) |
| `doctor` | DX & Setup | Strictly read-only diagnostics: Python, `PATH`, version lockstep, stale MCPs, `guard.json`, slot pool (`busy=X/4, heavy=Y/2`), channels, Gemini HTTPS (`--offline`, `--workspace`, `--timeout`, `--cdp-url`, `--json`) |
| `run` / `ask` | Fast Path | Single-process offload (`ask` is an ergonomic alias): `agy-bridge run "Prompt" [--project .] [--files ...]` (`--title`, `--type`, `--diff`, `--from-brain`, `--model`, `--thinking`, `--mode`, `--transport`, `--preset`, `--compact` / `--no-compact`, `--no-cache`, `--account-url`, `--full-stdout`, `--reuse-existing`, `--no-launch`, `--timeout`, `--synthetic`) |
| `presets` | Poteto-Mode | List the 6 wish-driven prompt presets (`wish-plan`, `wish-audit`, `wish-implement`, `wish-debug`, `wish-compress`, `wish-patch`) (`--json`) |
| `lint` | Context Audit | Enforce 9 structural invariants (prose byte budgets, `mcp_shim.py` cap, hygiene, fast imports, schemas, airgap policy, `single_extract_js_ssot`, `mcp_tool_cap_yagni`, version lockstep) (`--skip-version-lockstep`, `--json`) |
| `eval-context` | Context Audit | Run Poteto 4-step inventory, transcript leak audit, and blinded 3-condition context ablation (`--replicates`, `--prune-delta`, `--out-md`, `--out-json`, `--json`) |
| `upgrade` | Hot-MCP Ops | Staged `git pull --ff-only`, pre-gate checks, per-epoch UDS worker hot-swap & rollback (`--dry-run`, `--skip-pull`, `--json`) |
| `patch-apply` | Patch Factory | Apply `AGY_PATCH_V1` anchored patch deterministically with anti-lazy-elision gate & atomic verify/rollback (`<patch_file_or_dash>`, `--repo`, `--base`, `--dry-run`, `--verify`, `--verify-timeout`, `--no-rollback`, `--no-compact-verify`, `--json`) |
| `factory` | Patch Factory | Run isolated worktree compile-repair + Octopus pre-merge gate into `refs/bridge/verified/<id>` (`--spec`, `--repo`, `--dry-run`, `--json`) |
| `land` | Patch Factory | Sequentially merge `refs/bridge/verified/<id>` commits into a clean repo (`<task_ids...>`, `--repo`, `--verify-cmd`, `--dry-run`, `--json`) |
| `pools` | Multi-Pool | Inspect live multi-pool readiness: Local `:11435`, Web Gemini accounts (`/u/{i}/app`), opt-in HTTP API, and `browser-harness` (`--json`) |
| `fanout` | Fast Path | Parallel batch execution with per-task scoped leases (`--specs`, `--concurrency`, `--mode`, `--reuse-existing`, `--no-launch`, `--timeout`, `--synthetic`) |
| `daemon` | Fast Path | Manage persistent `WarmPoolDaemon` (`start`, `status`, `stop`, `reset`) |
| `sidecar` | Sidecar | Manage out-of-band Swarm Sidecar co-processor (`start`, `stop`, `status`, `once`, `--foreground`, `--interval`, `--dry-run`, `--json`) |
| `collab` | Collab | Manage SQLite WAL `ACTIVE_SESSIONS.md` board & `.worktrees/<task>` (`start`, `report`, `finish`, `list`, `render`, `wt`) |
| `autopilot` | Autopilot | Toggle persistent autopilot (`on`, `off`, `status`, `--mode advisory\|hybrid\|enforce\|shadow`, `--no-warm`, `--stop-daemon`) |
| `jobs` | Autopilot | Inspect, wait on, or cancel async background jobs (`list`, `status`, `wait`, `cancel`, `--job-id`, `--timeout`) |
| `handoff` | Session Bridge | Extract sanitized `<= 24 KiB` `HANDOFF.md` from Antigravity brain session (`--from-brain`, `--project`, `--out`) |
| `usage` | Telemetry | Query invocations, token spend, direct `1x` offload & official AGY metrics, latency & funnel (`--days`, `--today`, `--model`, `--channel`, `--include-synthetic`, `--json`) |
| `analytics` | Telemetry | Generate Before/After JSON, Markdown, Zero-CDN HTML (`--html-out`), and X-thread drafts (`--days`, `--format`, `--refresh`, `--init-baseline`) |
| `stats` | Telemetry | Print `MANIFEST.json` cumulative offloaded tasks and token savings summary |
| `guard` | Guard Ops | Manage `agy-guard`: `status`, `funnel`, `mode`, `browser-policy`, `sensitivity`, `everyday`, `install`, `uninstall`, `doctor`, `test-prompt`, `reset-env` |
| `browser` | Browser | Inspect, authorize Chrome 147+ (`connect --wait-allow 60`), or manage isolated `:9222` Chrome (`start`, `status`, `connect`, `stop`, `--devtools-active-port-file`, `--cdp-url`) |
| `init` / `status` / `unlock` | Relay Bus | Initialize 7-folder bus, inspect `LEASE.json`/`MANIFEST.json`/inboxes, or force-reset `LEASE.json` & `06_GEM_SLOTS/` (`02..05`) |
| `pack` | Relay Bus | Sanitize repo/files/diff/extra-context, acquire lease, write `01_INBOX/`, `04_SNAPSHOTS/`, `06_GEM_SLOTS/` (`--type`, `--title`, `--project`, `--files`, `--diff`, `--extra-context`, `--synthetic`) |
| `relay` | Relay Bus | Execute or export packed task via `auto`, `browser-harness`, `cdp`, `ego-browser`, `local-llm`, or `bundle` (`--attach`, `--upload-timeout`, `--debug-upload`, `--inline-small-attachment-fallback`) |
| `submit` | Relay Bus | Atomically write external Markdown reply into `02_OUTBOX/<taskId>.result.md` (`--clipboard`, `--file -`, `--file <path>`) |
| `pull-doc` | Relay Bus | Export Web Gemini Google Doc (`MimeType == application/vnd.google-apps.document`) with `# Result: <taskId>` header check (`--latest`, `--doc-name`, `--collect`, `--allow-unmatched-header`) |
| `collect` / `watch` | Relay Bus | Verify & archive `02_OUTBOX/` results to `03_ARCHIVE/`, update `MANIFEST.json`, reset Gem slots, release lease (`watch`: `--interval`, `--once`) |
| `sync-worker` | Drive Sync | Inspect or flush WAL-claimed Drive `00_STATE/sync_queue.jsonl` (`status`, `run-once`) |
| `github-pull` | GitHub MCP | Fetch and inspect an isolated `agy-bridge/<taskId>` GitHub MCP writeback branch |
| `mount` / `umount` | Drive Mount | Mount or unmount Drive bus locally via `rclone mount --daemon` (`--dir <path>`) |

</details>

<details>
<summary><strong>Configuration Reference (guard.json & Environment Variables)</strong></summary>

`~/.config/agy-gemini-bridge/guard.json` (`v3.2.0` recommended `hybrid` + multi-pool + Poteto-Mode example):

```json
{
  "autopilot": true,
  "mode": "hybrid",
  "browser_policy": "existing-first",
  "trigger_sensitivity": "balanced",
  "everyday_auto": true,
  "background_dispatch": true,
  "auto_warm_daemon": false,
  "existing_attached_bg_dispatch": false,
  "local_llm_auto": true,
  "local_llm_url": "http://127.0.0.1:11435/v1/chat/completions",
  "local_llm_max_chars": 6000,
  "local_llm_health_ttl_s": 30,
  "gemini_account_indices": [0, 1],
  "model_cascade_enabled": true,
  "api_pool_enabled": false,
  "api_pool_key_env_fallbacks": ["AGY_GEMINI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"],
  "response_cache_ttl_s": 900,
  "compact_output_default": true,
  "reingest_mode": "structured_digest",
  "reingest_max_chars": 6000,
  "predispatch_tiers": ["everyday", "research", "heavy_explicit"],
  "default_everyday_model": "4 Neon",
  "default_everyday_thinking": "XHigh",
  "default_execution_model": "4 Neon",
  "default_execution_thinking": "XHigh",
  "default_heavy_model": "4 Neon",
  "default_heavy_thinking": "XHigh",
  "max_parallel_tabs": 4,
  "max_heavy_tabs": 2,
  "per_account_max_tabs": 4,
  "per_account_max_heavy_tabs": 2,
  "max_concurrent_bg_jobs": 12,
  "launch_pace_seconds": 3.0,
  "warm_tabs_max": 4,
  "bg_dispatch_max_chars": 4000,
  "warn_once_deny": false,
  "extra_whitelist_segments": [],
  "thresholds": {
    "cum_lines_soft": 1200,
    "cum_lines_hard": 2000,
    "cum_bytes_soft": 61440,
    "cum_bytes_hard": 102400,
    "per_file_slice_promote_lines": 180
  }
}
```

| Environment Variable | Effect |
| :--- | :--- |
| `AGY_GEMINI_BRIDGE_ROOT` / `AGY_BRIDGE_ROOT` | Override `bridge_work` root (`AGY_GEMINI_BRIDGE_ROOT` takes precedence) |
| `AGY_GEMINI_BRIDGE_REMOTE` | Override `rclone` remote (default `gdrive:AGY_GEMINI_BRIDGE`) |
| `AGY_BRIDGE_TELEMETRY_DIR` / `AGY_BRIDGE_DEFAULT_TELEMETRY_DIR` | Override telemetry directory or fallback path |
| `AGY_BRIDGE_GUARD_MODE` / `AGY_BRIDGE_BROWSER_POLICY` / `AGY_BRIDGE_TRIGGER_SENSITIVITY` | Override `guard.json` `mode`, `browser_policy`, or `trigger_sensitivity` |
| `AGY_BRIDGE_MAX_PARALLEL_TABS` / `AGY_BRIDGE_MAX_HEAVY_TABS` / `AGY_BRIDGE_LAUNCH_PACE_SECONDS` / `AGY_BRIDGE_WARM_TABS_MAX` | Override slot pool (`1..12`, default `4`), heavy cap (`1..max_parallel_tabs`, default `2`), global launch pacer (`0.0..10.0`, default `3.0s`), and warm tab pool (`0..12`, default `4`) |
| `AGY_BRIDGE_STREAM_GRACE_SECONDS` / `AGY_BRIDGE_HARNESS_LOCK_TIMEOUT` | Override adaptive mid-stream grace (`min(360, max(120, timeout))`) and slot lock timeout |
| `AGY_BRIDGE_LEGACY_SINGLE_TAB` | Set `1` to revert `browser-harness` to legacy single-tab switching |
| `AGY_BRIDGE_LOCK_FAST_FAIL_S` / `AGY_BRIDGE_MCP_SYNC_BUDGET_S` | Override `bridge_run` busy-slot fast-fail (`15s`) and sync auto-promote budget (`120s`) |
| `AGY_BRIDGE_MCP_SYNC_AUTO_PROMOTE` / `AGY_BRIDGE_MCP_SYNC_DIRECT` | Disable auto-promotion (`0`) or run `bridge.cmd_run` directly in-process (`1`) |
| `AGY_BRIDGE_NO_LAUNCH` / `AGY_BRIDGE_WARM_POOL` | Force `existing-only` with zero spawns (`1`) or disable warm-pool dispatch (`0`) |
| `AGY_BRIDGE_AUTOPILOT` / `AGY_BRIDGE_EVERYDAY_AUTO` / `AGY_BRIDGE_BG_DISPATCH` / `AGY_BRIDGE_AUTO_WARM` | Override boolean Autopilot flags (`1`/`0`, `true`/`false`) |
| `AGY_BRIDGE_GEMINI_URL` / `AGY_BRIDGE_INLINE_BYTES` | Override Web Gemini URL and smart inline payload threshold (`49152` bytes / `48 KiB`) |
| `AGY_BRIDGE_BROWSER_HARNESS` / `AGY_BRIDGE_DEVTOOLS_ACTIVE_PORT` / `AGY_BRIDGE_EGO_BROWSER` | Override executable or `DevToolsActivePort` discovery paths |
| `AGY_BRIDGE_RELAY_SOCK` / `AGY_BRIDGE_RELAY_POOL_SIZE` / `AGY_BRIDGE_RELAY_IDLE_TTL` | Override `WarmPoolDaemon` UDS socket, tab pool size, and idle TTL |
| `AGY_BRIDGE_JOBS_DIR` / `AGY_BRIDGE_CHAT_URL_FILE` | Override jobs directory (`~/.cache/agy-guard/jobs`) and `.chat_url` sidecar path |
| `AGY_GUARD_FUNNEL_MAX_ARCHIVES` | Override rotated `.guard_funnel.jsonl.1..N` archive count (default `5`, `15 MiB` each) |
| `AGY_ENABLE_DROPZONE_UPLOAD` / `AGY_ENABLE_AUTO_FILE_BUNDLE` | Enable `<= 4 MiB` dropzone/paste upload fallback (`1`) and opt-in `AGY_NEED_FILES` follow-up bundling (`1`, max `1` hop) |
| `AGY_BRIDGE_SYNTHETIC` / `AGY_DISABLE_BRIDGE_GUARD_HOOK` | Isolate test telemetry (`1`) or bypass `agy_guard.py` hook evaluation (`1`) |

</details>

<details>
<summary><strong>Cross-Platform Support, Troubleshooting & Security Guarantees</strong></summary>

- **macOS (`darwin`)**: Zero-`Popen` process probe via `ctypes` (`libSystem.B.dylib` `KERN_PROCARGS2` + `libproc.dylib` `proc_listpids`, parsing `exec_path` + `argv` only without `envp`); `pbcopy`/`pbpaste` clipboard; Chrome/Canary/Chromium/Brave detection under `/Applications` and `~/Library/Application Support/.../DevToolsActivePort`.
- **Linux**: X11/Wayland (`xclip`, `xsel`, `wl-copy`/`wl-paste`); Chrome/Chromium/Brave/Snap discovery (`~/.config/.../DevToolsActivePort`, `~/snap/chromium/common/chromium/DevToolsActivePort`) plus WSL Chrome (`C:\Users\you\AppData\Local\Google\Chrome\User Data\DevToolsActivePort`); optional `./install.sh --systemd` user units (`agy-bridge-telemetry.timer`, `agy-bridge-watch.service`).
- **Troubleshooting**:
  - `HTTP 302 -> /sorry/index` or `HTTP 429`: Switch to a clean proxy/VPN egress IP and re-run `agy-bridge doctor` (never bypass CAPTCHAs; solve manually if shown in browser).
  - Chrome 147+ Allow prompt (`authorization_required` / `needs_connect`): Run `agy-bridge browser connect --wait-allow 60` and click **Allow**, or use `agy-bridge browser start` (`:9222`).
  - Unwanted `EgoBrowser`/isolated Chrome spawns: Pin `agy-bridge guard browser-policy existing-only`.
  - Warm pool `Target does not belong to the selected task space` (Linux): Restart daemon via `agy-bridge daemon stop && agy-bridge daemon start`, or switch to `existing-only`.
  - Mid-stream timeout (`WebRelayTimeoutError`): Read partial output in `02_OUTBOX/<taskId>.partial.md`, or recover from `chat_url` via **Copy** -> `agy-bridge submit --task-id <taskId> --clipboard && agy-bridge collect --task-id <taskId>` or **Export to Docs** -> `agy-bridge pull-doc --task-id <taskId> --latest --collect`.
  - `Stale MCP Processes` warning in `doctor` or proxy credentials: Start a new AGY conversation to reload `mcp_server.py`; `doctor` automatically redacts `user:pass@` proxy credentials.
- **Security & Privacy Guarantees**: `_validate_task_id` (`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`) + `_ensure_within` path containment; `sanitizer.py` excludes `.git/`, `node_modules/`, `.venv/`, `__pycache__/`, `build/`, `dist/`, `.env*`, keys/certs, `*adc*.json`, `*rclone.conf*`, `*token*`, weights (`*.gguf`, `*.safetensors`, `*.pt`, `*.bin`), and binaries while redacting OAuth tokens (`1//...`), JWTs, bearer tokens, PEM blocks, emails, and host paths; `rclone` rejects leading-`-` args; auth/upload/CAPTCHA errors fail closed; `--synthetic` and `conftest.py` isolate test telemetry.

</details>

<details>
<summary><strong>Repository Module Map, Testing & Contributing</strong></summary>

| Path | Role |
| :--- | :--- |
| `bridge.py` / `fast_cli.py` | Core CLI (`40` subcommands), fast zero-`bridge.py` dispatcher, 7-folder bus, `run`/`ask`/`fanout`/`presets`/`pools`/`upgrade`/`patch-apply`/`factory`/`land`/`lint`/`eval-context`/`sidecar`/`collab`, smart inline & bundle planner, WAL `sync-worker`, `submit`, `pull-doc`, `collect`, `watch` |
| `collab_sessions.py` | Pure stdlib Wave 6 SQLite WAL `ACTIVE_SESSIONS.md` session board & `.worktrees/<task>` manager (MIT `mingzi206-gh/GemBridge` v0.8.0) |
| `swarm_sidecar.py` / `log_compactor.py` / `deploy/` | Out-of-band Swarm Sidecar (`start`, `stop`, `status`, `once`), zero-LLM framework-aware log compactor (`GemBridge` v0.8.0 MIT), P1 worktree audit (`.worktrees/` & `ACTIVE_SESSIONS.md` interop), P2 hot-file digest pre-warming, fail-closed Governor (`25s`/`30s` pacing), and `deploy/agy-bridge-sidecar.service` |
| `mcp_worker.py` / `upgrade_ops.py` | Per-epoch UDS worker (`SchemaCompatAdapter`, `DrainController`, `0o600` UDS, macOS `<=103`-byte fallback) and staged XDG/epoch `agy-bridge upgrade` orchestrator |
| `network_profile.py` | Unified proxy table, `--disable-quic` Chrome launch args, `<=85k` UTF-16 synthetic paste + `AGY_EOF` canary, and single-`.txt` bundle helpers |
| `patch_applier.py` / `patch_factory.py` | `AGY_PATCH_V1` 3-tier anchored applier (`403` LOC), `.agy-bridge-policy.toml` security gate, parallel worktree factory (`676` LOC) & `agy-bridge land` |
| `pool_router.py` / `prompt_presets.py` | Multi-Pool Gemini Router (`local-11435`, multi-account `/u/{i}/app` rotation, model cascade, HTTP API) & Poteto-Mode wish presets / filler stripping / re-ingest compaction |
| `web_relay.py` / `gemini_dom_js.py` | `browser-harness` explicit-`session_id` two-lane scheduler (`4/2/3.0s/warm=4` defaults, `1..12` ceiling), local-CDP-isolated circuit breaker, CDP, `ego-browser`, `:11435`, unified `StreamSettleTracker` (8s code-fence stall latch), `EXTRACT_RESPONSE_MARKDOWN_JS` 4-tier DOM/SVG SSOT, `gemini_dom_js.py` O(1) Quill fast paste + TrustedHTML-safe clear, composer-scoped Send/Stop, dropzone/paste fallback, hidden-mirror filter, signature-only delta probes, hybrid `WeakSet` turn identity & `.chat_url` |
| `relay_daemon.py` | Persistent `WarmPoolDaemon` UDS server & IPC client importing `StreamSettleTracker` + `EXTRACT_RESPONSE_MARKDOWN_JS` from `web_relay` (`ping`, `status`, `relay`, `reset`, `shutdown`) |
| `autopilot.py` | Autopilot toggle, 3-tier `resolve_model_routing` (`360s`/`240s`/`180s`), `12`-slot background job queue, `fcntl.flock` sidecars, `.chat_url` |
| `dx_ops.py` / `guard_ops.py` | Cross-platform `setup`, read-only `doctor` (stale MCP & slot probes), and `guard` CLI ops (`status`, `funnel`, `mode`, `test-prompt`, `reset-env`) |
| `analytics.py` / `usage_report.py` | Token attribution, fast PII-screened funnel aggregation (`90 MiB`), slot metrics, Zero-CDN HTML & `bridge-usage` reporting |
| `sanitizer.py` / `github_mcp.py` / `brain_handoff.py` | Secret/path redaction, `compact_tool_stdout` stdlib log compactor (`> 8192 B` non-diff), GitHub MCP readiness & PR writeback, `<= 24 KiB` Antigravity `HANDOFF.md` extractor |
| `plugins/agy-gemini-bridge/` | AGY `plugin.json`, `hooks.json`, `mcp_config.json`, `rules/AGENTS.md` (`<= 1,800 B`), `/bridge` & `/bridge-usage` skills, `agy_guard.py` (`detect_visual_artifact_intent`, `REMINDER_DRIFT_HINT`), `mcp_shim.py` (`118` LOC), `mcp_server.py` |
| `bridge_lint.py` / `eval_context_ablation.py` | Structural invariant linter (`agy-bridge lint`: `single_extract_js_ssot`, `mcp_tool_cap_yagni`, `3.2.0` lockstep) and blinded 3-condition context ablation & leak evaluator (`agy-bridge eval-context`) |
| `_bridge_util.py` | Cross-platform file-locking shim (`fcntl`/`msvcrt`), safe `realpath` containment, non-interactive `git` helpers, and deduplicated shared runtime utilities |
| `install.sh`, `install.ps1`, `Dockerfile`, `server.json`, `smithery.yaml`, `glama.json`, `llms.txt` | Cross-platform installers (Linux/macOS/Windows), container image, MCP registry discovery manifests, and LLM-friendly repo index |
| `skills/`, `systemd/`, `assets/`, `bin/`, `conftest.py`, `test_*.py`, `tests/` | Standalone `SKILL.md`/`MANUAL.md`, Linux user units, SVG diagrams, CLI wrappers, pytest telemetry isolation, offline test suites (`478` tests incl. `test_v320_invariants.py` & `tests/test_r5_invariants.py`) |

```bash
pytest -q                                                # Full offline suite (with conftest.py telemetry isolation)
python3 -B -m unittest discover -s . -p "test_*.py" -v   # Stdlib unittest runner
agy plugin validate ./plugins/agy-gemini-bridge          # Validate AGY plugin manifest, hooks, and MCP config
git diff --check                                         # Patch whitespace/hygiene check
```

Docs: [Changelog](CHANGELOG.md) · [LLM Index](llms.txt) · [Skill Quick Reference](skills/agy-gemini-bridge/SKILL.md) · [Detailed Skill Manual](skills/agy-gemini-bridge/references/MANUAL.md) · [Web Gemini Setup & Playbook](WEB_GEMINI_SETUP_AND_PLAYBOOK.md) · **License**: [MIT License](LICENSE) (`Copyright (c) 2026 agy-gemini-bridge contributors`).

</details>
