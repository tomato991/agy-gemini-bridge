# agy-gemini-bridge (v2.6.0)

Pure-Python relay, AGY CLI autopilot plugin, and token-reduction bridge connecting local **Antigravity (AGY) CLI/IDE** with **Web Gemini** (your already-open Chrome via `browser-harness` / CDP, Gems, Deep Research, Python sandbox, Canvas) and an optional **local 4B LLM sentinel** (`127.0.0.1:11435`), with verifiable Before/After token-saving telemetry.

- **Zero-Friction Quickstart**: One-command `./install.sh` (Linux & macOS), read-only `agy-bridge doctor`, and **existing-Chrome-first** defaults (`existing-only` / `existing-first`) so your running Chrome is reused with zero surprise browser windows.
- **Zero Node.js runtime required**: Python 3.8+ standard library (`rclone` is **optional** and only needed for cross-machine Drive sync / `pull-doc`).
- **Chinese Playbook**: See [WEB_GEMINI_SETUP_AND_PLAYBOOK.md](WEB_GEMINI_SETUP_AND_PLAYBOOK.md) for the full Chinese deployment guide, Gem instructions, Scheduled Actions templates, and 4 offload SOPs.
- **Agent Skill & Plugin**: Installed automatically by `./install.sh` (`plugins/agy-gemini-bridge/` + `skills/agy-gemini-bridge/SKILL.md`).

---

## 1. 2-Minute Open-Source Quickstart

Get your first working Web Gemini offload using **your already-open Chrome** in under 2 minutes (no extra browsers, no `rclone` required):

```bash
# 1. Clone the repository
git clone https://github.com/tomato991/agy-gemini-bridge.git ~/.local/share/agy-gemini-bridge
cd ~/.local/share/agy-gemini-bridge

# 2. Run the standalone installer (Linux & macOS; auto-detects existing Chrome)
./install.sh

# 3. Verify Python, PATH, AGY plugin/skill, browser channels, and Gemini reachability
agy-bridge doctor

# 4. (Chrome 147+ first time only, if doctor flags authorization_required)
# Keep this running and click "Allow" in Chrome's remote debugging prompt:
agy-bridge browser connect --wait-allow 60

# 5. Run your first offload in your existing Chrome (zero new browser launches)
agy-bridge run --type research --title "Quickstart smoke" \
  --mode auto --reuse-existing --no-launch --synthetic \
  --instructions "Reply with exactly: BRIDGE_OK"
```

If `~/.local/bin` is not yet on your `PATH`, `./install.sh` prints the exact `export PATH="$HOME/.local/bin:$PATH"` line to run.

---

## 2. Browser Launch Policies (`browser_policy`)

`agy-gemini-bridge` never ambushes you with unexpected browser windows when configured cleanly. Set `browser_policy` during `./install.sh --browser-policy ...`, `agy-bridge setup --browser-policy ...`, or anytime via `agy-bridge guard browser-policy <policy>` (persisted in `~/.config/agy-gemini-bridge/guard.json`, overridable via `AGY_BRIDGE_BROWSER_POLICY` or `AGY_BRIDGE_NO_LAUNCH=1`):

| Policy | Behavior | Warm `EgoBrowser` Daemon | Best For |
| :--- | :--- | :--- | :--- |
| **`existing-only`** | Reuses your already-running Chrome (`browser-harness` / CDP) only; forbids launching isolated Chrome/`ego-browser` | Blocked (`auto_warm_daemon=False`) | Users with Chrome already open (`auto` picks this when Chrome or `browser-harness` is detected) |
| **`existing-first`** *(default)* | Prefers existing Chrome (`browser-harness` / CDP) first; falls back only if requested and no existing Chrome is available | Off by default (`auto_warm_daemon=False`) | Safe cross-machine default when Chrome may not be open yet |
| **`warm-pool`** | Enables persistent `WarmPoolDaemon` pre-warmed tabs for sub-second background dispatch | Opt-in (`auto_warm_daemon=True`) | High-frequency unattended `/bridge on` background offload |

---

## 3. Core Architecture

Reading 3+ large files, exploring whole repositories, running blind code audits, performing web research, analyzing CSV/logs, or iterating long RFCs directly inside AGY CLI inflates input context to **hundreds of thousands of tokens per step**, burning agent quota across multi-turn conversations.

`agy-gemini-bridge` separates **execution quota** (AGY CLI: surgical edits, verification, Git) from **heavy context quota** (Web Gemini Pro/Ultra independent pool + local 4B `0`-cloud-token sentinel) over a 7-folder local/Drive relay bus:

