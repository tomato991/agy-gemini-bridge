# agy-gemini-bridge (v2.7.0)

Offload heavy repo reading, multi-doc planning, blind code audits, deep research, and long-context reasoning from **Antigravity (AGY) CLI/IDE** (or any terminal agent) to **Web Gemini** in your existing Chrome — or an optional local 4B model (`127.0.0.1:11435`) — and keep your agent context lean (roughly an order of magnitude smaller in our own dogfooding).

- **Zero-Friction Install & Setup**: Cross-platform `./install.sh` (Linux & macOS, Python 3.8+ stdlib only), read-only `agy-bridge doctor` (with `sensitivity=...` and trigger classifier readiness), and zero-config local execution (no `rclone` or Node.js required).
- **Trigger Engine v2.7.0**: Whole-prompt + cross-clause intent detection with Trigger Engine 2.0 precision guardrails (`LOCAL_GIT_ONLY_RE`, weak-pair `+1` cap, expanded `TRIVIAL_LOCAL_RE` & `LIGHT_EDIT_ANCHOR_RE`), structural & session-context pressure signals (`_compute_structural_bonus`, `session_read_pressure`, `session_planning_carry`), `open_consult_everyday` routing (`4 Hydrogen` + `High`), `repo_planning` deduplicated multi-doc 2-file threshold, tunable `trigger_sensitivity` (`conservative` | `balanced` | `proactive`), safe `existing-only` nudge-only `PreInvocation` behavior, and role-aware model routing (`4 Neon` + `XHigh` for deep planning/audits, `4 Hydrogen` + `High` default for everyday Q&A/comparisons/consults/writing, optional manual `4 Carbon` + `Low` override).
- **Existing-Chrome-First (`browser_policy`)**: Reuses your open Chrome session without spawning surprise browser windows (`existing-only` / `existing-first` defaults).
- **Context Reduction**: Dogfooded on core modules (~60K raw input tokens -> ~4K condensed tokens, ~55K single-pass tokens kept out of the coding session).

---

## 1. 2-Minute Quickstart

Get your first working offload in 4 commands:

```bash
# 1. Clone the repository
git clone https://github.com/tomato991/agy-gemini-bridge.git ~/.local/share/agy-gemini-bridge && cd ~/.local/share/agy-gemini-bridge

# 2. Install CLI symlinks, AGY plugin/skill, and safe browser_policy defaults
./install.sh

# 3. Verify Python, PATH, plugin/skill mount, browser channels, and Gemini reachability
agy-bridge doctor

# 4. Run your first repo offload in one line (auto-generates title, works locally without rclone)
agy-bridge run "Explain this repo" --project .
```

If `~/.local/bin` is not on your `PATH`, `./install.sh` prints the exact `export PATH="$HOME/.local/bin:$PATH"` line to run.

### Dependencies at a Glance

| Capability | Requirement | Notes |
| :--- | :--- | :--- |
| Core CLI (`setup`, `doctor`, `pack`, `submit`, `collect`, `analytics`, `guard`) & local `:11435` | **Python 3.8+** only | Zero third-party Python packages, zero Node.js, zero `rclone` needed |
| Automated Web Gemini relay (`--mode cdp` / `--mode browser-harness`) | **Playwright** (`pip install playwright`) or **`browser-harness`** | Needed for automated browser driving; `--mode bundle` works with zero browser deps |
| Cross-machine Drive bus & `pull-doc` | **`rclone`** (optional) | Only needed when passing `--remote` or `--with-drive` |

---

## 2. Choose Your Browser Mode: Reuse Existing Chrome vs. Isolated Chrome

| Option | How to Enable | Why Choose It |
| :--- | :--- | :--- |
| **Reuse Existing Chrome** *(Zero Extra Windows)* | In Chrome 147+, open `chrome://inspect/#remote-debugging` and turn on remote debugging (with `browser-harness` or `pip install playwright`). With `browser-harness`, run `agy-bridge browser connect --wait-allow 60` once and click **Allow**. | Keeps your existing Google login and tabs untouched; opens and closes only its own task tab; serialized via an inter-process `browser_harness.lock` so concurrent runs never collide. |
| **Isolated Chrome** (`agy-bridge browser start`) | Run `agy-bridge browser start` (requires Playwright) and sign into `https://gemini.google.com/app` once in `~/.config/agy-gemini-bridge/chrome-profile` (`127.0.0.1:9222`). | Works immediately with Playwright alone; zero Chrome 147+ per-connection Allow popups; `browser stop` closes only the dedicated bridge window. |

