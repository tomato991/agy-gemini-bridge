# agy-gemini-bridge (v2.3.1)

Pure-Python Google Drive relay and token-reduction bridge connecting local **Antigravity (AGY) CLI/IDE** with **Web Gemini** (Gems, Deep Research, Python sandbox, Canvas, automated `browser-harness` / CDP) and a **local 4B LLM sentinel** (`127.0.0.1:11435`), with verifiable Before/After token-saving telemetry.

- **Zero Node.js runtime required**: Python 3.8+ standard library + `rclone` (Playwright / `browser-harness` are optional and used only for automated Web Gemini channels).
- **Chinese Playbook**: See [WEB_GEMINI_SETUP_AND_PLAYBOOK.md](WEB_GEMINI_SETUP_AND_PLAYBOOK.md) for the full Chinese deployment guide, Gem instructions, Scheduled Actions templates, and 4 offload SOPs.
- **Agent Skill**: Install [skills/agy-gemini-bridge/SKILL.md](skills/agy-gemini-bridge/SKILL.md) to enforce pre-flight offloading across agent sessions.

---

## 1. The Problem & Core Architecture

Reading 3+ large files, exploring whole repositories, running blind code audits, performing web research, analyzing CSV/logs, or iterating long RFCs directly inside AGY CLI inflates input context to **hundreds of thousands of tokens per step**, burning agent quota across multi-turn conversations.

`agy-gemini-bridge` separates **execution quota** (AGY CLI: surgical edits, verification, Git) from **heavy context quota** (Web Gemini Pro/Ultra independent pool + local 4B `0`-cloud-token sentinel) over a 7-folder `rclone` Google Drive relay bus (`gdrive:AGY_GEMINI_BRIDGE`):

```text
+-------------------------------------------------------------------------+
|               AGY CLI / IDE (Surgical Edits, Tests, Git)                |
|  - Gate: >=3 large files (>300 lines) / audits / research -> offload    |
|  - Reads ONLY condensed 03_ARCHIVE/<taskId>/<taskId>.result.md          |
+------------------------------------+------------------------------------+
                                     |
        rclone copy / copyto         | 00_STATE/{LEASE.json,.bridge.lock}
                                     v
+-------------------------------------------------------------------------+
|        7-Folder Google Drive Relay Bus (gdrive:AGY_GEMINI_BRIDGE)       |
|  Local root: ~/.local/share/agy-gemini-bridge/bridge_work               |
|  00_STATE/      PROTOCOL.md, LEASE.json, MANIFEST.json, .bridge.lock    |
|  01_INBOX/      <taskId>.md (sanitized task brief, AGY -> Web read-only)|
|  02_OUTBOX/     <taskId>.result.md (atomic write by return channels)    |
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
 [Cross-Machine Web Gemini]   [Local Browser Relay]       [Local 4B Sentinel]
 - 06_GEM_SLOTS/ Gem binding  - --mode browser-harness    http://127.0.0.1:11435
 - Deep Research                (DOM.setFileInputFiles    <= 10,000 chars guard
 - Python sandbox / Canvas       + activate_tab)          0 cloud tokens
 - Return via:                - --mode cdp
   * Export to Docs -> pull-doc (isolated profile :9222)
   * Copy -> submit --clipboard
```

### Handling Web Gemini's Asymmetric Drive Write Boundary

