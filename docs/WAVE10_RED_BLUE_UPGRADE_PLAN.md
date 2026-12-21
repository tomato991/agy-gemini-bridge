# Wave 10 / Wave 11 Red-Blue Consensus Upgrade Plan (CPT & Zero-Step Guard)

- **Document Version**: `v2.0.0` (`2026-12-10`)
- **Branch**: `main` (Wave 10 PR #39 + Wave 10.1 PR #40 landed; Wave 11 `feat/wave11-ast-handoff-4b-triage-and-opencode-plugin` implemented & locally verified)
- **Status**: `WAVE10_AND_WAVE11_IMPLEMENTED_LOCAL_VERIFIED` (`W10-0..W10-9` & `W11-1..W11-5` landed with full offline unit/runtime suites + `11/11` `bridge_lint`; live 2-week `15%` Holdout A/B CPT observation remains `PENDING_LIVE_HOLDOUT_OBSERVATION`)
- **Consensus Authors**: Blue Team (`Gemini 4 Neon xhigh`) x Red Team (`Kiro Claude Opus 5.5`, 2-round adversarial review)
- **Empirical Baseline Window**: Wave 9.8 steady production (`2026-12-10T09:46:51+08:00` .. `2026-12-10T14:58:01+08:00`, `5.19h`, `76` transcripts, `4,104` planner steps)

---

## 1. Empirical Baseline & W10-0 Denominator Probes (Completed)

### 1.1 True Cost Ledger (`$204.14` over `5.19h`, `~$39.3/h`, `p_c = 0.05`, `p_o = 5.0`)

| Cost Component | Tokens | USD | Share of Total Bill | Notes |
| :--- | ---: | ---: | ---: | :--- |
| **Uncached Input (`U`)** | `38.28M` | `$87.12` | **`42.7%`** | `53.9%` (`20.63M`) is cache-miss recompute; only `5.33M` (`13.9%`) is genuine `>=8K` payload on intact cache |
| **Cache Read (`C`)** | `555.76M` | `$62.94` | **`30.8%`** | `14.5x` volume of `U`; `p_c = 0.05` (95% discount) |
| **Output + Thinking (`O`)** | `4.73M` | `$54.08` | **`26.5%`** | Invisible to `eta_in`/`eta_cache`; `avg_O = 1,131..1,255 tok/step`; each output token costs `~5.5x` uncached input over lifetime |
| **Model Split** | `neon`: `2,236` steps (`$145.25`, **`71.1%`**) / `hydrogen`: `1,746` steps (`$58.89`, `28.9%`) / other (`sonnet` 63 + placeholder 1): `64` steps (`$0.25`) | | | |

- **Why `50-60% eta_in` is mathematically unreachable**: Even in an impossible scenario (zero-overhead offload of all `6.8M` offloadable payload and zero `<300s` cache misses), irreducible floor (`>=300s` human idle `~7M` + edits `0.93M` + per-step KV alignment toll `~6-8M`) caps `eta_in <= 39.2%`. Realistic Wave 10-11 `eta_in` is `18-23%`; chasing `50% eta_in` induces Goodhart waste and counterproductive hard denials.
- **Per-Step Effective Cost**: Clean step `u = 3.15K`, all-step avg `u = 9.08K`; `OLS: (in_tok - tool_out) = 0.455 * prev_out + 2,143 (r = 0.544)`, with `cr_delta == 2047` occurring `85` times (2K KV-cache block alignment tail `~1K` + dynamic injection `~1K`). Real total per-step toll is **`15.8K-21.7K` uncached-equivalent tokens**.

### 1.2 Completed W10-0 Empirical Probes (`76` Transcripts)

1. **Fine-Grained `P(miss | gap)` (60s Cliff Confirmed; Safe Band `<= 45s`)**:
   - `0-30s`: `61 / 3,226` (**`1.89%`**, `6.58M`)
   - `30-45s`: `6 / 241` (**`2.49%`**, `0.92M`)
   - `45-60s`: `6 / 91` (**`6.59%`**, `0.48M` — cliff begins above `45s`)
   - `60-75s`: `7 / 52` (**`13.46%`**, `0.31M`)
   - `75-90s`: `6 / 30` (**`20.00%`**, `0.38M`)
   - `90-120s`: `10 / 58` (**`17.24%`**, `0.46M`)
   - `120-180s`: `22 / 156` (**`14.10%`**, `1.80M` — includes `swarm_wait` 175s polling loop burning `432K` across 4 consecutive wakes)
   - `180-300s`: `21 / 65` (**`32.31%`**, `1.98M`)
   - `>=300s`: `55 / 99` (**`55.56%`**, `7.00M`)
2. **Pure Server Eviction by Context Size (`gap < 60s`, same model, no checkpoint/error)**:
   - `0-50K`: `1 / 301` (`0.33%`, `0.03M`) | `50-100K`: `2 / 831` (`0.24%`, `0.10M`)
   - `100-150K`: `20 / 815` (**`2.45%`**, `1.63M`) | `150-200K`: `4 / 672` (`0.60%`, `0.56M`)
   - `200-250K`: `2 / 157` (`1.27%`, `0.44M`) | `>=250K`: `3 / 485` (`0.62%`, `0.79M`)
   - Handoff breakeven from `200K -> 40K`: saves `0.05 * 160K = 8K/step` vs `40K` cold rebuild = **`5` steps to break even**.
3. **Thinking-Only Switch Miss Rate (`gap < 120s`, `prev_cr > 20K`)**:
   - `no_change`: `37 / 3,366` (**`1.10%`**, `3.87M`)
   - **`thinking_only_switch (medium -> xhigh)`**: **`33 / 43` (`76.74%` miss, `3.02M`!)**
   - `thinking_only_switch (xhigh -> medium)`: `4 / 44` (`9.09%`, `0.40M`)
   - `thinking_only_ANY`: **`38 / 88` (`43.18%` miss, `3.58M`)** — proves mid-session thinking escalation busts cache identically to base-model switching.
4. **Full `guard deny` Follow-Up Audit (`n = 124` budget denies in transcript)**:
   - `bypassed_via_shell_read` (`sed/cat/head/tail/python/awk/grep` via `run_command`): **`57 / 124` (`46.0%`)**
   - `retried_smaller_read_slice`: **`35 / 124` (`28.2%`)**
   - `followed_bridge`: **`6 / 124` (`4.8%`)**
   - Guard deny did NOT cause cache busts (`4 / 141 = 2.8%`), but `74.2%` non-bridge follow-up burned `~2.0M` equivalent input (`~$4.7 / 5h`) while pushing reads into blind shell telemetry.
5. **AGY Platform Overwrite Probe (Completed via Binary Schema Inspection)**:
   - AGY natively supports BOTH `PreToolHookResult.overwrite` AND `PostToolHookResult.overwrite_result` (`overwriteResult`) — enabling **zero-extra-step in-place digest replacement on `PostToolUse` for `read_file`** without triggering hard denies or shell bypasses.

---

## 2. Mandatory Stop-Doing Guardrails

1. **No shortened `swarm_wait` or keep-alive polling**: `60-120s` already misses at `16.4%`; strictly dominated by zero-context external event watcher.
2. **No new low-threshold hard `deny` rules (e.g., `2.5K tok`)**: hard denies currently yield `4.8%` follow rate and `46%` shell bypass.
3. **No summaries on active `mutation_intent` targets**: edits require verbatim anchors; use AST symbol line-range pointers instead.
4. **No generic 32K local 4B code summarization or synchronous heavy-reasoning Web offload**: keep local 4B for extraction/triage/outage fallback; never push main thread past the `45s` cache cliff.
5. **Defer OpenCode / Claude Code plugins** until AGY holdout confirms `eta_net >= 10%` and target platform exceeds `20%` of total spend.
6. **Retire headline `eta_in`, `23.41x`, and `eta_in_ex_nonbridge_ttl`**: track real `CPT` (`$/accepted task`) and holdout `eta_net`.

---

## 3. Wave 10 Implementation Scope (Immediate, 2-Week Target: `22-30%` Real Bill Reduction)

| Item | Deliverable & Mechanism | Target Modules | Expected Bill Impact |
| :--- | :--- | :--- | :---: |
| **W10-0** | **CPT Ledger, Fine-Gap Miss & Deny-Bypass Telemetry**: Real `U/C/O` USD breakdown, `CPT`, `effective_utilization_pct`, `miss_by_gap_fine`, `evict_by_ctx_50k`, `thinking_switch_miss`, and `deny_followup_audit` in `usage_report.py` | `usage_report.py`, `tests/test_wave10_cpt_and_guard.py` | Prerequisite |
| **W10-1 + W10-4** | **Zero-Context Swarm Watcher + `>45s` Async Offload Shield**: External `agy-bridge sidecar watch-swarm` single-wake delta summary (`<=1K tok`); cap synchronous main-thread bridge waits at `<=45s` (`sync_max_wait_s = 45`) with automatic background handoff + SHA collection handle so main thread never crosses the `45-60s` cache cliff | `autopilot.py`, `swarm_sidecar.py`, `fast_cli.py`, `guard_ops.py` | **`5-7%`** |
| **W10-5** | **Mid-Session Model / Thinking Switch Guard**: Track `(last_model_id, last_thinking)` in session telemetry and warn/lock mid-session model or thinking escalation (`medium -> xhigh` `76.74%` miss); restrict tier changes to session start, task handoff boundaries, or isolated child subagents | `agy_guard.py`, `guard_ops.py` | **`2.5-3%`** |
| **W10-6** | **180K Soft Handoff Boundary**: At `last_ctx_tokens >= 180,000` (configurable `context_handoff_soft_cap_tokens`), surface a concise single-line handoff prompt ONLY at natural task boundaries (never mid-edit), targeting `<=40K` structured state handoff | `agy_guard.py`, `guard_ops.py` | **`2-5%`** |
| **W10-7** | **Zero-Step Read Guard (`PostToolUse overwriteResult`) + Extreme-Only Deny**: Replace general wide-read hard `deny` (`zero_step_read_guard = true`) with: (a) extreme-only hard circuit breaker (`>= 30K tok` / `120 KiB` or minified long-line files with avg line length `> 400 chars` & `> 12 KiB`); (b) zero-extra-step `PostToolUse overwriteResult` in-place replacement with `[Digest View: <rel> (<N>L, sha=<12>); use targeted StartLine/EndLine slices before editing]` when a fresh `by_sha` digest or Tier-0 AST exists AND no recent edit/write targets that file | `agy_guard.py`, `guard_ops.py`, `guard.json` | **`1.5-2.5%`** |
| **W10-8** | **Dynamic Hook Injection Diet**: Compact repetitive hook nudge templates (`~40-60%` shorter) and keep all dynamic text strictly at message tail without timestamps/counters in upstream prefix | `agy_guard.py` | **`1.5-2%`** |
| **W10-9** | **A/B Gated `hydrogen` Default Routing (`15%` Holdout)**: Deterministic per-session holdout bucketing (`wave10_holdout_pct = 15`) logged to funnel for controlled `hydrogen` vs `neon` CPT evaluation; auto-rollback if acceptance drops `>3pp` or steps/task rise `>25%` | `agy_guard.py`, `guard_ops.py`, `usage_report.py` | **`8-15%`** (gated) |

---

## 4. Wave 11 Implementation Scope (`W11-1..W11-5`, Implemented & Locally Verified)

- **W11-1 (`agy_guard.py`, `tests/test_wave11_ast_and_discipline.py`)**: Added `build_symbol_line_range_index(path)` (Python AST + multi-language brace/def scanner) inside `PostToolUse` `[Digest View]` overlays so agents jump directly to exact `StartLine/EndLine` ranges, plus per-file `recent_edited_files` verbatim passthrough protection (`1-2%` expected extra reduction).
- **W11-2 (`brain_handoff.py`, `usage_report.py`, `tests/test_wave11_handoff_and_adaptive.py`)**: Added deterministic `build_structured_handoff_template(...)` (redacted `<=16 KiB` state card with modified-file SHA-256 hashes, verified gates, open steps, and cached digest refs) and `recommend_adaptive_handoff_cap(evict_by_ctx_50k)` with breakeven step calculation (`1-3%`).
- **W11-3 (`pool_router.py`, `tests/test_wave11_local4b_triage.py`)**: Live GTX 1080 Ti `:11435` benchmark on `Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M` (`987`-tok log triage, 3 runs) measured **`1.717s / 0.747s / 0.952s`** (**P95 `1.72s << 8.0s`**, warm **`54.9-59.9 tok/s`**). Wired `local_4b_triage_only` scoping (`log-compress`/`triage`/`extract`/`wish-compress`, rejecting generic code-file summaries) plus instant `is_web_circuit_breaker_open_fast` outage fallback (`1-2%`).
- **W11-4 (`agy_guard.py`, `usage_report.py`, `tests/test_wave11_ast_and_discipline.py`)**: Added `output_discipline_guard` (1-shot routine-step terse reply cue) and `output_discipline_audit` (`avg_o_per_step`, `high_o_steps_gt_1500`, `output_bloat_warn`) (`2-4%`).
- **W11-5 (`plugins/opencode-agy-bridge/`, `tests/test_wave11_opencode_plugin.py`)**: Shipped OpenCode V2 native server plugin (`Plugin.define` + `ctx.tool.hook("execute.after")` + `ctx.session.hook("context")`) with deterministic zero-dependency `compactor.mjs` (Node.js runtime verified), full-log spill, narrow-read/JSON/diff passthrough, and `platform="opencode"` telemetry.

**Combined Two-Wave Target**: **`30-38%` real CPT reduction** (`~$39.3/h -> ~$26/h`), **effective utilization `>= 90%`**, `deny -> shell bypass <= 10%`, zero acceptance regression (`<= 3pp` guardrail).

---

## 5. Verification & Rollback Gates

1. `python3 bridge_lint.py --repo .` passes `11/11` checks (zero CJK/Emoji/host paths, `3.2.0` lockstep, `<= 8` MCP tools) — **VERIFIED (`11/11 PASS`)**.
2. Core regression + new Wave 10 suites (`tests/test_wave10_*.py`, `test_guard.py`, `test_guard_ops.py`, `test_autopilot_and_mcp.py`, `tests/test_wave8_realized_metrics.py`, `tests/test_wave98*.py`) pass `100%` — **VERIFIED (`115/115 PASS` in `7.20s` with live Wave 10 `guard.json`)**.
3. Live run of `usage_report.py` on the real Wave 9.8 window (`2026-12-10T09:46:51+08:00 .. 14:58:01+08:00`) reproduces the CPT ledger (`$210.09` vs Official `$210.07`, `U=43.1% C=31.0% O=25.9%`, `eff_util=77.4%`, `deny_shell_bypass=46.0% (57/124)`, `think_sw_miss=42.9%`, `medium->xhigh=78.12%`) with zero `$` in pure-Tokens mode — **VERIFIED**.
4. Production `guard.json` updated atomically with backup `guard.json.bak.pre-wave10`; live 15% Holdout A/B CPT comparison (`>=300` tasks/arm) and `main` merge/push remain `PENDING_LIVE_HOLDOUT_OBSERVATION` / awaiting explicit authorization.
5. Rollback guardrails: restore `guard.json.bak.pre-wave10` or toggle individual Wave 10 keys if task acceptance drops `>3pp` or digest re-read rate rises `>20%`.

---

## 6. Wave 12 Next-Wave Roadmap & Task Scheduling Matrix (Google Org + GNM Joint Forensic Audit, `2026-12-20`)

> **Joint Forensic Audit Basis**: AGY + Dot GPT-6.3 Astra (`ultra`, thread `6b27f19e-1d6c-83ea-9632-3fe731a271fe`, `2026-12-20`) audited `google/GNM @ 90ba15b0` and all `2,987` public `github.com/google` repositories (`1,076` unarchived / `163` created in 2026). **Ruling**: Preserve pure Python `3.8+` stdlib, Go `v4.0` zero-third-party-dep single binary, and the strict 4-tool MCP contract (`autopilot`, `run`, `jobs`, `usage`; `0` added eager schema tokens). All tasks below are `PLANNED` cleanroom pattern implementations with **0** new third-party runtime dependencies (synced with `feat/wave11-frontier-radar:docs/WAVE11_FRONTIER_RADAR_SPEC.md §5`).

| Task ID | Priority / Wave | Target Modules | Cleanroom Reference Pattern | Quantitative Acceptance Gate | Hard Stop-Doing Guardrail | Status |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`W12-G1`** | **P0**, Wave 11.1 | `radar_gate.py`, `agy_guard.py`, `tests/test_frontier_radar.py`, optional Go `crypto/ed25519` helper | `google/CAGE` (dual-state allow/deny receipts) + `google/anneal` (minimal TCB) + `google/hw-verifier-lint` (verifier fault injection) | Emit tamper-evident receipts (`schema_version`, `input_digest`, `policy_digest`, `engine_version`, `decision`, `reason_code`, `output_digest`, `previous_receipt`) for **both** `ALLOW` and `DENY`/`DEFER`/`INVALID`; verifier fault-injection suite catches `100%` of planted defects (swapped channels, deleted gate, non-zero exit with green log, cross-project receipt replay); `0` unverified publishes | Never roll custom crypto (use Go stdlib `crypto/ed25519` or stdlib SHA-256 chains); never let L3A or remote LLM publish directly | `PLANNED` |
| **`W12-G2`** | **P0**, Wave 12A | `radar_route_eval.py`, `eval_context_ablation.py`, `bridge_lint.py`, `tests/test_v400_go_contract_parity.py` | `google/skill-reach` (offline BM25 lexical collision & routing metrics) | Pure-stdlib offline BM25 collision detection (`overlap` / `lint`) measuring Entrypoint Accuracy, MRR, F1, Redundancy, and Abstention with pinned `skills-lock.json`; high-overlap items enter human review queue only (never auto-delete skills); Python + Go 4-tool MCP parity stays `100%` locked (`0` added eager schema tokens) | Never add a 5th default MCP tool; never pull PyYAML / external BM25 libraries; keep Python `3.8+` stdlib only | `PLANNED` |
| **`W12-G3`** | **P0 / P1**, Wave 12B | `radar_review.py`, `radar_pipeline.py`, `swarm_sidecar.py`, Go `v4.0` pool/gateway | `google/elephant-goldfish-model` (zero-history Goldfish blind review + drift report) + `google/lightflow` (resumable DAG checkpoints) + `google/ax` / `google/agentmesh` / `google/go-lru` (pattern only) | Goldfish blind review reads frozen evidence + project redlines only (strips author, stars, prior scores, and legacy constant names per cleanroom auditor/implementer isolation) and flags stale pre-rewrite benchmarks or cross-platform footprint distortion; resumable stdlib JSON DAG state machine (`stage_id`, `requires[]`, `idempotency_key`, `budget`, `failure_policy`); Go `v4.0` 4-mode trust-zone switch (`offline`/`local`/`public`/`both`), host-side egress/credential isolation, and per-project LRU byte budget + prefix invalidation | Never import `lightflow` (`Python >= 3.10`, `PyYAML`, `jsonschema`), `go-lru`, `ax` K8s/Substrate, `agentmesh` control plane, `esmeralda`, `adk-*`, or `mcp-security`; never route untrusted raw captures to Web Fast Lane | `PLANNED` |

### Explicit Google Org Rejections (Permanent Stop-Doing)

- **Rejected as Runtime Dependencies**: `google/GNM` (`requires-python >= 3.12`, TF/OpenCV/JAX/LLVM), `google/esmeralda` (GCP/Terraform/Apigee), `google/ax` cluster/K8s/Substrate, `google/agentmesh` control plane/relay, `google/adk-go` / `adk-python`, `google/mcp-security`, `google/lightflow` package (`PyYAML`/`jsonschema`), `google/go-lru` module import, `google/abfs-casfs` (`GPL-2.0-only`).