### Persistent `browser_policy` Controls

Set `browser_policy` during `./install.sh --browser-policy ...`, `agy-bridge setup --browser-policy ...`, or anytime via `agy-bridge guard browser-policy <policy>` (persisted in `~/.config/agy-gemini-bridge/guard.json`, overridable with `AGY_BRIDGE_BROWSER_POLICY` or `AGY_BRIDGE_NO_LAUNCH=1`):

| Policy | Behavior | Warm `EgoBrowser` Daemon | Best For |
| :--- | :--- | :--- | :--- |
| **`existing-only`** | Reuses your already-running Chrome (`browser-harness` / CDP) only; forbids launching isolated Chrome/`ego-browser` | Blocked (`auto_warm_daemon=False`) | Users with Chrome already open (`./install.sh` `auto` picks this whenever Chrome or `browser-harness` is detected) |
| **`existing-first`** *(default)* | Prefers existing Chrome (`browser-harness` / CDP) first; falls back only if requested and no existing Chrome is available | Off (`auto_warm_daemon=False`) | Safe cross-machine default when Chrome may not be running yet |
| **`warm-pool`** | Enables persistent `WarmPoolDaemon` pre-warmed tabs for sub-second background dispatch | Opt-in (`auto_warm_daemon=True`) | High-frequency unattended `/bridge on` background offload |

---

## 3. Architecture & Core Workflow

Reading 3+ large files, exploring whole repositories, running blind code audits, performing web research, analyzing CSV/logs, or iterating long RFCs directly inside AGY CLI inflates input context to **hundreds of thousands of tokens per step**, burning agent quota across multi-turn conversations.

`agy-gemini-bridge` separates **execution quota** (AGY CLI: surgical edits, tests, Git) from **heavy context quota** (Web Gemini Pro/Ultra or local 4B `0`-cloud-token sentinel) over a 7-folder local/optional-Drive relay bus:

```text
+-------------------------------------------------------------------------+
|               AGY CLI / IDE (Surgical Edits, Tests, Git)                |
|  - Gate: >=3 large files (>300 lines) / audits / research -> offload    |
|  - Reads ONLY condensed 03_ARCHIVE/<taskId>/<taskId>.result.md          |
+------------------------------------+------------------------------------+
                                     |
        local fast-path / optional   | 00_STATE/{LEASE.json,.bridge.lock}
        rclone Drive sync            v
+-------------------------------------------------------------------------+
|        7-Folder Relay Bus (optional Drive sync: gdrive:AGY_GEMINI_BRIDGE)|
|  Local root: ~/.local/share/agy-gemini-bridge/bridge_work               |
|  00_STATE/      PROTOCOL.md, LEASE.json, MANIFEST.json, .bridge.lock    |
|  01_INBOX/      <taskId>.md (sanitized task brief, AGY -> Web read-only)|
|  02_OUTBOX/     <taskId>.result.md (or <taskId>.partial.md on timeout)  |
|  03_ARCHIVE/    <taskId>/ (archived task + condensed result)            |
|  04_SNAPSHOTS/  <repo>/ (sanitized SNAPSHOT.md & LATEST_DIFF.patch)     |
|  05_SCHEDULED/  SCHEDULED_TEMPLATES.md (cloud Scheduled Actions)        |
|  06_GEM_SLOTS/  5 fixed-File-ID .txt slots (rclone copyto in-place):    |
|                 01_PROTOCOL.txt, 02_ACTIVE_TASK.txt,                    |
|                 03_CODE_SNAPSHOT.txt, 04_LATEST_DIFF.txt,               |
|                 05_CONTEXT_EXTRA.txt (02..05 reset on collect/unlock)   |
+--------+---------------------------+---------------------------+--------+
         |                           |                           |
         v                           v                           v
 [Existing Chrome Relay]     [Optional Drive Bus]        [Local 4B Sentinel]
 - --mode browser-harness    - 06_GEM_SLOTS/ Gem binding http://127.0.0.1:11435
   (flocked, own tab)        - Export to Docs -> pull-doc <= 10,000 chars guard
 - --mode cdp                - Copy -> submit --clipboard 0 cloud tokens
```