Web Gemini (`gemini.google.com`) has **strong Drive read** capabilities but **constrained Drive write** capabilities:
1. **Strong Read (`06_GEM_SLOTS/`)**: Google Drive identifies files by immutable File ID rather than path. `agy-bridge pack` updates the 5 `.txt` files under `06_GEM_SLOTS/` in-place via `rclone copyto`, preserving their Drive File IDs. Bind them once to an `AGY-Bridge-Auditor` Gem and every subsequent `pack` refreshes the Gem's context with zero re-uploads.
2. **Constrained Write (Closed Loop)**: Web Gemini cannot write arbitrary `.md`/`.py`/`.json` files into `02_OUTBOX/` via natural language. Every response starts with `# Result: <taskId>` and returns cleanly through one of 4 verified channels:
   - **`pull-doc` (Recommended cross-machine)**: Click **Export to Docs** in Web Gemini, then run `agy-bridge pull-doc --task-id <taskId> --latest --collect` (`rclone lsjson` filtered strictly on Google Docs MIME type + `# Result: <taskId>` header check).
   - **`submit --clipboard`**: Click **Copy**, then run `agy-bridge submit --task-id <taskId> --clipboard && agy-bridge collect --task-id <taskId>`.
   - **`relay --mode browser-harness`**: Existing-Chrome-first daemon automation (`browser-harness` holds the persistent authorized WebSocket connection, never closes your main Chrome, auto-inherits your active `/app` or `/u/<n>/app` account route, foreground-activates only its own task tab with `activate_tab`, uploads attachments sequentially one file at a time across single-file Gemini inputs, stages `.txt` compatibility copies cleaned up in `finally:`, closes only its owned tab, and fails closed without submitting on upload errors; pass `--debug-upload` for sanitized diagnostics).
   - **`relay --mode cdp`**: Direct Chrome CDP automation via `DevToolsActivePort` (Chrome 147+ default profile where `/json/version` may return `404`) or `127.0.0.1:9222`, supporting sequential `--attach` uploads, `--thinking`, and `--reuse-existing` / `--no-launch`.
   - **First-time Chrome 147+ authorization (`browser connect`)**:
     1. Run `agy-bridge browser status` (short read-only probe; does not wait for Allow).
     2. Run `agy-bridge browser connect --wait-allow 60` and **keep the command running** while clicking **Allow** in Chrome (`browser-harness` daemon retains the authorized session for zero-prompt reuse on subsequent runs).
     3. Use `--reuse-existing` (or `--no-launch`) on `relay` to require your running Chrome and forbid launching an isolated browser.
     4. If file upload is blocked/unavailable, `--inline-small-attachment-fallback` is **off by default** and may be enabled explicitly only for a single sanitized UTF-8 text file `<= 32 KiB` (never binaries/exclusions/host paths).

---

## 2. Measured Impact (Dogfooding Snapshot)

Before releasing `v2.2.0`, `agy-gemini-bridge` dogfooded itself on its own codebase across core repository modules:

| Metric | Measured Value |
| :--- | ---: |
| Offloaded Scope | Core Python modules (~200 KB of source) |
| Raw Context Offloaded | ~60K tokens |
| Condensed Audit Report Returned | ~14 KB (~4K tokens) |
| **Context Compression** | **~15x smaller** |
| **Single-Pass Input Saved** | **~55K tokens** |
| Defects Caught | Multiple real defects, all resolved |

All findings from that self-audit were fixed and covered by offline unit tests before tagging `v2.2.0`.

---

## 3. 5-Minute Installation

### Prerequisites
- Linux (or macOS/WSL) with **Python 3.8+**
- **`rclone`** configured with a Google Drive remote named `gdrive` (test with `rclone lsd gdrive:`)
- **Antigravity (AGY) CLI version requirements** (when integrating as an AGY skill / offload gate):

  | Tier | AGY CLI Version | Why It Matters |
  | :--- | :--- | :--- |
  | Standalone CLI (`agy-bridge`) | Not required | `agy-bridge` is a pure-Python tool; `pack`/`relay`/`pull-doc`/`submit`/`collect`/`analytics` work standalone without `agy`. |
  | Minimum recommended (Skill auto-discovery) | **`agy >= 1.5.16`** | Adds cross-tool `~/.agents/skills` auto-discovery, `-r`/`--resume` aliases, live step checklist, and refined Auto mode permissions. On **`< 1.5.16`**, install `SKILL.md` explicitly under `~/.gemini/config/skills/agy-gemini-bridge/`. |
  | Recommended (Full long-task stability) | **`agy >= 1.5.20`** (verified baseline: **`1.5.21`**) | Adds `agy conversations compact/list/clean`, `NotificationTimeoutSeconds` background command wakeups (`1.5.17`), OAuth `401` pre-expiry refresh & `503` stream resume (`1.5.17`), quiet background-session auto-resume (`1.5.19`), strict headless `--conversation` validation (`1.5.20`), and `xhigh`/`max` custom model effort (`1.5.20`). |

  Check and upgrade with `agy --version` and `agy update`. **Important:** already-running CLI sessions stay pinned to their previous binary and startup rules in memory—exit and resume (`agy -r <conversation-id>`) after upgrading `agy` or updating `SKILL.md` / `AGENTS.md`.
