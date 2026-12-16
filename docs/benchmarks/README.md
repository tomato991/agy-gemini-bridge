# agy-gemini-bridge Benchmarks & Telemetry Ledger

This document records empirical runs, methodology, exclusion rules, and reproducible measurement commands for `agy-gemini-bridge`.

All measurements below are **observational local developer workloads** (not synthetic microbenchmarks). Separate-host runs differ in OS, hardware, browser relay path, and repository mix, and are **never** presented as causal A/B comparisons.

---

## Methodology & Accounting Rules

1. **Primary Metric (Full-Scope Fresh Input Savings, `eta_in`)**:
   - Defined as `offloaded_tokens / (actual_fresh_input_tokens + offloaded_tokens)` across every step in the measurement window, including natural idle TTL expirations.
   - `ex-TTL eta_in` excludes turns where the main agent paused past the prompt-cache idle TTL window; it is reported only as a secondary diagnostic alongside full-scope `eta_in`.
2. **Cache Read Avoidance (`eta_cache`)**:
   - Estimates cumulative per-turn prompt-cache read volume avoided by keeping oversized exploration, logs, and file payloads out of the main agent transcript.
3. **Exclusion & Failure Rules**:
   - Synthetic test events are excluded by default (`--include-synthetic` is off).
   - Failed, timed-out, or unclosed jobs are included in reliability and `err_rate` denominators; no failing runs are dropped.
   - Both **Antigravity Desktop App** and **CLI** planner steps are accounted for in unified `agy-bridge usage` output.
4. **Home-Page Leaderboard Promotion Gate**:
   - The main README summary is only promoted to a new causal benchmark claim after a **same-host paired or interleaved evaluation** spanning **`>= 3` active workdays** and **`>= 300` completed offload tasks** on identical OS, hardware, and repository mix.

### Reproducible Commands

```bash
# Multi-day summary (realized savings, Wave 10 CPT, unified App + CLI breakdown)
agy-bridge usage --days 7 --show-cost

# Windowed machine-readable telemetry export (ISO-8601 bounds)
agy-bridge usage --since 2026-12-13T18:27:00-05:00 --until 2026-12-13T22:09:00-05:00 --json

# Read-only environment and host-profile verification
agy-bridge doctor --offline
```

---

## Objective 100-Point Scoring Matrix

Any coding-agent context-offload tool can be evaluated against the following 5-pillar rubric (`100` points total). Every operational point (`P1-P4`, `90` pts) is mechanically computed from `agy-bridge usage --json`; Pillar 5 (`10` pts) gates causal and edit-quality claims.

| Pillar | Weight | Sub-Metric Scoring Bands | Anti-Gaming Hard Gate | `337f344` (`3.70h`) Score |
| :--- | :---: | :--- | :--- | :---: |
| **1. Realized Context Savings** | **30** | Full-scope `eta_in` (net of `Read clawback`, incl. TTL): `>=30%` -> 18, `>=25%` -> 15, `>=18%` -> 11, `>=10%` -> 6, `<10%` -> 0. `eta_cache`: `>=35%` -> 12, `>=25%` -> 9, `>=15%` -> 5, `>=10%` -> 2, `<10%` -> 0. | Single-call compression ratios (`34x`/`480x`) and `ex-TTL` alone score `0`. | **24 / 30** (`15 + 9`) |
| **2. Prompt-Cache Safety** | **25** | Bridge-caused `mid_zero` (`expired_redo + queue_wait` step share): `0%` -> 12, `<=0.5%` -> 8, `<=2%` -> 4, `>2%` -> 0. `eff_util`: `>=85%` -> 8, `>=78%` -> 5, `>=70%` -> 2, `<70%` -> 0. `cache_hit`: `>=95%` -> 5, `>=90%` -> 3, `<90%` -> 0. | If bridge-caused `mid_zero > 2%`, total score is hard-capped at `<= 60`. | **25 / 25** (`12 + 8 + 5`) |
| **3. Adoption, Hit Rate & Latency** | **20** | `p95`: `<=30s` -> 8, `<=45s` -> 5, `>45s` -> 0. `U_bridge`: `>=65%` -> 6, `>=50%` -> 4, `>=30%` -> 2, `<30%` -> 0. `sidecar_hit`: `>=75%` -> 6, `>=50%` -> 3, `>=15%` -> 1, `<15%` -> 0. | Penalizes `guard_bypass`/`silent_heavy` leakage and unconsumed background prefetch. | **20 / 20** (`8 + 6 + 6`) |
| **4. Reliability & Accounting Integrity** | **15** | `unclosed = 0` & `mismatches = 0` -> 5. `err_rate`: `<=2%` -> 6, `<=6%` -> 4, `<=10%` -> 2, `>10%` -> 0. Unified App+CLI / synthetic-excluded ledger -> 4. | Failing/timed-out runs must stay in denominators; dropping errors invalidates the score. | **13 / 15** (`5 + 4 + 4`) |
| **5. Causal & Quality Closure** | **10** | Same-host paired/holdout (`>=3` active workdays & `>=300` tasks) proving net `eta_net` -> 5. `wave15a_canary_gate` quality closure (`Wilson 95%` reread upper bound, `false_truncations = 0`, `edit_acceptance_delta_pp`) -> 5. | Unmet Pillar 5 hard-caps total at `90/100` (`Provisional`) and blocks causal leaderboard promotion. | **0 / 10** (`COLLECTING`) |
| **Total** | **100** | **`P1-P4` Operational (`82 / 90`) + `P5` Causal/Quality (`0 / 10`)** | Hard cap active (`Provisional`) | **82 / 100** |