### Measured Impact (Dogfooding Snapshot)

Before tagging `v2.2.0`, `agy-gemini-bridge` ran a blind self-audit on its own codebase:

| Metric | Measured Value |
| :--- | ---: |
| Offloaded Scope | Core Python modules (~200 KB of source) |
| Raw Context Offloaded | ~60K tokens |
| Condensed Audit Report Returned | ~14 KB (~4K tokens) |
| **Context Compression** | **~15x smaller** |
| **Single-Pass Input Saved** | **~55K tokens** |
| Defects Caught | Multiple real defects, all resolved |

---

## 4. Installation, AGY CLI Integration & Installer Flags

- **Standalone CLI (`agy-bridge`)**: Works with **Python 3.8+** alone (no `agy` required).
- **AGY CLI skill auto-discovery**: `agy >= 1.5.16` auto-discovers `~/.agents/skills/` (pass `--legacy-skill` on older versions).
- **AGY CLI native MCP autopilot (`agy >= 1.5.22`)**: Enables `/bridge`, `/bridge-usage`, and eager MCP tools (`autopilot`, `run`, `jobs`, `usage`). Restart or resume (`agy -r <conversation-id>`) after installing so running sessions reload hooks and skills.

```bash
./install.sh [OPTIONS]
  --prefix <dir>              Install agy-bridge & bridge-usage into <dir>/bin (default: ~/.local)
  --mode <mode>               Guard mode: advisory | shadow | enforce | off (default: advisory)
  --browser-policy <policy>   auto | existing-only | existing-first | warm-pool (default: auto)
  --legacy-skill              Also link ~/.gemini/config/skills/agy-gemini-bridge
  --systemd                   Install & enable systemd --user telemetry timer (Linux only)
  --with-drive                Initialize optional rclone Google Drive bus during setup
  --offline                   Skip live HTTPS reachability check during post-setup doctor
  --force                     Back up & replace conflicting symlinks and update mode in guard.json
  --dry-run                   Preview all actions without modifying disk
  --uninstall                 Remove repo-owned CLI/plugin/skill symlinks (preserves archives & guard.json)
```

---

## 5. Command Reference

Global flags accepted before or after subcommands: `--bridge-root <dir>`, `--remote <rclone_remote>`, `--no-sync`.

| Command | Purpose & Key Flags |
| :--- | :--- |
| `setup` | One-command setup: initialize local bus, link plugin/skills, write `browser_policy` and `trigger_sensitivity` to `guard.json`, and run `doctor` (`--mode`, `--browser-policy`, `--trigger-sensitivity`, `--with-drive`, `--legacy-skill`, `--offline`, `--dry-run`, `--force`, `--json`) |
| `doctor` | Strictly read-only health check (never spawns a browser or writes cache/funnel files): Python, `PATH`, AGY plugin/MCP/skill/version, `guard.json` policy (`mode`, `browser_policy`, `sensitivity`, `hook` latency), browser channels, and live `gemini.google.com/app` check (`--offline`, `--workspace`, `--timeout`, `--cdp-url`, `--json`) |
| `run` / `ask` | Fast path: `agy-bridge run "Prompt" [--project .] [--files ...]` (or `--title` + `--instructions`), sanitizes, relays, archives, and releases scoped lease (`--mode`, `--transport`, `--reuse-existing`, `--no-launch`, `--timeout`, `--synthetic`) |
| `fanout` | Parallel batch of task specs across tabs/channels (`--specs`, `--concurrency`, `--mode`, `--reuse-existing`, `--no-launch`, `--timeout`, `--synthetic`) |
| `autopilot` | Toggle persistent background autopilot (`on \| off \| status`, `--mode`, `--no-warm`, `--stop-daemon`) |
| `jobs` | Inspect, wait for, or cancel background autopilot jobs (`list \| status \| wait \| cancel`, `--job-id`, `--timeout`) |
| `usage` | Query bridge invocations, token consumption, AGY savings, and trigger funnel (`bridge-usage`; `--days`, `--today`, `--json`) |
| `handoff` | Extract sanitized `<=24 KiB` `HANDOFF.md` from an AGY brain session (`--from-brain`, `--project`, `--out`) |
| `browser` | Inspect, authorize existing Chrome (`connect`), or manage isolated Chrome CDP profile: `start \| status \| connect \| stop` (`--wait-allow`, `--devtools-active-port-file`, `--cdp-url`) |
| `guard` | Manage `agy-guard`: `status`, `funnel`, `mode`, `browser-policy <existing-only\|existing-first\|warm-pool>`, `sensitivity <conservative\|balanced\|proactive>`, `everyday <on\|off>`, `install`, `uninstall`, `doctor`, `test-prompt`, `reset-env` |
| `init` / `status` / `unlock` | Initialize 7-folder bus, inspect `LEASE.json`/`MANIFEST.json`, or force-reset `LEASE.json` |
| `pack` / `relay` / `collect` | Explicit multi-step bus lifecycle (`01_INBOX` -> relay -> `02_OUTBOX` -> `03_ARCHIVE`) |
| `pull-doc` / `submit` / `watch` | Pull Export-to-Docs Markdown, submit clipboard/file output, or poll `02_OUTBOX/` |
| `stats` / `analytics` | Print `MANIFEST.json` totals or generate Before/After JSON/Markdown/HTML/`x-thread` reports |
| `mount` / `umount` | Optional `rclone mount --daemon` / unmount helper (`--dir <path>`) |