- Optional: `browser-harness` daemon or Playwright (`pip install playwright`) for `--mode browser-harness` / `--mode cdp`
- Optional: Local OpenAI-compatible 4B server on `http://127.0.0.1:11435/v1/chat/completions` for `--mode local-llm`

### Install Steps

```bash
# 1. Clone the repository
git clone https://github.com/tomato991/agy-gemini-bridge.git ~/.local/share/agy-gemini-bridge

# 2. Link the portable CLI wrapper into your PATH
mkdir -p ~/.local/bin
ln -sf ~/.local/share/agy-gemini-bridge/bin/agy-bridge ~/.local/bin/agy-bridge

# 3. Verify CLI entrypoint
agy-bridge --help

# 4. Initialize local 7-folder bus and sync 00_STATE/, 05_SCHEDULED/, 06_GEM_SLOTS/ to Drive
agy-bridge init
```

### Optional: Install `systemd --user` Units (30-Min Telemetry + Outbox Watcher)

All templates in `systemd/` use portable `%h/` paths (`%h/.local/bin/agy-bridge`):

```bash
mkdir -p ~/.config/systemd/user
cp ~/.local/share/agy-gemini-bridge/systemd/*.service ~/.config/systemd/user/
cp ~/.local/share/agy-gemini-bridge/systemd/*.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-bridge-telemetry.timer
# Optional background auto-collect daemon:
# systemctl --user enable --now agy-bridge-watch.service
```

### Optional: Install the Agent Skill

On **`agy >= 1.5.16`**, you can install into the cross-tool `~/.agents/skills/` directory (automatically discovered by AGY CLI alongside other compatible agents; `~/.gemini/config/skills/` takes precedence on name collisions). On **`agy < 1.5.16`**, install directly into `~/.gemini/config/skills/`:

```bash
# Universal path (auto-discovered by agy >= 1.5.16)
mkdir -p ~/.agents/skills/agy-gemini-bridge
cp ~/.local/share/agy-gemini-bridge/skills/agy-gemini-bridge/SKILL.md \
  ~/.agents/skills/agy-gemini-bridge/SKILL.md

# Legacy / explicit AGY path (works on all versions, required for agy < 1.5.16)
mkdir -p ~/.gemini/config/skills/agy-gemini-bridge
cp ~/.local/share/agy-gemini-bridge/skills/agy-gemini-bridge/SKILL.md \
  ~/.gemini/config/skills/agy-gemini-bridge/SKILL.md
```

---

## 4. Command Reference

Global flags accepted before or after subcommands: `--bridge-root <dir>`, `--remote <rclone_remote>`, `--no-sync`.