```text
+-------------------------------------------------------------------------+
|               AGY CLI / IDE (Surgical Edits, Tests, Git)                |
|  - Gate: >=3 large files (>300 lines) / audits / research -> offload    |
|  - Reads ONLY condensed 03_ARCHIVE/<taskId>/<taskId>.result.md          |
+------------------------------------+------------------------------------+
                                     |
        local fast-path / rclone     | 00_STATE/{LEASE.json,.bridge.lock}
                                     v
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
 [Existing Chrome Relay]     [Cross-Machine Drive]       [Local 4B Sentinel]
 - --mode browser-harness    - 06_GEM_SLOTS/ Gem binding http://127.0.0.1:11435
   (persistent WS, own tab)  - Export to Docs -> pull-doc <= 10,000 chars guard
 - --mode cdp                - Copy -> submit --clipboard 0 cloud tokens
```

### Handling Web Gemini's Asymmetric Drive Write Boundary

Web Gemini (`gemini.google.com`) has **strong Drive read** capabilities but **constrained Drive write** capabilities:
1. **Strong Read (`06_GEM_SLOTS/`)**: Google Drive identifies files by immutable File ID rather than path. `agy-bridge pack` updates the 5 `.txt` files under `06_GEM_SLOTS/` in-place via `rclone copyto`, preserving their Drive File IDs. Bind them once to an `AGY-Bridge-Auditor` Gem and every subsequent `pack` refreshes the Gem's context with zero re-uploads.
2. **Constrained Write (Closed Loop)**: Every response starts with `# Result: <taskId>` and returns cleanly through one of 4 verified channels:
   - **`run` / `relay --mode browser-harness`**: Existing-Chrome-first daemon automation (`browser-harness` holds the persistent authorized WebSocket connection, never closes your main Chrome, auto-inherits your active `/app` or `/u/<n>/app` account route, foreground-activates only its own task tab with `activate_tab`, uploads attachments sequentially one file at a time, and closes only its owned tab).
   - **`run` / `relay --mode cdp`**: Direct Chrome CDP automation via `DevToolsActivePort` (Chrome 147+ default profile) or `127.0.0.1:9222`, supporting sequential `--attach`, `--thinking`, and `--reuse-existing` / `--no-launch`.
   - **`pull-doc` (Recommended cross-machine)**: Click **Export to Docs** in Web Gemini, then run `agy-bridge pull-doc --task-id <taskId> --latest --collect` (`rclone lsjson` filtered strictly on Google Docs MIME type + `# Result: <taskId>` header check).
   - **`submit --clipboard`**: Click **Copy**, then run `agy-bridge submit --task-id <taskId> --clipboard && agy-bridge collect --task-id <taskId>`.

---

## 4. Measured Impact (Dogfooding Snapshot)

Before releasing `v2.2.0`, `agy-gemini-bridge` dogfooded itself on its own codebase across core repository modules:

| Metric | Measured Value |
| :--- | ---: |
| Offloaded Scope | Core Python modules (~200 KB of source) |
| Raw Context Offloaded | ~60K tokens |
| Condensed Audit Report Returned | ~14 KB (~4K tokens) |
| **Context Compression** | **~15x smaller** |
| **Single-Pass Input Saved** | **~55K tokens** |
| Defects Caught | Multiple real defects, all resolved |

---

## 5. Installation & Requirements

### Prerequisites
- Linux or macOS (WSL also supported) with **Python 3.8+**
- **AGY CLI version requirements** (when integrating as an AGY plugin / skill):

  | Tier | AGY CLI Version | Why It Matters |
  | :--- | :--- | :--- |
  | Standalone CLI (`agy-bridge`) | Not required | `agy-bridge` is pure Python; `setup`/`doctor`/`run`/`pack`/`relay`/`collect`/`analytics` work standalone without `agy`. |
  | Minimum recommended (Skill auto-discovery) | **`agy >= 1.5.16`** | Adds cross-tool `~/.agents/skills` auto-discovery, `-r`/`--resume` aliases, and live step checklist. On `< 1.5.16`, pass `--legacy-skill` to `./install.sh` or `agy-bridge setup`. |
  | Recommended (Full autopilot & MCP) | **`agy >= 1.5.22`** | Native plugin + eager MCP tools (`autopilot`, `run`, `jobs`, `usage`), `/bridge` slash routing, OAuth pre-expiry refresh, and `agy conversations compact`. |

  Check with `agy --version` and upgrade with `agy update`. Exit and resume (`agy -r <conversation-id>`) after installing or updating hooks/skills so running sessions reload them.
- Optional: `browser-harness` daemon or Playwright (`pip install playwright`) for `--mode browser-harness` / `--mode cdp`
- Optional: `rclone` (`gdrive` remote) only if you pass `--with-drive` for cross-machine Drive sync / `pull-doc`
- Optional: Local OpenAI-compatible 4B server on `http://127.0.0.1:11435/v1/chat/completions` for `--mode local-llm`