### Trigger Engine v2.7.0 & Role-Aware Model Routing

`agy-guard` (`v2.7.0`, Trigger Engine 2.0) scores the **whole prompt across clauses** (after unwrapping `<USER_REQUEST>` blocks and Markdown blockquotes, while exempting Swarm/subagent/daemon worker briefs and pure `LOCAL_GIT_ONLY_RE` clauses) and combines weak/strong lexical signals, structural cues, and session-context pressure:

- **Cross-Clause `repo_planning`, Structural & Session-Context Signals**: Evaluates prompt clauses together with structural complexity and active session read/planning pressure to trigger deep offload (`4 Neon` / `XHigh`) for multi-document planning and everyday consult routing (`4 Hydrogen` / `High`), while deduplicating repeated reads of the same file.
- **Tunable `trigger_sensitivity`**: Configure via `agy-bridge setup --trigger-sensitivity <level>`, `agy-bridge guard sensitivity <level>`, or `AGY_BRIDGE_TRIGGER_SENSITIVITY`:
  - `conservative`: Triggers only on explicit offload requests or the heaviest prompts, suppressing inferred everyday triggers.
  - `balanced` *(default)*: Precision-first calibration for daily engineering, architecture, and planning workflows.
  - `proactive`: Catches multi-doc planning and action-heavy prompts earlier while preserving trivial, override, Swarm brief, and single-file line-edit exemptions.
- **Safe `existing-only` Nudge-Only `PreInvocation`**: Under `browser_policy` `existing-only` or `existing-first`, `PreInvocation` hooks never spawn background Chrome or `WarmPoolDaemon` jobs (eliminating background Chrome contention) and render role-aware nudges explaining that attached Chrome is reused only when invoked. Background pre-dispatch runs only when `browser_policy == "warm-pool"` with a live daemon.
- **Inspect & Diagnose**: Test any prompt read-only with `agy-bridge guard test-prompt "<prompt>"` (returns clauses, signals, penalties, `repo_planning`, `recommended_model`, `dispatch_decision`, and `rendered_nudge`) and check readiness with `agy-bridge doctor`.

| Tier | Default Model & Thinking | Recommended Scope |
| :--- | :--- | :--- |
| **Deep Plan & Audit** | `model="4 Neon", thinking="XHigh"` *(falls back to `High` if `XHigh` is unavailable in Web Gemini UI)* | Use **ONLY** for deep planning (`architecture`, `repo_planning` across resolved `files=[...]`), heavy multi-file/diff audits (`blind-audit`, `--files`, `--diff`), and concise final review verdicts |
| **Everyday Q&A & Code/Prose Execution** | `model="4 Hydrogen", thinking="High"` | Built-in default for everyday Q&A, comparisons, explanations (`research` without `files`/`diff`), code generation, content drafting, canvas design, and data analysis (`content-draft`, `design-canvas`, `data-analysis`) |
| **Lightweight Manual Override** | `model="4 Carbon", thinking="Low"` | Optional manual override for lightweight fast everyday Q&A (`--model "4 Carbon"`) |

