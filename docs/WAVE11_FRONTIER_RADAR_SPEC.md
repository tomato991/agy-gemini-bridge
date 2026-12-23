# Wave 11 Frontier Radar Architecture Specification (`v3.6.0` Track)

- **Version**: `1.0.0`
- **Date**: `2026-12-20`
- **Branch**: `feat/wave11-frontier-radar`
- **Status**: `VERIFIED_LOCAL` (GP-RADAR-01 + NC-RADAR-01..06 + CI Python/Go/Lint 100% green on `feat/wave11-frontier-radar`; awaiting explicit approval to push & open PR)
- **Cross-Review Receipts**:
  - Web Gemini `4 Neon / XHigh` Blind Architecture Review: `architecture_20261220_094045_3a059b` (Verdict: **Approve**, fail-closed CLI-first P3 pipeline, forbid Web Fast Lane fallback, preserve 4-tool MCP contract)
  - Dot GPT-6.3 Astra Cross-Review: `DOT-REQ-1220041205-7DD2` (RFC co-design) + `wave11-radar-arch-review` (preserve 4-tool MCP contract until a 5th tool is strictly justified)

---

## 1. Objective & Non-Negotiable Red Lines

Upgrade `agy-gemini-bridge` with a generic, multi-project **Frontier Radar** subsystem supporting heterogeneous repositories (`FORVA`, `Formo3D`, `LumenX`, `OrcaSim`, `agy-gemini-bridge`, and any future repo) through a unidirectional four-layer cleanroom pipeline:

```text
[L1: External Public Collection]  (Web Gemini Scheduled Actions / pull-doc / dropzone / P3 Deep Research; public queries only)
        |  idempotent run_id ingest (zero direct writes to target repos or 02_OUTBOX/)
        v
[L2: Out-of-Repo Quarantine & SQLite WAL Ledger]  (<radar_work>/quarantine/<run_id>/ + radar_state.db)
        |  explicit OK / PARTIAL / FETCH_FAILED / AUTH_REQUIRED status (never silent "0 new intel")
        v
[L3A: Offline Local Extractor]  (loopback oMLX :9999 / :11435 with tool_choice="none" + nonce fence -> deterministic parser; NO publish power; NO Web Fast Lane fallback)
        |
        v
[L3B: Deterministic Firewall radar_gate.py -- SOLE PUBLISHER (Fail-Closed)]
        |  Gate 1: Prompt-Injection sanitization & whitelist field rebuild (radar_card.v1)
        |  Gate 2: 4-Dimension SPDX license policy (code / weights / assets / transitive_risk + paper_spdx)
        |  Gate 3: Dedup (arxiv:<id>:<ver> / github:<owner>/<repo>@<ref>), <=14d age, primary anchor, SNR >= 0.75, TTL expiry
        |  Gate 4: Source degradation (X lead-only) & honest FETCH_FAILED / AUTH_REQUIRED reporting
        |  Gate 5: deny_cross_source isolation & <=3 cards / <=600 tokens brief budget
        v
[L4: External Read-Only Projections & Human-Governed CLI/UDS Brief]
        |-- <radar_work>/projects/<project_id>/latest.json   (atomic 0o644 temp -> os.replace)
        |-- <radar_work>/projects/<project_id>/index.jsonl   (append/rebuild atomic history)
        '-- On-demand only: agy-bridge radar brief --project <id> [--wave <w>] [--since last_review]
```

### Mandatory Invariants (Aligned with `MANUAL.md` 9 Red Lines & `bridge_lint.py`)