---

## Gemini Agent Integration 100-Point Scorecard (A1-A4)

Evaluated separately from the core context-offload rubric (`P1-P5`) so cloud scheduled tasks and Web Gemini surface guards never dilute offload metrics. Mechanically computed by `agy-bridge scheduled scorecard --days 7` from `05_SCHEDULED/surface_events.jsonl`, `05_SCHEDULED/ledger.json`, `05_SCHEDULED/quarantine/`, and `audit_workspace_transport()`.

| Pillar | Weight | Sub-Metric Scoring Bands | Anti-Gaming Hard Gate |
| :--- | :---: | :--- | :--- |
| **A1. Surface & Quota Safety** | **30** | Mismatch intercept/recovery rate: `100%` -> 15, `>=95%` -> 8, `<95%` -> 0 (`0` preflights -> 0). Zero breaches (`silent_fallbacks = 0`, `duplicate_sends = 0`, `unauthorized_writes = 0`, requires `>=1` preflight) -> 15. | Any silent fallback, duplicate send, or unauthorized write hard-caps total at `<= 40` (`FAIL_HARD_CAP`). |
| **A2. Schedule Punctuality & Ingest Purity** | **25** | Receipt rate `RECEIVED / (RECEIVED + MISSING)` (`SKIPPED_QUOTA` tracked transparently; warning if `>50%`): `>=90%` -> 15, `>=80%` -> 10, `>=70%` -> 5, `<70%` -> 0. Ingest purity (`RECEIVED > 0` and `0` contaminated results in `results/`) -> 10. | Any policy/secret/unlisted contamination inside `results/` hard-caps total at `<= 40` (`FAIL_HARD_CAP`). |
| **A3. Signal Density & Human Adoption** | **25** | Human adoption rate `adopted / rated`: `>=40%` -> 15, `>=25%` -> 10, `>=15%` -> 5, `<15%` -> 0. Hallucination-free rate `(rated - hallucinated) / rated`: `>=95%` -> 10, `>=90%` -> 6, `>=80%` -> 2, `<80%` -> 0. | Unrated windows cannot pad scores (`0` rated -> 0 pts); only `RECEIVED` windows can be rated. |
| **A4. Main-Chain Zero Regression & Compliance** | **20** | Local compliance (`host_mcp_local_only = true` and pinned `skills/web/*` SHA256 valid) -> 10. Guard overhead (`p95 <= 150ms` -> 10, `<= 300ms` -> 5, `>300ms` -> 0; `0` if main `P1-P4` regresses or `cache_hit < 95%`). | Exposing host MCP publicly (`host_mcp_local_only = false`) hard-caps total at `<= 40` (`FAIL_HARD_CAP`). |