| Command | Purpose & Key Flags |
| :--- | :--- |
| `init` | Initialize 7-folder bus locally and on Drive (`--force` resets state and slots) |
| `status` | Inspect `LEASE.json`, `MANIFEST.json`, `01_INBOX/`, and `02_OUTBOX/` |
| `unlock` | Force-reset `LEASE.json` to `idle` and reset `06_GEM_SLOTS/` (`--reason <text>`) |
| `pack` | Sanitize repo/files/extra-context, acquire lease, write `01_INBOX` + `06_GEM_SLOTS`: `--type {research,architecture,blind-audit,data-analysis,design-canvas,content-draft,scheduled-digest}`, `--title`, `--project`, `--files`, `--diff`, `--extra-context`, `--max-snapshot-kb`, `--model`, `--thinking`, `--instructions`, `--force`, `--synthetic` |
| `relay` | Route task via `--mode {auto,browser-harness,cdp,ego-browser,local-llm,bundle}`, `--task-id`, `--attach`, `--model`, `--thinking`, `--gem-url`, `--reuse-existing`, `--no-launch`, `--wait-allow`, `--upload-timeout`, `--debug-upload`, `--inline-small-attachment-fallback`, `--devtools-active-port-file`, `--timeout`, `--cdp-url`, `--llm-url`, `--llm-model`, `--synthetic` |
| `pull-doc` | Pull Web Gemini Export-to-Docs Google Doc (`rclone lsjson` MIME filter + `# Result: <taskId>` check): `--task-id`, `--doc-name`, `--latest`, `--search-root`, `--allow-unmatched-header`, `--collect`, `--synthetic` |
| `submit` | Atomically write result to `02_OUTBOX/`: `--task-id`, `--clipboard` (X11/Wayland) or `--file <path\|->`, `--synthetic` |
| `collect` | Verify result (`--min-chars`), archive to `03_ARCHIVE/<taskId>/`, update `MANIFEST.json`, reset `06_GEM_SLOTS/`, release `LEASE.json`: `--task-id`, `--synthetic` |
| `watch` | Poll `02_OUTBOX/` and auto-collect completed results: `--once`, `--interval <s>`, `--min-chars`, `--max-cycles`, `--synthetic` |
| `browser` | Inspect, authorize existing Chrome (`connect`), or manage isolated Chrome CDP profile: `start \| status \| connect \| stop` (`--port`, `--wait-allow`, `--devtools-active-port-file`, `--headless`, `--profile-dir`, `--url`, `--cdp-url`) |
| `stats` | Print concise offloaded task and token-savings summary from `MANIFEST.json` |
| `analytics` | Inspect Before/After telemetry, guard funnel readiness & generate reports: `--days <N>`, `--format {json,md,html,x-thread,all}`, `--refresh`, `--init-baseline`, `--force`, `--include-synthetic`, `--html-out <path>` |
| `guard` | Manage `agy-guard`: `status [--workspace PATH]`, `funnel [--since 14d] [--include-synthetic]`, `mode shadow\|enforce\|off [--yes]`, `reset-env --workspace PATH [--yes]` |
| `mount` / `umount` | Optional `rclone mount --daemon` / unmount helper (`--dir <path>`) |

---

## 5. Security & Privacy Guarantees