### Installer Options (`./install.sh`)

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

## 6. Command Reference

Global flags accepted before or after subcommands: `--bridge-root <dir>`, `--remote <rclone_remote>`, `--no-sync`.

| Command | Purpose & Key Flags |
| :--- | :--- |
| `setup` | One-command setup: initialize local bus, link plugin/skills, write `browser_policy` to `guard.json`, and run `doctor` (`--mode`, `--browser-policy`, `--with-drive`, `--legacy-skill`, `--offline`, `--dry-run`, `--force`, `--json`) |
| `doctor` | Strictly read-only health check (never spawns a browser): Python, `PATH`, AGY plugin/MCP/skill, `guard.json`, browser channels, and live `gemini.google.com/app` check (`--offline`, `--workspace`, `--timeout`, `--cdp-url`, `--json`) |
| `run` / `ask` | Single-process fast path: sanitize, relay, archive, and release scoped lease (`--type`, `--title`, `--project`, `--files`, `--diff`, `--from-brain`, `--mode`, `--transport`, `--reuse-existing`, `--no-launch`, `--timeout`, `--synthetic`) |
| `fanout` | Parallel batch of task specs across tabs/channels (`--specs`, `--concurrency`, `--mode`, `--reuse-existing`, `--no-launch`, `--timeout`, `--synthetic`) |
| `autopilot` | Toggle persistent background autopilot (`on \| off \| status`, `--mode`, `--no-warm`, `--stop-daemon`) |
| `jobs` | Inspect, wait for, or cancel background autopilot jobs (`list \| status \| wait \| cancel`, `--job-id`, `--timeout`) |
| `usage` | Query bridge invocations, token consumption, AGY savings, and trigger funnel (`bridge-usage`; `--days`, `--today`, `--json`) |
| `handoff` | Extract sanitized `<=24 KiB` `HANDOFF.md` from an AGY brain session (`--from-brain`, `--project`, `--out`) |
| `browser` | Inspect, authorize existing Chrome (`connect`), or manage isolated Chrome CDP profile: `start \| status \| connect \| stop` (`--wait-allow`, `--devtools-active-port-file`, `--cdp-url`) |
| `guard` | Manage `agy-guard`: `status`, `funnel`, `mode`, `browser-policy <existing-only\|existing-first\|warm-pool>`, `everyday <on\|off>`, `install`, `uninstall`, `doctor`, `test-prompt`, `reset-env` |
| `init` / `status` / `unlock` | Initialize 7-folder bus, inspect `LEASE.json`/`MANIFEST.json`, or force-reset `LEASE.json` |
| `pack` / `relay` / `collect` | Explicit multi-step bus lifecycle (`01_INBOX` -> relay -> `02_OUTBOX` -> `03_ARCHIVE`) |
| `pull-doc` / `submit` / `watch` | Pull Export-to-Docs Markdown, submit clipboard/file output, or poll `02_OUTBOX/` |
| `stats` / `analytics` | Print `MANIFEST.json` totals or generate Before/After JSON/Markdown/HTML/`x-thread` reports |
| `mount` / `umount` | Optional `rclone mount --daemon` / unmount helper (`--dir <path>`) |

---

## 7. Troubleshooting

- **`doctor` reports `HTTP 302 -> /sorry/index` or `HTTP 429` (Google anti-bot / CAPTCHA wall)**:
  Google flagged the current proxy/VPN egress IP. Switch to a clean proxy egress node (or wait before retrying) and re-run `agy-bridge doctor`. Never attempt to automate or bypass CAPTCHAs. If needed in your regular Chrome, solve the check manually in the visible browser window.
- **Chrome 147+ "Allow remote debugging" prompt (`authorization_required` / `needs_connect`)**:
  Run `agy-bridge browser connect --wait-allow 60` and **keep the command running** while clicking **Allow** in Chrome. Once authorized, `browser-harness` holds the persistent connection and `agy-bridge browser status` reports `ready_for_relay=true, needs_connect=false`.
- **Unwanted `EgoBrowser` or isolated Chrome windows launching**:
  Pin `agy-bridge guard browser-policy existing-only` (or re-run `./install.sh --browser-policy existing-only`). That forces `reuse_existing=True, no_launch=True` across CLI, autopilot, and MCP, and blocks background `WarmPoolDaemon` launches.