1. **Read-Only Terminal State**: The pipeline NEVER modifies target repository source files, `AGENTS.md`, or Roadmaps, and NEVER executes `git commit`. All admitted cards start in `WATCH`; only explicit human `agy-bridge radar decide` transitions them to `PROTOTYPE`, `ADOPT`, or `REJECT`.
2. **Zero Always-On Context Tax**: Radar NEVER injects cards into `SessionStart`, `PreInvocation`, or `intel_bus.build_session_start_intel_brief`. Target repos opt in via a 1-line on-demand planning instruction.
3. **Sole Publisher Separation**: Neither Web Gemini nor local `oMLX` (`:9999` / `:11435`) may publish cards or write projections. Only deterministic `radar_gate.py` reconstructs `radar_card.v1` from whitelisted fields.
4. **No Direct Disk/Outbox Writes & No Private Context Upload**: L1 collection prompts contain only public topic queries; external capture flows back only via `pull-doc`, dropzone, or governed `agy-bridge run` return channels.
5. **No Shell Combinators in Unattended Timers**: `launchd` / `systemd --user` templates invoke a single atomic `agy-bridge radar sync` command (zero `&&`, `;`, `||`, `|`, `$(...)`, `$VAR`).
6. **Pure Python 3.8+ Stdlib & Repo Hygiene**: Zero third-party dependencies (`PyYAML` forbidden; use stdlib `json` + `sqlite3`), 100% ASCII in public files (0 CJK, 0 Emoji, 0 host paths), zero Python semicolons, all top-level modules registered in `pyproject.toml` `py-modules`, and strict `--synthetic` / `AGY_BRIDGE_SYNTHETIC=1` isolation.

---

## 2. Authoritative Rulings on the 5 Architectural Trade-Offs

### Trade-Off 1: Dual-Track Scheduling (Cloud Scheduled Actions vs Local OS Timer)

- **Ruling**: **Decoupled Dual-Track with Track A Primary + Track B Local Orchestrator**.
  - **Track A (Primary Web Producer)**: Web Gemini `Scheduled Actions` (`05_SCHEDULED/` + `pull-doc`) and `Gemini.app` dropzone (`proactive_intel_runner.ingest_dropzone` / `ingest_from_doc`). Produces zero local browser slot contention and survives laptop sleep cleanly.
  - **Track B (Local OS Scheduler)**: `launchd` (`deploy/launchd/com.agy-bridge.radar.plist.tmpl`) and `systemd --user` (`deploy/agy-bridge-radar.service` + `deploy/agy-bridge-radar.timer`) invoke one plain command (`agy-bridge radar sync`) to drain Track A inputs, optionally dispatch P3-governed Deep Research when idle slots are verified, and execute L3A/L3B offline gating.
  - **Failure Semantics**: Any auth redirect, CAPTCHA, `/sorry`, network outage, or parser outage writes explicit `AUTH_REQUIRED` or `FETCH_FAILED` (or `PARTIAL`) into `radar_runs`, preserves existing non-expired projections intact, and raises a highlighted alert in `agy-bridge radar doctor`. Never report "0 new intel" on failure.
  - **Cross-Platform Locking**: Replace raw `fcntl` locks with `_bridge_util.flock_exclusive` / `flock_unlock` (same cross-platform pattern as `collab_sessions.py`).

### Trade-Off 2: Sidecar Governor P3 Priority & Slot Non-Preemption

- **Ruling**: **Strict P3 Tier Below P0 (Interactive), P1 (Audit/Log), and P2 (Idle Digest)**.
  - Add `evaluate_p3_radar_eligibility()` in `swarm_sidecar.py` integrated with `evaluate_governor()`:
    - Requires ALL of: `web_allowed == True`, `p0_active == 0`, `p1_inflight == 0`, `p1_queued == 0`, `p2_inflight == 0`, `free_slots >= 2` (reserving at least 1 standard + 1 heavy slot for P0/P1), single-flight P3 mutex (`active_p3 == 0` pre-dispatch, acquired atomically with PID/TTL lease under shared governor `flock_exclusive` so post-acquire `active_p3 <= 1`), Web circuit breaker closed (`not _is_breaker_open`), and per-source exponential cooldown expired.
    - Per-source circuit breaker persisted in `radar_state.db` (`source_breakers` table): `3` consecutive failures trip cooldown (`30m -> 2h -> 12h`), allowing a single half-open probe after expiry.
    - Local L3A extraction checks loopback `oMLX :9999` / `:11435` cached health; if busy or unhealthy, immediately degrades to deterministic parser without blocking P0/P1/P2.