---

## 6. Troubleshooting

- **`doctor` reports `HTTP 302 -> /sorry/index` or `HTTP 429` (Google anti-bot / CAPTCHA wall)**:
  Google flagged the current proxy/VPN egress IP. Switch to a clean proxy egress node (or wait before retrying) and re-run `agy-bridge doctor`. Never attempt to automate or bypass CAPTCHAs; solve manually in a visible browser window if needed.
- **Chrome 147+ "Allow remote debugging" prompt (`authorization_required` / `needs_connect`)**:
  - With `browser-harness`: run `agy-bridge browser connect --wait-allow 60` and click **Allow** in Chrome; `browser-harness` retains the authorized session (`ready_for_relay=true, needs_connect=false`).
  - With Playwright only: click **Allow** when Chrome prompts, or run `agy-bridge browser start` to use a dedicated `:9222` bridge profile with zero repeated Allow popups.
- **Unwanted `EgoBrowser` or isolated Chrome windows launching**:
  Pin `agy-bridge guard browser-policy existing-only` (or re-run `./install.sh --browser-policy existing-only`). That forces `reuse_existing=True, no_launch=True` across CLI, autopilot, and MCP, and blocks background `WarmPoolDaemon` launches.
- **Mid-stream timeout while Gemini is still generating**:
  `agy-bridge` extracts already-streamed Markdown before raising a timeout error and saves non-empty partial output to `bridge_work/02_OUTBOX/<taskId>.partial.md` along with the `chat_url`. You can re-run with `--timeout 300`, copy from the `chat_url` into `agy-bridge submit --task-id <taskId> --clipboard && agy-bridge collect --task-id <taskId>`, or Export to Docs and run `agy-bridge pull-doc --task-id <taskId> --latest --collect`.
- **Proxy credentials in logs**:
  `agy-bridge doctor` honors `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY` and automatically redacts `user:pass@` credentials in all diagnostic output.

---

## 7. Security & Privacy Guarantees

- **Strict `task_id` allowlist & path containment**: `_validate_task_id` enforces `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` (blocking `..`, `/`, `\`), and `_ensure_within` verifies every derived path stays inside `bridge_work`.
- **Exclusion & redaction pipeline (`sanitizer.py`)**: Hard-excludes `.git/`, `node_modules/`, `.venv/`, `__pycache__/`, `build/`, `dist/`, `.env*`, `*.pem`, `*.key`, `*adc*.json`, `*rclone.conf*`, `*token*`, model weights (`*.gguf`, `*.safetensors`, `*.pt`, `*.bin`), and binary files. Redacts prefixed env var secrets, Google OAuth refresh tokens (`1//...`), bearer tokens, JWTs, PEM blocks, and telemetry `note` fields before disk or Drive writes.
- **Concurrency & argument safety**: Serializes `browser-harness` runs with `fcntl.flock` (`browser_harness.lock`), serializes bus mutations on `00_STATE/.bridge.lock`, and rejects leading `-` `rclone` arguments.
- **Fail-closed auth & CAPTCHA boundary**: Detects Google login redirects or anti-bot walls and aborts cleanly so the user signs in manually in the visible browser window. Never bypasses auth or CAPTCHAs.
- **Zero-credential repository & `--synthetic` isolation**: Sensitive directories (`bridge_work/`, `telemetry/`), credentials, and keys are gitignored; smoke tests pass `--synthetic` so production metrics remain uncontaminated.
- **Offline verification**:
  ```bash
  python3 -B -m unittest discover -s ~/.local/share/agy-gemini-bridge -p "test_*.py" -v
  ```

---

## Docs & License

- [Detailed Skill Manual](skills/agy-gemini-bridge/references/MANUAL.md)
- [Setup & Playbook](WEB_GEMINI_SETUP_AND_PLAYBOOK.md) (Chinese)
- License: [MIT](LICENSE)