- **Strict `task_id` allowlist & path containment**: `_validate_task_id` enforces `^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$` (blocking `..`, `/`, `\`), and `_ensure_within` verifies every derived path stays inside `bridge_work`.
- **Exclusion & redaction pipeline (`sanitizer.py`)**: Hard-excludes `.git/`, `node_modules/`, `.venv/`, `__pycache__/`, `build/`, `dist/`, `.env*`, `*.pem`, `*.key`, `*adc*.json`, `*rclone.conf*`, `*token*`, model weights (`*.gguf`, `*.safetensors`, `*.pt`, `*.bin`), and binary files. Applies exclusion + binary checks to `--extra-context`, redacts prefixed env var secrets (e.g., `GEMINI_API_KEY=`, `GOOGLE_CLIENT_SECRET=`, `DB_PASSWORD=`), Google OAuth refresh tokens (`1//...`), bearer tokens, JWTs, PEM blocks, and telemetry `note` fields before disk or Drive writes.
- **`rclone` argument injection guard & advisory locking**: Rejects leading `-` remote/path arguments and serializes state mutations with `fcntl.flock` on `00_STATE/.bridge.lock`.
- **Fail-closed auth & CAPTCHA boundary**: `--mode cdp` and `--mode browser-harness` detect Google login redirects or anti-bot walls and abort cleanly with `WebRelayAuthError` so the user signs in manually in the visible browser window. Never bypasses auth or CAPTCHAs.
- **Zero-credential repository & `--synthetic` isolation**: Sensitive directories (`bridge_work/`, `telemetry/`), credentials, and keys are gitignored; smoke tests pass `--synthetic` so production metrics and `x-thread` drafts remain uncontaminated.
- **Offline verification**:
  ```bash
  python3 -m unittest discover -s ~/.local/share/agy-gemini-bridge -p "test_*.py" -v
  ```
- **Guard plugin notes (`plugins/agy-gemini-bridge`)**: Hook config updates take effect on a new session or CLI/IDE restart; guard funnel events (`telemetry/guard_funnel.jsonl`) are not yet aggregated into `analytics.py`; Codex and Cursor follow soft workspace rules (`AGENTS.md` / `.cursorrules`) without hard tool-gating hooks.

---

## 6. 中文快速开始 (Chinese Quickstart)

`agy-gemini-bridge` 通过 Google Drive 7 目录总线将大仓库梳理、代码盲审、外部联网调研、Python 沙盒清洗与 Canvas 方案起草卸载至 Web Gemini（或本机 `:11435` 4B 哨兵），让 AGY CLI 每步上下文稳定保持紧凑。

- **AGY CLI 版本要求**：纯命令行使用 `agy-bridge` 不依赖 `agy`；若与 AGY CLI 技能自动发现协同，最低推荐 **`agy >= 1.5.16`**（支持 `~/.agents/skills` 自动发现；低于 `1.5.16` 需手动放入 `~/.gemini/config/skills/`），完整稳定体验推荐 **`agy >= 1.5.20`**（实测基线 `1.5.21`，含长回合 OAuth 自动续期、`503` 续传、后台任务静默自唤醒与 `agy conversations compact`）。使用 `agy --version` 检查、`agy update` 升级，并记得**重启已开启的旧会话**（`agy -r <id>`）以加载新版二进制和最新技能。

1. **5 分钟安装与初始化**：
   ```bash
   git clone https://github.com/tomato991/agy-gemini-bridge.git ~/.local/share/agy-gemini-bridge
   mkdir -p ~/.local/bin
   ln -sf ~/.local/share/agy-gemini-bridge/bin/agy-bridge ~/.local/bin/agy-bridge
   agy-bridge init
   ```
2. **一次性绑定 Gem 固定槽位**：在 `https://gemini.google.com` 创建 `AGY-Bridge-Auditor` Gem，挂载 Drive 中 `AGY_GEMINI_BRIDGE/06_GEM_SLOTS/` 下的 5 个 `.txt` 文件（每次 `pack` 通过 `rclone copyto` 原位更新内容且 File ID 不变，无需重复上传）。
3. **打包卸载 -> 一键回流 -> 仅读精炼结论**：
   ```bash
   # 1) 脱敏打包并刷新 06_GEM_SLOTS/
   agy-bridge pack --type blind-audit --title "Audit module" --project <repo> --diff --instructions "Report P0/P1/P2 with line numbers. Start with # Result: <taskId>."

   # 2A) 本机自动直传（browser-harness 或隔离 CDP）
   agy-bridge relay --task-id <taskId> --mode auto
   agy-bridge collect --task-id <taskId>

   # 2B) 跨机 Web Gemini：点击 Export to Docs 后一条命令拉取、校验标题并归档解锁
   agy-bridge pull-doc --task-id <taskId> --latest --collect
   ```
4. **查看前后对比与 X 公开推文草稿**：
   ```bash
   agy-bridge analytics --init-baseline --days 14 --format x-thread
   ```
   完整中文部署指南、Gem 系统指令、云端定时模板与 4 大场景 SOP 请查阅 [WEB_GEMINI_SETUP_AND_PLAYBOOK.md](WEB_GEMINI_SETUP_AND_PLAYBOOK.md)。

## License

[MIT](LICENSE)