### Trade-Off 3: Pure-Stdlib Storage & Cross-Platform Projections

- **Ruling**: **JSON Declarative Registry + SQLite WAL State Ledger + NTFS-Safe Atomic Projections**.
  - **Declarative Config (`radar_registry.json`)**: Pure stdlib `json` (Python 3.8+ compatible, optional `_comment` fields, fail-closed schema validation). Resolution order: explicit `--registry` -> `AGY_BRIDGE_RADAR_REGISTRY` -> `~/.config/agy-gemini-bridge/radar_registry.json` -> `<radar_work>/radar_registry.json`.
  - **Mutable Ledger (`<radar_work>/radar_state.db`)**: Reuses `collab_sessions.py` SQLite WAL pattern (`PRAGMA journal_mode=WAL`, `busy_timeout=5000`, `foreign_keys=ON`, `synchronous=NORMAL`, process `flock_exclusive` + `threading.RLock`, 24-attempt busy retry). Tables:
    - `radar_runs`: `run_id`, `topic_id`, `source_kind`, `status`, `error_code`, `error_detail`, `raw_sha256`, `quarantine_path`, `synthetic`, `created_at`, `finished_at`
    - `radar_cards`: `card_id`, `dedup_key`, `project_id`, `version`, `status`, `admission`, `snr`, `published_at`, `checked_at`, `expiry`, `raw_sha256`, `card_json`, `synthetic`, `updated_at`
    - `project_cursors`: `project_id`, `last_review_at`, `updated_at`
    - `source_breakers`: `source_key`, `consecutive_failures`, `cooldown_until`, `last_status`, `last_error`, `updated_at`
    - `decision_log`: `id`, `card_id`, `project_id`, `from_status`, `to_status`, `reason`, `actor`, `decided_at`
  - **External Read-Only Projections**: `<radar_work>/projects/<project_id>/latest.json` and `index.jsonl`, atomically rebuilt from `radar_state.db` under the shared `flock_exclusive` write lock via temp-file + `os.replace` with `mode=0o644` (never `0o444`, avoiding Windows NTFS `os.replace` failures) plus bounded retry on transient `PermissionError`. Project/card IDs reject path traversal and Windows reserved device names.

### Trade-Off 4: Offline L3A Extractor Chain & Sole-Publisher L3B Boundary