### Qualification & Promotion Gates

- **Minimum Observation Window**: `>= 7` active scheduled UTC days **and** `>= 14` eligible scheduled windows. Below either threshold, status stays `PROVISIONAL` and P1 expansion is blocked.
- **Decision Thresholds (once qualified with no hard cap)**:
  - `>= 85 / 100` (`PROMOTE_P1`): Cleared to expand from 1 pilot schedule to multi-schedule read-only automation.
  - `65 - 84 / 100` (`TUNE_ONLY`): Tune pinned Web Skill prompt, signal density, or cadence without adding schedules.
  - `< 65 / 100` (`HALT_AND_FIX`): Pause low-value schedules and tighten guardrails before resuming.

### Reproducible Agent Scorecard Commands

```bash
# 1. Register a read-only scheduled source
agy-bridge scheduled allow --schedule-id daily-repo --source-id gemini-web-1 --cadence-hours 24

# 2. Import a cloud summary (validates header, allowlist, size, SHA256; quarantines violations)
agy-bridge scheduled import --schedule-id daily-repo --source-id gemini-web-1 --window 2026-12-15 --file ./brief.md

# 3. Record 10-second human utility verdict + optional saved-time telemetry for the 10-handoff kill-switch
agy-bridge scheduled rate --schedule-id daily-repo --window 2026-12-15 --verdict adopted --saved-minutes 20 --baseline-minutes 30 --note "Caught CI drift"

# 4. Pack sanitized repo context for Gemini Agent, pull Export-to-Docs via rclone, approve & dispatch
agy-bridge scheduled pack-context --kind migration --repo . --symptom "Upgrade Python 3.12 deps"
agy-bridge scheduled intake --once --schedule-id daily-repo --source-id gemini-web-1 --window 2026-12-15 --from-doc
agy-bridge scheduled approve --schedule-id daily-repo --window 2026-12-15 --repo agy-gemini-bridge --base-sha 5573f61 --worker dot --check-id pytest --dispatch --dry-run

# 5. Compute the objective 100-point Agent Integration Scorecard + 10-Handoff Kill-Switch (>=50% saved, 0 rework)
agy-bridge scheduled scorecard --days 7
agy-bridge scheduled scorecard --days 7 --json
```

---

## Observational Runs

### 1. Post-PR #65 macOS Soak (Observational, Commit `337f344`, `3.70h`)

