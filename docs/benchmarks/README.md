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
agy-bridge usage --since 2026-12-13T08:41:00-05:00 --until 2026-12-13T15:33:00-05:00 --format json

# Read-only environment and host-profile verification
agy-bridge doctor --offline
```

---

## Observational Runs

### 1. Post-Wave-15 macOS Soak (Observational, Commit `c841da5`)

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

### 2. Pre-Wave-15 Linux 72-Hour Reference (Separate-Host Historical Context)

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

### 3. Historical `v3.2.0` Local Multi-Repo Reference (11h Run)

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