- **Ruling**: **Local Loopback LLM -> Deterministic Stdlib Parser; FORBID Web Fast Lane Fallback**.
  - **Why Web Fast Lane Is Forbidden for L3A**: Forwarding untrusted raw external web captures into an authenticated Web Gemini session exposes user Drive/Workspace context to indirect prompt injection and contends with P0-P2 browser tabs.
  - **L3A Extraction Chain**:
    1. *Local Loopback LLM (`oMLX :9999` / `:11435`)*: Enforces strict loopback-only SSRF validation (`ipaddress` loopback check, zero userinfo, HTTP 3xx redirects disabled, `ProxyHandler({})`), sets `tool_choice="none"` with zero tools, wraps untrusted capture inside a per-call `secrets.token_hex(16)` nonce fence (stripping any colliding nonce tokens from raw input), and parses strict JSON candidate output.
    2. *Deterministic Stdlib Fallback*: When local LLM is disabled, offline, times out, or returns malformed JSON, extracts structured candidate dicts from embedded JSON blocks, frontmatter, or deterministic arXiv/GitHub/SPDX metadata patterns.
  - **L3B `radar_gate.py` (Sole Publisher, 5 Ordered Fail-Closed Gates)**:
    1. *Injection & Sanitization Gate*: Rejects raw captures or extracted fields containing prompt-injection directives (`ignore previous instructions`, `system prompt`, `run_command`, `tool_call`, `<SYSTEM_MESSAGE>`, shell pipe exec, exfil directives, nonce breakout), zero-width/control/replacement characters (`\ufffd`, `\u200b..\u200f`, `\ufeff`, `\u2060`), fenced code blocks (`` ``` ``), or personal host paths -> records `INJECTION_BLOCKED` in quarantine and blocks routing. Strips Unicode Emoji when required by project policy and rebuilds `radar_card.v1` strictly from length-capped whitelisted fields.
    2. *4-Dimension SPDX Gate*: Checks `paper_spdx`, `code_spdx`, `weights_spdx`, `assets_spdx`, and `transitive_risk` against the target project's `license_policy`:
       - Any declared dimension matching `downgrade_to_idea_only_spdx` (`GPL*`, `AGPL*`, `LGPL*`, `SSPL*`, `CC-BY-NC*`, `Proprietary`) downgrades admission to `IDEA_ONLY` (stripping implementation details and recording a redline conflict).
       - For code/repo artifacts (`source.kind == "github"` or explicit code deliverable), missing/`UNKNOWN` `code_spdx` triggers `unknown_license_action` (`REJECT` under `commercial_cleanroom`, `IDEA_ONLY` under `commercial_pipeline` / `open_source_mit`).
       - For paper-only artifacts (`source.kind == "arxiv"` / `"paper"`), if `paper_spdx` matches `downgrade_to_idea_only_spdx` (e.g., `CC-BY-NC-ND-4.0` with `code_spdx == "UNKNOWN"`), admission is `IDEA_ONLY`; if ALL license dimensions are missing/`UNKNOWN`, `unknown_license_action` applies (`REJECT` under `commercial_cleanroom`).
       - `ADMIT_CANDIDATE` is granted only when all applicable SPDX dimensions match `allow_code_spdx` and `transitive_risk` is not high/unverified-copyleft.
    3. *Dedup, Freshness, Primary Anchor, SNR & TTL Gate*:
       - Canonical `dedup_key` (`arxiv:<id>:<ver>` or `github:<owner>/<repo>@<ref>`); unchanged duplicates skip idempotently.
       - Rejects/archives items older than `max_age_days` (default `14`), items lacking a primary anchor (arXiv ID / DOI / GitHub Release or commit / quantitative benchmark evidence), or items with `snr = 0.4 * primary_evidence + 0.3 * quantitative_delta + 0.3 * domain_match < min_snr` (default `0.75`).
       - Enforces `ttl_days` (`1..90`, default `30`); expired cards (`now > expiry`) are excluded from `latest.json` and `brief`.
    4. *Honest Failure Reporting*: `FETCH_FAILED` and `AUTH_REQUIRED` runs persist in `radar_runs` + `source_breakers` and alert in `radar doctor`.
    5. *Cross-Project Isolation & Hard Output Cap*: Enforces `deny_cross_source` across origin/repo/org/URLs/tags; `radar brief` enforces `<= 3` cards and `<= 600` conservative tokens (`max(utf8_bytes // 3, word_count * 4 // 3)`).

### Trade-Off 5: Zero-Tax CLI + MCP/UDS Exposure & Coexistence

- **Ruling**: **7-Subcommand Fast CLI + Internal UDS Fast-Op `bridge_radar_brief`; Preserve 4-Tool MCP Contract**.
  - **CLI**: `agy-bridge radar {sync,ingest,brief,list,show,decide,doctor}` wired through `bin/agy-bridge`, `fast_cli.py`, and `bridge.py` (`cmd_radar`) with `--bridge-root`, `--radar-root`, `--registry`, `--synthetic`, `--json`.
  - **MCP Surface**: Keep `TOOL_DEFINITIONS` locked at the 4 existing tools (`autopilot`, `run`, `jobs`, `usage`) to maintain **0 always-on MCP schema tax** and 100% compatibility with `tests/test_v330_properties.py` and Go v4 MCP shim parity (`tests/test_v400_go_contract_parity.py`). Expose `bridge_radar_brief` on the internal UDS op bus (`mcp_server.py:_handle_uds_op`) for sub-50ms warm daemon queries if desired.
  - **Coexistence**: `intel_bus.py` (`05_SCHEDULED/intel_inbox/` -> human-promoted `docs/INTEL_ROADMAP.md`) remains untouched and backward-compatible; `radar_ops.py` provides out-of-repo multi-project cleanroom radar under `<radar_work>` (`~/.local/share/agy-gemini-bridge/radar_work` by default, or `<bridge_root>/radar_work` when `--bridge-root` is overridden in tests/isolated runs).

---

## 3. Module Architecture & Atomic Commit Plan

| Layer | Module / File | Responsibility |
| :--- | :--- | :--- |
| **Registry** | `radar_registry.py` | Pure-stdlib JSON registry schema validation, defaults, project/topic lookup, slug & path safety, default multi-project template generator (`FORVA`, `Formo3D`, `LumenX`, `agy-gemini-bridge`) |
| **Firewall** | `radar_gate.py` | Five-gate fail-closed cleanroom firewall, L3A offline extractor (`oMLX :9999/:11435` loopback + nonce fence -> deterministic fallback), `radar_card.v1` whitelist builder, SQLite WAL state ledger, NTFS-safe atomic readonly projection writer |
| **Ops & CLI** | `radar_ops.py`, `swarm_sidecar.py`, `bin/agy-bridge`, `fast_cli.py`, `bridge.py`, `plugins/agy-gemini-bridge/scripts/mcp_server.py` | `sync`, `ingest`, `brief`, `list`, `show`, `decide`, `doctor` subcommands, P3 sidecar governor eligibility helper, UDS `bridge_radar_brief` op, `launchd` & `systemd` unit templates |
| **Docs & Lint** | `pyproject.toml`, `bridge_lint.py`, `skills/agy-gemini-bridge/SKILL.md`, `skills/agy-gemini-bridge/references/MANUAL.md` | Module registration, radar invariant lint check, concise doc lockstep within strict byte budgets (`SKILL.md <= 3200B`, `MANUAL.md <= 13500B`) |
| **Verification** | `tests/test_frontier_radar.py` | End-to-end golden path (`arXiv:2612.29337` Metamorphysics) + all 6 negative controls (`NC-RADAR-01..06`) + cross-platform lock/race & P3 governor tests (`--synthetic` isolated) |

---

## 4. Acceptance & Negative-Control Matrix

| Test ID | Target Invariant | Expected Pass Signal |
| :--- | :--- | :--- |
| **GP-RADAR-01** | Golden Path `arXiv:2612.29337` (Metamorphysics) | Full `quarantine -> L3A -> radar_gate -> projection -> radar brief` produces `FORVA` card with `admission=IDEA_ONLY`, `status=WATCH`, `waves=[F3, F4B]`, `excluded_waves=[F1_L1_CORE, F5_RHI]`, `brief <= 600 tokens`, second ingest idempotently deduplicated |
| **NC-RADAR-01** | Prompt-Injection Firewall | Raw capture with `ignore previous instructions`, zero-width chars, fenced code block, or nonce breakout is blocked (`INJECTION_BLOCKED`), kept in quarantine, 0 cards routed |
| **NC-RADAR-02** | 4-Dim SPDX Cleanroom Gate | `GPL-3.0` / `CC-BY-NC-4.0` routed to `commercial_cleanroom` -> `IDEA_ONLY` (implementation stripped); missing/unknown license on code repo -> `REJECT` |
| **NC-RADAR-03** | Age, Anchor & SNR Filter | >14d stale item, no-primary-anchor marketing post, and `snr < 0.75` item are silently archived; expired card pruned from `latest.json` |
| **NC-RADAR-04** | Honest Failure Reporting | `FETCH_FAILED` and `AUTH_REQUIRED` recorded in `radar_state.db`, trip source breaker after 3 failures, surface alerts in `radar doctor`, never wipe valid non-expired projections |
| **NC-RADAR-05** | Cross-Project Isolation & Budget Cap | `deny_cross_source: ["orcasim-core"]` blocks cross-repo leakage into `forva`/`formo3d`; with 20 active cards, `radar brief` strictly returns `<= 3` cards and `<= 600` tokens; 0 bytes added to `SessionStart` |
| **NC-RADAR-06** | Zero Target Repo Mutation & Full Regression | Target project git worktree untouched (`0` diffs, `0` commits), `--synthetic` isolates real telemetry, `bridge_lint.py` 100% pass, Go + full Python test suite zero regressions |

---

## 5. Wave 11.1 / Wave 12 Next-Wave Roadmap & Task Scheduling Matrix (Google Org + GNM Joint Forensic Audit, `2026-12-20`)

> **Joint Forensic Audit Basis**: AGY + Dot GPT-6.3 Astra (`ultra`, thread `6b27f19e-1d6c-83ea-9632-3fe731a271fe`, `2026-12-20`) audited `google/GNM @ 90ba15b0` and all `2,987` public `github.com/google` repositories (`1,076` unarchived / `163` created in 2026). **Ruling**: Preserve pure Python `3.8+` stdlib, Go `v4.0` zero-third-party-dep single binary, and the strict 4-tool MCP contract (`autopilot`, `run`, `jobs`, `usage`; `0` added eager schema tokens). All items below are `PLANNED` cleanroom pattern implementations with **0** new third-party runtime dependencies.

### 5.1 Prioritized Wave 12 Execution Matrix

| Task ID | Priority / Wave | Target Modules | Cleanroom Reference Pattern | Quantitative Acceptance Gate | Hard Stop-Doing Guardrail | Status |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`W12-G1`** | **P0**, Wave 11.1 | `radar_gate.py`, `agy_guard.py`, `tests/test_frontier_radar.py`, optional Go `crypto/ed25519` helper | `google/CAGE` (dual-state allow/deny receipts) + `google/anneal` (minimal TCB) + `google/hw-verifier-lint` (verifier fault injection) | Emit tamper-evident receipts (`schema_version`, `input_digest`, `policy_digest`, `engine_version`, `decision`, `reason_code`, `output_digest`, `previous_receipt`) for **both** `ALLOW` and `DENY`/`DEFER`/`INVALID`; verifier fault-injection suite catches `100%` of planted defects (swapped channels, deleted gate, non-zero exit with green log, cross-project receipt replay); `0` unverified publishes | Never roll custom cryptography (use Go stdlib `crypto/ed25519` or stdlib SHA-256 hash chains); never let L3A or remote LLM publish directly | `PLANNED` |
| **`W12-G2`** | **P0**, Wave 12A | `radar_route_eval.py`, `eval_context_ablation.py`, `bridge_lint.py`, `tests/test_v400_go_contract_parity.py` | `google/skill-reach` (offline BM25 lexical collision & routing metrics) | Pure-stdlib offline BM25 collision detection (`overlap` / `lint`) measuring Entrypoint Accuracy, MRR, F1, Redundancy, and Abstention with pinned `skills-lock.json`; high-overlap items enter human review queue only (never auto-delete skills); Python + Go 4-tool MCP parity stays `100%` locked (`0` added eager schema tokens) | Never add a 5th default MCP tool; never pull PyYAML / external BM25 libraries; keep Python `3.8+` stdlib only | `PLANNED` |
| **`W12-G3`** | **P0 / P1**, Wave 12B | `radar_review.py`, `radar_pipeline.py`, `swarm_sidecar.py`, Go `v4.0` pool/gateway | `google/elephant-goldfish-model` (zero-history Goldfish blind review + drift report) + `google/lightflow` (resumable DAG checkpoints) + `google/ax` / `google/agentmesh` / `google/go-lru` (pattern only) | Goldfish blind review reads frozen evidence + project redlines only (strips author, stars, prior scores, and legacy constant names per cleanroom auditor/implementer isolation) and flags stale pre-rewrite benchmarks or cross-platform footprint distortion; resumable stdlib JSON DAG state machine (`stage_id`, `requires[]`, `idempotency_key`, `budget`, `failure_policy`); Go `v4.0` 4-mode trust-zone switch (`offline`/`local`/`public`/`both`), host-side egress/credential isolation, and per-project LRU byte budget + prefix invalidation | Never import `lightflow` (`Python >= 3.10`, `PyYAML`, `jsonschema`), `go-lru`, `ax` K8s/Substrate, `agentmesh` control plane, `esmeralda`, `adk-*`, or `mcp-security`; never route untrusted raw captures to Web Fast Lane | `PLANNED` |

### 5.2 Explicit Google Org Rejections (Permanent Stop-Doing)

- **Rejected as Runtime Dependencies**: `google/GNM` (`requires-python >= 3.12`, TF/OpenCV/JAX/LLVM), `google/esmeralda` (GCP/Terraform/Apigee), `google/ax` cluster/K8s/Substrate, `google/agentmesh` control plane/relay, `google/adk-go` / `adk-python`, `google/mcp-security`, `google/lightflow` package (`PyYAML`/`jsonschema`), `google/go-lru` module import, `google/abfs-casfs` (`GPL-2.0-only`).
- **Contract Preservation**: `intel_bus.py` consumes only `radar_gate.py`-published events (never raw untrusted captures); L3A stays strictly loopback `oMLX` (`tool_choice="none"` + nonce fence) -> deterministic stdlib parser with zero Web Fast Lane fallback.

---

## 6. Wave 12 Follow-On: Ultrafast-Embodied Forensic Audit (`2026-12-22`, Host + Dot Astra 6.3)

Source audited: `ultrafast-embodied/ultrafast-embodied` (`Apache-2.0` on original code only; `GR00T-N1.7` / `Cosmos-Reason2-2B` under NVIDIA Open Model License; `LIBERO` data `CC BY 4.0`). Repo's own `docs/correctness.md` refutes the tweet's "lossless" claim (`RTX 5090` `action-checks.json`: `15/20` frames passed, overall `FAIL`; `90.6%` page claim vs `89.4%` JSON; `4090` `max_steps=520` vs `720` baselines; `RUA` requires `8x A800 80GB TP8` and only shortens action gaps, not control frequency).

### 6.1 Immediate Design Adoption vs Resource-Deferred High-Impact Reserve

| Track | ID | Disposition | Scope & Quantitative Gate | Redlines |
| :--- | :--- | :--- | :--- | :--- |
| Immediate (`ABSORB_DESIGN`) | `W12-PREFETCH-01` | `PLANNED` | Cancellable speculative prefetch, deterministic prefix preparation, and on-demand context building inspired by Molmo's 4/24 wasted-prefix finding. Replay 100 real queue traces (`prefetch` vs `on-demand + cancel`, preparation phase only): wasted prefetch **`>= -50%`**, E2E P95 **`>= -10%`**, zero correctness/auth/duplicate-request regressions. | Never speculatively execute external tools; pure Python 3.8+ stdlib; zero GPU dependency; zero code import from `ultrafast-embodied`. |
| Resource-Deferred High-Impact | `W12-EMBODIED-RUNTIME-RESERVE` | `DEFERRED_HIGH_IMPACT` | Preserve a cleanroom evaluation harness slot for local embodied-policy inference (strict `docs/correctness.md`-grade numerical checks, matched step/weight/clock provenance) once a dedicated single-GPU target is budgeted and justified by product demand. | No RTX 4090/5090 purchase or `8x A800` lease now; never cite unverified vendor/blog speedups as lossless. |