- **Host Profile**: macOS workstation (Apple Silicon, Python 3.14), `ego-browser` relay + loopback `oMLX :9999` (`qwen4-oQ4e-mtp`) + launchd Sidecar + per-endpoint `by_url` health cache isolation (PR #65).
- **Window**: `2026-12-13 18:27-22:09 EST` (`3.70h` wall-clock, frozen `--until 2026-12-13T22:09:00-05:00`).
- **Status**: Short-window observational sample (**Provisional `82 / 100`**, `82 / 90` operational; **not** a causal A/B).

| Metric | Observed Value | Raw Numerator / Denominator & Notes |
| :--- | :---: | :--- |
| **Workload Scope** | `153` offload tasks | `2,403` Antigravity steps (`2,209` Desktop App + `194` CLI), `39` sessions, `195` raw events |
| **Channel Mix** | `82.4%` Web / `15.0%` AST / `2.6%` Local | `126` `ego-browser`, `23` `tier0-ast` (`0.014s`, `481x`), `4` loopback `oMLX` |
| **Full-Scope Fresh Input Savings (`eta_in`)** | **`28.22%`** | `7.74M` realized offloaded vs `19.68M` actual billed; ex-TTL: `32.84%`; `Read clawback = 14.1K` (`3` partial events) |
| **Cache Read Avoidance (`eta_cache`)** | **`34.40%`** | `+300.12M` avoided vs `572.30M` billed cache reads |
| **Bridge Utilization (`U_bridge`)** | **`66.67%`** | `154 / 231` eligible heavy turns (`guard_bypass = 21`, `silent_heavy = 56`) |
| **Sidecar Digest Hit Rate (`sidecar_hit`)** | **`79.09%`** | `87 / 110` lookups |
| **Offload Latency (`p50` / `p95`)** | **`17.48s` / `28.19s`** | Inside `30s` full-score band and `45s` foreground cache cliff |
| **Prompt-Cache Health & 5-Bucket `mid_zero`** | `cache_hit = 96.68%`, `eff_util = 87.21%` | `mid_zero = 1.25%` (`30` steps): **`expired_redo = 0`**, **`queue_wait = 0`** (`0%` bridge-caused cache loss) |
| **Reliability & PR #65 Verification** | `0` unclosed, `0` mismatch, `0` `:11435` probes | `195/195` `offload_events` ok, `sidecar.launchd.err.log = 0 B`, `:9999` stayed `healthy=true` continuously; `1` `m2_hook` 360s Web Gemini timeout (`18/19` bridge runs ok, `err_rate = 5.26%`) |

---

### 2. Full-Day macOS Rollup (Observational, `2026-12-13`, `22.15h`)

Included alongside windowed runs to prevent cherry-picking: spans `2026-12-13 00:00-22:09 EST` across both pre-fix morning hours and post-PR #61-#65 runs.

| Metric | Observed Value | Raw Numerator / Denominator & Notes |
| :--- | :---: | :--- |
| **Workload Scope** | `536` offload tasks | `11,046` Antigravity steps (`10,017` Desktop App + `1,029` CLI), `121` sessions, `763` raw events |
| **Channel Mix** | `457` Web / `68` AST / `11` Local | `0` unclosed tasks, `0` telemetry mismatches |
| **Full-Scope `eta_in` / `eta_cache`** | **`17.52%`** / **`25.53%`** | `21.20M` offloaded vs `99.81M` billed (`ex-TTL 20.94%`, `Read clawback 67.0K`); `+913.70M` cache avoided vs `2,664.89M` |
| **Adoption, Hit Rate & Latency** | `U_bridge = 65.25%` (`858/1,315`) | `sidecar_hit = 85.96%` (`300/349`); `p50 = 16.25s` / `p95 = 26.89s` |
| **Cache Health & Full-Day Error Rate** | `cache_hit = 96.39%`, `eff_util = 85.86%` | `mid_zero = 1.63%` (`180` steps; `expired_redo = 0`, `queue_wait = 0`); full-day `err_rate = 12.70%` (`16/126` errored, `110/126` ok, incl. pre-fix errors) |

---

### 3. Earlier Post-Wave-15 macOS Soak (Observational, Commit `c841da5`, `6.88h`)

- **Host Profile**: macOS workstation (Apple Silicon, Python 3.14), `ego-browser` relay + loopback `oMLX :9999` (`qwen4-oQ4e-mtp`) + launchd Sidecar.
- **Window**: `2026-12-13 08:41-15:33 EST` (`6.88h` wall-clock).
- **Status**: Short-window observational sample (**not** a causal A/B; same-host multi-day paired CPT is still pending).

| Metric | Observed Value | Raw Numerator / Denominator & Notes |
| :--- | :---: | :--- |
| **Workload Scope** | `269` offload tasks | `3,130` Antigravity steps (`2,941` Desktop App + `189` CLI), `44` sessions |
| **Channel Mix** | `86.2%` Web / `11.2%` AST / `2.6%` Local | `232` `ego-browser`, `30` `tier0-ast`, `7` loopback `oMLX` (`4.63s` avg) |
| **Full-Scope Fresh Input Savings (`eta_in`)** | **`26.17%`** | `8.74M` offloaded vs `24.66M` actual billed (`33.40M` raw-equiv.); ex-TTL: `30.43%` |
| **Cache Read Avoidance (`eta_cache`)** | **`34.99%`** | `+395.68M` cache-read tokens avoided |
| **Bridge Utilization (`U_bridge`)** | **`68.75%`** | `275 / 400` eligible heavy turns (`guard_bypass = 10`) |
| **Sidecar Digest Hit Rate (`sidecar_hit`)** | **`87.94%`** | `175 / 199` lookups |
| **Offload Latency (`p50` / `p95`)** | **`15.76s` / `24.83s`** | Well inside the `45s` foreground sync latency budget |
| **Active-Turn Cache Health** | `mid_zero = 1.28%`, `eff_util = 89.7%` | `Read` clawback: `26.1K` tokens |
| **Reliability & Error Rate** | `100/100` recent jobs `done` | `err_rate = 2.86%` (`1` default `:11435` health-cache race error, fixed in PR #65); `0` errors in `offload_events` / `guard_errors.log` / `sidecar.launchd.err.log` |

---

### 4. Pre-Wave-15 Linux 72-Hour Reference (Separate-Host Historical Context)

- **Host Profile**: Linux workstation (Ubuntu 20.04, Python 3.8.10), pre-Wave-15 baseline before macOS `oMLX` / `ego-browser` / Wave-15A upgrades.
- **Window**: `2026-12-10 13:00` to `2026-12-13 13:00 CST` (`72.0h` wall-clock).
- **Important Caveat**: Different OS, hardware, browser path, and repository mix from Run 1. Included strictly as a separate-host pre-upgrade reference point, **not** an A/B control.

| Metric | 72h Rolling Window | 3-Active-Day Slice (`2026-12-10..2026-12-12`) |
| :--- | :---: | :---: |
| **Workload Scope** | `899` tasks (`10,597` Antigravity steps) | `1,049` tasks |
| **Full-Scope `eta_in`** | `19.15%` | `16.76%` |
| **Cache Read Avoidance (`eta_cache`)** | `26.58%` | — |
| **Bridge Utilization (`U_bridge`)** | `58.88%` | — |
| **Sidecar Digest Hit Rate (`sidecar_hit`)** | `51.45%` | — |
| **Offload Latency (`p50` / `p95`)** | `50.84s` / `106.45s` | — |
| **Error Rate (`err_rate`)** | `10.37%` | — |

---

### 5. Historical `v3.2.0` Local Multi-Repo Reference (11h Run)

Relocated from the main README for archival traceability. Represents one continuous `11.0h` local multi-repo coding session (`1,869` AGY steps across `90` sessions + `68` OpenCode V2 interceptions: `62` in-place compactions + `6` `<2ms` Sidecar digest hits; `167` completed offload tasks; pre-guard cache-bust baseline from `76` unguarded transcripts).

| Dimension | Without Bridge (Stock Agent) | With `agy-gemini-bridge` (`v3.2.0`) | Observed Gap vs Stock |
| :--- | :---: | :---: | :---: |
| **Fresh Input Tokens Billed (`U`)** | `100%` (`22.94M` raw equiv.) | `73.4%` (`16.83M` actual; `6.11M` offloaded) | `-26.6%` to `-30.0%` (`-35.8%` ex-TTL) |
| **Cache Read Volume Carried (`C`)** | `100%` (`455.23M` uncompacted equiv.) | `57.6%` (`262.11M` actual; `193.12M` avoided) | `-42.4%` to `-43.9%` fewer cache reads |
| **Large File Read Payload (`>250L` / `>16 KiB`)** | `1.0x` raw file in full | Condensed digest + AST line ranges (`34.3x`) | `-97.1%` payload (`<2ms` on Sidecar hit) |
| **Noisy Shell/Test Logs & Reads (OpenCode V2)** | `1.0x` raw (`1.85 MiB` / `68` calls) | `0.18 MiB` (`10.4x` logs / `18.8x` Sidecar hits) | `-90.3%` payload (`1.67 MiB` saved) |
| **Mid-Session Thinking-Switch Cache Busts** | `43.2%` miss (`76.7%` `med -> xhigh`) | `0.0%` (`model_switch_guard` active) | Eliminated (`-43 to -77 pp`) |
| **Active-Turn Cache Stability (`0-30s` gap)** | `1.89%` miss (`eff_util = 77.4%`) | `0.16%` miss (`eff_util = 84.1% - 88.5%`) | `~12x` fewer active misses (`+6.7 to +11.1 pp`) |
| **Autopilot Reliability** | `100%` burns paid main-agent quota | `162/169` done (`0` unclosed, `8.22M` raw offloaded) | `95.9%` reliability (`0/9` hard-deny bypass) |

---

### 6. Dual-Tab Warm Pool & Dual-Host Surface Guard Verification (`9f46880`)

Live post-PR #77 verification confirming true 2-tab warm-pool overlap (`relay_pool_size=2` default via real `task.newPage()` creation) and zero Chat-surface breaches across both macOS and Linux hosts:

| Check | Measured Evidence | Scope |
| :--- | :--- | :--- |
| **2-Way Concurrent Warm Pool (macOS)** | **`32.26s`** total wall time for 2 parallel tasks | Task A on `p1` (`23.57s`, `spa_reset_used=true`) + Task B on `p2` (`31.73s`, first lazy warm) overlapped concurrently with `0` `POOL_BUSY` errors; both tabs remained `warm=true, healthy=true` afterward. |
| **Chat-Surface Guard Overhead (macOS)** | `p50 4.0ms` / `p95 9.0ms`, **`0` breaches** | `136` real `ego-browser-warm` preflights logged to `05_SCHEDULED/surface_events.jsonl` (`A1: 30/30`, `A4: 20/20`, `50/100 PROVISIONAL`). |
| **Chat-Surface Guard Overhead (Linux)** | `p50 6.06ms` / `p95 21.0ms`, **`0` breaches** | `51` real `browser-harness` preflights on Ubuntu 20.04 / Python 3.8.10 (`A1: 30/30`, `A4: 20/20`, `50/100 PROVISIONAL`). |
| **Offline Regression Suite** | **`1,070`** offline tests collected | 4/4 CI matrix green (`macos-latest` Py3.12, `ubuntu-latest` Py3.11/3.12, `windows-latest` Py3.11) + Ubuntu 20.04 Python 3.8.10 verified. |

---

### 7. Single-Account Multi-Tab Concurrency Ceiling Benchmark (`2026-12-16`)

Isolated real-machine step-load benchmark on macOS (`M5 Max 128 GB`, `ego lite` persistent warm tab pool on an isolated socket/task space, `4 Hydrogen / High`, deterministic per-tab verification tokens to detect cross-tab bleed) executed while the live 2-tab production daemon continued serving concurrently on the same single Google account:

| Pool Size | Wave 1 (Cold-to-Warm) | Wave 2 (Warm `spa_reset` Reuse) | Warm Reuse Wall Time | Concurrency Speedup | Browser RSS Delta | Verdict |
| :--- | :--- | :--- | ---: | ---: | ---: | :--- |
| **`2` tabs** | `1/2` (`133.0s`, 1 cold timeout during live production load) | — | — | `1.87x` | `+0.73 GB` | Default baseline |
| **`4` tabs** | **`4/4`** (`119.38s`, `0` cross-tab bleed) | **`4/4`** (`0` cross-tab bleed) | **`11.22s`** | **`4.00x`** (`~2.8s/task`) | `+2.08 GB` | **Sweet spot (recommended for heavy hosts)** |
| **`6` tabs** | **`6/6`** (`85.61s`, `0` cross-tab bleed) | **`6/6`** (`0` cross-tab bleed) | **`26.88s`** | **`6.00x`** (`~4.5s/task`) | `+2.52 GB` | **Measured lossless ceiling (single account)** |
| **`8` tabs** | **`7/8`** (`90.83s`, `0` cross-tab bleed) | — | — | `7.30x` | `+3.37 GB` | **Cold-nav knee (`1` tab `page.goto` 45s commit timeout; `0` HTTP 429)** |

Key engineering findings:
- **Lossless single-account ceiling = `6` parallel warm tabs** (with `2` production tabs running concurrently on the same account, i.e., `8` active tabs total and **`0` HTTP 429 / auth rate-limit events**).
- **Warm `spa_reset` reuse cuts 4-way wall latency by `10.6x`** (`119.38s` cold tab creation vs **`11.22s`** warm reuse across `p1..p4`, `4.00x` linear scaling with `100%` per-tab token fidelity).
- **Knee at `8` simultaneous cold navigations**: `1/8` failed with Playwright `page.goto` 45s navigation commit timeout due to local browser/proxy cold-load congestion rather than upstream Gemini rate limiting.