- **Mid-stream timeout while Gemini is still generating**:
  `agy-bridge` extracts any already-streamed Markdown before raising a timeout error and saves non-empty partial output to `bridge_work/02_OUTBOX/<taskId>.partial.md` along with the chat URL. You can:
  1. Re-run with a higher timeout (e.g., `--timeout 300`);
  2. Open the printed `chat_url` in Chrome, let Gemini finish, click **Copy**, and run `agy-bridge submit --task-id <taskId> --clipboard && agy-bridge collect --task-id <taskId>`; or
  3. Click **Export to Docs** and run `agy-bridge pull-doc --task-id <taskId> --latest --collect`.
- **Proxy credentials in logs**:
  `agy-bridge doctor` honors `HTTP_PROXY`, `HTTPS_PROXY`, and `ALL_PROXY`, and automatically redacts any `user:pass@` credentials in diagnostic output.

---

## 8. Security & Privacy Guarantees

- **Strict `task_id` allowlist & path containment**: `_validate_task_id` enforces `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` (blocking `..`, `/`, `\`), and `_ensure_within` verifies every derived path stays inside `bridge_work`.
- **Exclusion & redaction pipeline (`sanitizer.py`)**: Hard-excludes `.git/`, `node_modules/`, `.venv/`, `__pycache__/`, `build/`, `dist/`, `.env*`, `*.pem`, `*.key`, `*adc*.json`, `*rclone.conf*`, `*token*`, model weights (`*.gguf`, `*.safetensors`, `*.pt`, `*.bin`), and binary files. Redacts prefixed env var secrets, Google OAuth refresh tokens (`1//...`), bearer tokens, JWTs, PEM blocks, and telemetry `note` fields before disk or Drive writes.
- **`rclone` argument injection guard & advisory locking**: Rejects leading `-` remote/path arguments and serializes state mutations with `fcntl.flock` on `00_STATE/.bridge.lock`.
- **Fail-closed auth & CAPTCHA boundary**: Detects Google login redirects or anti-bot walls and aborts cleanly so the user signs in manually in the visible browser window. Never bypasses auth or CAPTCHAs.
- **Zero-credential repository & `--synthetic` isolation**: Sensitive directories (`bridge_work/`, `telemetry/`), credentials, and keys are gitignored; smoke tests pass `--synthetic` so production metrics and `x-thread` drafts remain uncontaminated.
- **Offline verification**:
  ```bash
  AGY_BRIDGE_AUTO_WARM=0 AGY_BRIDGE_NO_LAUNCH=1 python3 -B -m unittest discover -s ~/.local/share/agy-gemini-bridge -p "test_*.py" -v
  ```

---

## 9. 中文快速开始 (Chinese Quickstart)

`agy-gemini-bridge` 在本地复用你已打开的 Chrome（`browser-harness` / CDP）与可选 Google Drive 7 目录总线，将大仓库梳理、代码盲审、外部联网调研、Python 沙盒清洗与 Canvas 方案起草卸载至 Web Gemini（或本机 `:11435` 4B 哨兵），让 AGY CLI 每步上下文稳定保持紧凑。

1. **2 分钟零门槛安装与自检**（Linux / macOS 通用，无需 `rclone` 即可本地直通）：
   ```bash
   git clone https://github.com/tomato991/agy-gemini-bridge.git ~/.local/share/agy-gemini-bridge
   cd ~/.local/share/agy-gemini-bridge
   ./install.sh
   agy-bridge doctor
   ```
   - 若检测到你本机已有运行中的 Chrome 或 `browser-harness`，`setup` 会自动写入 `browser_policy = "existing-only"` 与 `auto_warm_daemon = false`，**绝不突兀弹出新浏览器窗口**。
   - 若 `doctor` 提示 Chrome 147+ 需要一次性授权，运行 `agy-bridge browser connect --wait-allow 60` 并在浏览器点击 **Allow**。
2. **首条实测（纯复用现有 Chrome）**：
   ```bash
   agy-bridge run --type research --title "Quickstart smoke" \
     --mode auto --reuse-existing --no-launch --synthetic \
     --instructions "Reply with exactly: BRIDGE_OK"
   ```
3. **跨机 Drive / Gem 固定槽位（可选，需 `rclone`）**：
   使用 `./install.sh --with-drive` 初始化 Drive 总线，在 `https://gemini.google.com` 创建 `AGY-Bridge-Auditor` Gem 并绑定 `AGY_GEMINI_BRIDGE/06_GEM_SLOTS/` 下的 5 个 `.txt` 槽位，即可跨机通过 `pack` -> `pull-doc --latest --collect` / `submit --clipboard` 完成闭环。
   完整中文部署指南、Gem 系统指令、云端定时模板与 4 大场景 SOP 请查阅 [WEB_GEMINI_SETUP_AND_PLAYBOOK.md](WEB_GEMINI_SETUP_AND_PLAYBOOK.md)。

## License

[MIT](LICENSE)
