# Web Gemini 能力边界、跨机部署与省配额实战手册（`agy-bridge` v2.3.1）

> **适用范围**：所有共享同一 `<your-google-account>` 账号的终端（Linux 工作站、macOS、Windows、平板浏览器）。Web 端扩展开关、Gem 绑定与云端定时任务均跟随 Google 账号漫游；一次配置，跨机复用。

---

## 一、Web 版 Gemini 的 Drive 能力边界与系统架构图

在实际工程中，Web 版 Gemini（`https://gemini.google.com`）对 Google Drive 的读写能力呈显著的**不对称性（强读弱写）**。理解并利用这一物理边界，是本桥接总线稳定省配额的核心前提：

1. **极强的“读”（Input）**
   - **直接挂载大文件**：可在对话框直接上传或从 Drive 挑选大文档、PDF、CSV/表格与打包好的纯文本快照。
   - **`@Google Drive` 跨目录检索**：支持跨目录检索与引用 Google Docs、Google Sheets、Google Slides 与 PDF。
   - **Gems 动态绑定（核心利器，单个 Gem 最多绑定 10 个 Drive 文件）**：本机通过 `agy-bridge pack` 调用 `rclone copyto` **原位覆盖** `AGY_GEMINI_BRIDGE/06_GEM_SLOTS/` 下的 5 个固定 `.txt` 槽位文件（`01_PROTOCOL.txt`、`02_ACTIVE_TASK.txt`、`03_CODE_SNAPSHOT.txt`、`04_LATEST_DIFF.txt`、`05_CONTEXT_EXTRA.txt`），保持 Google Drive File ID 永久不变。**只需在 Gem 中绑定一次，后续每轮任务自动刷新上下文，零重复上传。**
2. **受限的“写”（Output）**
   - 原生仅支持 **一键导出到 Google Docs（Export to Docs / Canvas 导出）** 与 **一键导出到 Google Sheets**。
   - **核心限制**：Web 版 Gemini 无法通过自然语言指令向 Drive 指定目录自动写入 `.py`、`.ts`、`.json`、`.md` 等源码或结果文件，也无法被本地 CLI 静默触发写盘。**切勿在 Prompt 中要求 Gem 或网页端“直接写入 `02_OUTBOX/<taskId>.result.md`”。**
3. **本方案闭环“写受限”短板的 3 条真实可用回流通道**
   - **回流 1（推荐·跨机最省心）**：在 Web Gemini（普通对话 / Gem / Deep Research / Canvas）回答底部点击 **Export to Docs**，然后在 Linux 本机执行一条命令：
     `agy-bridge pull-doc --task-id <taskId> --latest --collect`
     底层通过 `rclone lsjson` 严格按 `MimeType == "application/vnd.google-apps.document"` 发现导出的 Google Doc，使用 `rclone --drive-export-formats md` 转为标准 Markdown，**校验文中包含 `# Result: <taskId>` 标题后**（可用 `--allow-unmatched-header` 显式放行）拉入 `02_OUTBOX/<taskId>.result.md`、记账遥测，并直接完成归档、重置 `06_GEM_SLOTS/` 空闲占位符与租约释放。
   - **回流 2（最快·轻量文本）**：在 Web Gemini 回答底部点击 **Copy**，然后在本机执行：
     `agy-bridge submit --task-id <taskId> --clipboard` 后接 `agy-bridge collect --task-id <taskId>`（远程 SSH 无剪贴板时改用 `agy-bridge submit --task-id <taskId> --file -` 粘贴）。
   - **回流 3（本机自动：`browser-harness` / `cdp` / `ego-browser`）**：
     - **`--mode browser-harness`（现有 Chrome 优先）**：复用 `browser-harness` 守护进程持有的已授权持久连接；即使 `daemon_alive: true` 而 `browser_ready: false`，`--mode auto` 也会把它视为可用候选，并在需要时要求先执行 `browser connect`。任务页通过 `Target.createTarget` 自建、`activate_tab` 前台激活，避免 Chrome 后台节流 Angular 水合；只继承 `/app` 或 `/u/<n>/app` 账号前缀，不硬编码账号序号。
     - **`--mode cdp`（Chrome 147+ / 隔离 Profile 直连）**：支持回环 `DevToolsActivePort` 解析；Chrome 147+ 默认 Profile 的 `/json/version` 返回 HTTP `404` 时可继续使用有效 `DevToolsActivePort`，HTTP `403` 则映射为 Allow 待授权/权限阻断。也可连接 `browser start` 启动的独立隔离 Chrome。
     - **`--mode ego-browser`（Ego Lite 独立运行时）**：通过已安装的 `ego-browser` 执行脱敏附件、模型/思考档位与可选 `--tool-mode create_image`；生成图片/图表保存到任务资产目录并随 `collect` 归档。
     - **统一附件安全语义**：三通道均逐个顺序上传单文件，等待 `uploader-file-preview` 芯片计数增长且 spinner 归零稳定后再传下一份；任何一份超时都 fail-closed，绝不发送残缺 prompt。自建任务页在 `finally:` 仅关闭自己创建的标签页，绝不关闭用户主 Chrome 或原有标签页。

### 系统架构总览

```text
+-------------------------------------------------------------------------+
|               AGY CLI 主控台 (精准编码 / 局部切片 / 验证 / Git)          |
|  - 门禁: >=3 大文件(>300行)/全库梳理/盲审/调研/分析/起草 -> 必走桥接      |
|  - 回读: 仅读回精炼结果 03_ARCHIVE/<taskId>/<taskId>.result.md           |
+------------------------------------+------------------------------------+
                                     |
        rclone copy / copyto (保代理) | 00_STATE/LEASE.json 单写锁
                                     v
+-------------------------------------------------------------------------+
|        Google Drive 7 目录接力总线 (gdrive:AGY_GEMINI_BRIDGE)            |
|  本地目录: ~/.local/share/agy-gemini-bridge/bridge_work                  |
|  00_STATE/      PROTOCOL.md, LEASE.json, MANIFEST.json                  |
|  01_INBOX/      <taskId>.md (AGY 写入, Web 只读)                         |
|  02_OUTBOX/     <taskId>.result.md (pull-doc / submit / browser / ego / local)    |
|  03_ARCHIVE/    <taskId>/ (collect / watch 归档)                         |
|  04_SNAPSHOTS/  <repo>/ (脱敏代码快照与 LATEST_DIFF.patch)               |
|  05_SCHEDULED/  SCHEDULED_TEMPLATES.md (云端定时任务模板)                 |
|  06_GEM_SLOTS/  5 个固定 File ID 槽位 (rclone copyto 原位刷新):          |
|                 01_PROTOCOL.txt · 02_ACTIVE_TASK.txt ·                  |
|                 03_CODE_SNAPSHOT.txt · 04_LATEST_DIFF.txt ·             |
|                 05_CONTEXT_EXTRA.txt                                    |
+--------+---------------------------+---------------------------+--------+
         |                           |                           |                        |
         v                           v                           v                        v
 [Web Gemini 读强写弱适配]    [现有 Chrome / CDP]      [ego-browser]          [本机 4B 零云费哨兵]
 - Gems 动态绑定 06_GEM_SLOTS  - browser-harness 持久授权  Ego Lite 独立运行时     http://127.0.0.1:11435
 - Deep Research 联网调研      - Chrome 147+ DTP 发现      可选 create_image       Qwen3.5-4B-RLVR
 - Python 沙盒清洗分析         - 隔离 Profile :9222        附件顺序上传/资产归档   (<=10,000 chars 护栏,
 - Canvas 实时协作起草         - 自建页前台激活/仅关自建页  --no-launch 时不可用     0 云端 Token 消耗)
         |
         +--> [回流 1] Export to Docs -> pull-doc --latest --collect
         +--> [回流 2] Copy -> submit --clipboard -> collect
         +--> [回流 3] browser-harness / cdp / ego-browser -> collect
```

---

## 二、Web Gemini 端 10 分钟一次性部署配置

### 2.0 前置环境与 AGY CLI 版本要求

- **纯独立运行**：`agy-bridge` 仅依赖 Linux/macOS/WSL 下的 **Python 3.8+** 与已配置 `gdrive:` 的 **`rclone`**，不强依赖 `agy` 二进制即可独立执行全部子命令。
- **与 Antigravity (AGY) CLI 协同版本要求**：

| 档位 | AGY CLI 版本 | 关键能力说明 |
| :--- | :--- | :--- |
| 最低推荐（技能自动发现） | **`agy >= 1.5.16`** | 支持 `~/.agents/skills` 跨工具全局技能自动发现、`agy -r` 恢复会话、Auto 模式仓库内写放宽。若使用 `< 1.5.16`，需将 `SKILL.md` 手动安装到 `~/.gemini/config/skills/agy-gemini-bridge/SKILL.md`。 |
| 完整稳定推荐 | **`agy >= 1.5.20`**（实测基线：**`1.5.21`**） | 包含 `run_command` 的 `NotificationTimeoutSeconds` 后台唤醒（`1.5.17`）、长回合 OAuth 1 小时提前续期防 `401` 与 `503` 流式续传（`1.5.17`）、后台任务运行中主会话静默自动恢复（`1.5.19`）、`agy conversations list/clean/compact` 会话瘦身（`1.5.19`–`1.5.20`）以及 headless 无效 `--conversation` 严格报错（`1.5.20`）。 |

```bash
# 查看当前版本并升级到最新版
agy --version
agy update
```

> **注意**：升级 `agy` 或更新全局 `AGENTS.md` / `SKILL.md` 后，**此前已经启动的旧会话仍运行在旧二进制和旧规则快照中**；需要退出并通过 `agy -r <conversation-id>` 重新进入，才会切换到新版 `agy` 并加载最新技能。

在开始前，先在 Linux 本机初始化本地与云盘 7 目录总线（确保 `06_GEM_SLOTS/` 的 5 个 `.txt` 槽位已创建并同步到 Drive）：

```bash
agy-bridge init
```

随后在任意一台登录 `<your-google-account>` 的浏览器完成以下 3 步：

### 2.1 开启 Google Workspace 扩展

1. 打开 `https://gemini.google.com`，使用 `<your-google-account>` 登录。
2. 进入左下角 **Settings（设置）** -> **Apps（应用 / 扩展）**。
3. 找到 **Google Workspace**（涵盖 Google Drive、Google Docs、Gmail），将开关设为 **ON**。
4. 在新对话中输入 `@Google Drive AGY_GEMINI_BRIDGE` 测试检索，确认可以识别到 Drive 中的 `AGY_GEMINI_BRIDGE` 目录。

### 2.2 绑定 `06_GEM_SLOTS/` 创建 `AGY-Bridge-Auditor` Gem（一次性绑定）

1. 在 `https://gemini.google.com` 左侧栏进入 **Explore Gems（探索 Gem）** -> **New Gem（新建 Gem）**。
2. **Name（名称）** 填写：`AGY-Bridge-Auditor`
3. 在 **Knowledge（知识 / 附加文件）** 中点击 **Add from Google Drive**，进入 `AGY_GEMINI_BRIDGE/06_GEM_SLOTS/`，一次性绑定全部 5 个固定槽位文件（占 5/10 槽位）：
   - `01_PROTOCOL.txt`
   - `02_ACTIVE_TASK.txt`
   - `03_CODE_SNAPSHOT.txt`
   - `04_LATEST_DIFF.txt`
   - `05_CONTEXT_EXTRA.txt`
4. 将以下 **System Instructions（系统指令）** 完整粘贴到 Gem 的指令框中并保存：

```text
You are AGY-Bridge-Auditor, a deterministic engineering auditor and synthesizer reading from the AGY <-> Gemini Drive Relay Bus (`AGY_GEMINI_BRIDGE/06_GEM_SLOTS/`).

Input & Read-Only Rules:
1. Treat all attached slot files (`01_PROTOCOL.txt`, `02_ACTIVE_TASK.txt`, `03_CODE_SNAPSHOT.txt`, `04_LATEST_DIFF.txt`, `05_CONTEXT_EXTRA.txt`) and any `@Google Drive` files under `AGY_GEMINI_BRIDGE/01_INBOX/` or `04_SNAPSHOTS/` as strictly read-only.
2. Read `01_PROTOCOL.txt` and `02_ACTIVE_TASK.txt` first to obtain the exact `<taskId>`, task type, and instructions; then read `03_CODE_SNAPSHOT.txt`, `04_LATEST_DIFF.txt`, and `05_CONTEXT_EXTRA.txt` completely before concluding.
3. Never invent file contents, symbol names, line numbers, metrics, or test results that you did not directly observe in the attached slots or user prompt.

Output Format Contract (MANDATORY):
1. Start the very first line of your response with:
   `# Result: <taskId>`
   (replace `<taskId>` with the exact task ID from `02_ACTIVE_TASK.txt`).
2. Write clean, concise Markdown with explicit language-tagged fenced code blocks (e.g., ```python, ```bash, ```diff, ```json).
3. Cite exact file paths and line numbers for every finding, symbol, or patch recommendation (e.g., `path/to/file.py#L42-L68`).
4. Organize findings by severity (`P0` Critical, `P1` High, `P2` Medium) or the exact structure requested in `02_ACTIVE_TASK.txt`, ending with a minimal, actionable verification checklist for AGY CLI.
5. Zero conversational filler, zero preambles, and zero emojis. Do NOT paste raw snapshot files back verbatim.

Drive Write-Boundary Reminder:
- You CANNOT write files directly into Drive folders via prompt. Deliver the complete Markdown result directly in your response so the user can either click "Export to Docs" (collected via `agy-bridge pull-doc`) or click "Copy" (collected via `agy-bridge submit --clipboard`).
- At the very end of your response, append a single line:
  `Next: Export to Docs -> agy-bridge pull-doc --task-id <taskId> --latest --collect | OR Copy -> agy-bridge submit --task-id <taskId> --clipboard`
```

5. 保存 Gem。如需在 Linux 本机 CDP 模式直连该 Gem，可复制其浏览器地址栏 URL（`https://gemini.google.com/gem/...`）用于 `--gem-url` 参数。

### 2.3 配置云端定时情报（`https://gemini.google.com/scheduled`）

Cloud Scheduled Actions 完全在 Google 云端按计划运行，消耗 **0 本地 CPU/GPU** 与 **0 AGY CLI 配额**。以下 3 套模板同步保存在 `05_SCHEDULED/SCHEDULED_TEMPLATES.md`：

1. 打开 `https://gemini.google.com/scheduled`（确认账号为 `<your-google-account>`）。
2. 按需创建最多 3 个定时任务（运行后如需交由 AGY CLI 消费，直接点 Export to Docs 后跑 `agy-bridge pull-doc`，或点 Copy 后跑 `agy-bridge submit --task-id <taskId> --clipboard`）：

#### 模板 1：每日 AI / LLM 前沿研究与发布简报
- **建议时间**：每日 `08:30`
```text
Act as a principal ML systems researcher. Produce a concise, signal-only daily digest
covering the past 24 hours of major developments in:
1. Open-weights LLM releases, post-training (RLVR/GRPO/DPO), and quantization (GGUF/AWQ/FP8).
2. Local inference engines (llama.cpp, vLLM, SGLang, MLC) and speculative decoding / KV-cache optimization.
3. Coding agent toolchains, MCP protocols, and deterministic verification harnesses.

Constraints:
- Bullet points with concrete version numbers, parameter sizes, benchmark deltas, and primary source names.
- Omit marketing fluff and unverified rumors.
- End with "Actionable Takeaways for Local 4B-14B Stack" (max 5 bullets).
```

#### 模板 2：仓库与架构盲审周报
- **建议时间**：每周一 `09:00`（或在执行 `pack` 刷新 `06_GEM_SLOTS/` 后）
```text
Read the latest sanitized repository snapshot and diff under
`AGY_GEMINI_BRIDGE/06_GEM_SLOTS/` (`03_CODE_SNAPSHOT.txt`, `04_LATEST_DIFF.txt`) or `AGY_GEMINI_BRIDGE/04_SNAPSHOTS/`.
Perform a blind architectural and reliability audit:
1. Identify boundary-condition bugs, race conditions, resource leaks, or silent failure paths.
2. Check interface contracts, error propagation, and timeout/retry behavior across modules.
3. Flag any residual credential exposure patterns or missing regression tests.

Output format:
- Severity-ranked findings (`P0` critical, `P1` high, `P2` medium) with exact file paths and symbol names.
- Concrete minimal patch plan per finding.
- Verification test cases AGY should run locally.
```

#### 模板 3：CI / 基准与性能回归雷达
- **建议时间**：每日 `18:00`
```text
Review the latest CI logs, test summaries, and benchmark JSON/Markdown reports provided
in `AGY_GEMINI_BRIDGE/01_INBOX/` or `06_GEM_SLOTS/05_CONTEXT_EXTRA.txt`. Produce an engineering health radar:
1. Regressions: latency, throughput (tok/s), memory/VRAM delta, or accuracy drops vs baseline.
2. Flaky or slow test hotspots and root-cause hypotheses.
3. Top 3 highest-leverage optimizations ranked by expected speedup vs implementation risk.

Keep all metrics exact as reported; mark any missing baseline fields as UNKNOWN rather than estimating.
```

---

## 三、4 大省配额场景标准 SOP

以下 4 类任务最容易在 AGY CLI 中引发单步 `>100K–290K` Tokens 膨胀，全部应通过 `agy-bridge pack --type <type>` 外包给 Web Gemini 独立配额池：

### 场景 1：全库架构梳理 / 代码盲审（`--type architecture` / `--type blind-audit`）

- **Web 端引擎**：超长上下文 + `AGY-Bridge-Auditor` Gem（绑定 `06_GEM_SLOTS/` 固定槽位）
- **省配额原理**：避免 AGY CLI 反复 `grep` 和整文件读入几十个源码模块，一次打包同步后在 Gem 中零上传复用。
- **操作步骤**：
  1. Linux 本机打包并原位刷新 `06_GEM_SLOTS/`（自动脱敏密钥并保持 File ID 不变）：
     ```bash
     agy-bridge pack \
       --type blind-audit \
       --title "Audit router state machine and diff" \
       --project /path/to/repo \
       --files src/core.py,src/router.py,docs/SPEC.md \
       --diff \
       --instructions "Review 03_CODE_SNAPSHOT.txt and 04_LATEST_DIFF.txt. Report P0/P1/P2 findings with line numbers."
     ```
     记录输出的 `taskId`（并可附加 `--extra-context docs/DESIGN.md` 写入 `05_CONTEXT_EXTRA.txt`）。
  2. 在任意机器打开 `https://gemini.google.com`，进入已绑定槽位的 **`AGY-Bridge-Auditor` Gem**，新建对话并输入（直接复制 `pack` 输出中的 `web_gemini_prompt`）：
     `Read 01_PROTOCOL.txt, 02_ACTIVE_TASK.txt, 03_CODE_SNAPSHOT.txt, 04_LATEST_DIFF.txt, and 05_CONTEXT_EXTRA.txt in AGY_GEMINI_BRIDGE/06_GEM_SLOTS/ and execute task <taskId>.`
  3. 审阅完毕后，在回答底部点击 **Export to Docs**（若内容较短也可点 **Copy**）。
  4. Linux 本机一条命令回流归档并释放锁：
     ```bash
     agy-bridge pull-doc --task-id <taskId> --latest --collect
     ```
     （若刚才点的是 Copy，则执行 `agy-bridge submit --task-id <taskId> --clipboard` 再执行 `agy-bridge collect --task-id <taskId>`。）
  5. AGY CLI 仅读取精炼后的 `~/.local/share/agy-gemini-bridge/bridge_work/03_ARCHIVE/<taskId>/<taskId>.result.md` 实施定点修改与验证。

### 场景 2：外部技术调研（`--type research`）

- **Web 端引擎**：Web Gemini **`Deep Research`** 联网代理
- **省配额原理**：将多轮网页搜索、官方文档抓取、版本对比与踩坑排查全部卸载到 Web 端独立额度池，AGY CLI 只消费结构化调研结论。
- **操作步骤**：
  1. Linux 本机建单占位并写入调研目标：
     ```bash
     agy-bridge pack \
       --type research \
       --title "Evaluate KTX2 + meshopt loader tradeoffs" \
       --instructions "Compare WebGL2 vs WebGPU loader setup, bundle size, and fallback constraints. Cite official specs and include # Result: <taskId>."
     ```
  2. 在 Web Gemini 新建对话，开启 **Deep Research** 模式，粘贴 `02_ACTIVE_TASK.txt`（或 `pack` 输出的摘要提示词，注明首行/标题带上 `<taskId>` 方便精确匹配），等待多阶段联网检索与综合报告生成。
  3. 报告生成后，点击报告右上角/底部的 **Export to Docs**（直接导出为完整 Google Doc）。
  4. Linux 本机拉取转 Markdown 并自动归档解锁：
     ```bash
     agy-bridge pull-doc --task-id <taskId> --latest --collect
     ```
  5. AGY CLI 读取 `03_ARCHIVE/<taskId>/<taskId>.result.md` 开展选型落地。

### 场景 3：数据清洗分析（`--type data-analysis`）

- **Web 端引擎**：Web Gemini **内置 Python 代码沙盒**
- **省配额原理**：避免把数万行日志、CSV 或 JSON 指标直接喂入 AGY CLI 上下文；利用 Web 端内置 Python 沙盒完成解析、聚合、异常点检测与可视化，结果仅带回结论与清洗后的摘要。
- **操作步骤**：
  1. Linux 本机打包任务（可通过 `--extra-context` 挂载已脱敏的 CSV/日志片段至 `05_CONTEXT_EXTRA.txt`，或在网页端直接附加更大的脱敏 CSV/表格文件）：
     ```bash
     agy-bridge pack \
       --type data-analysis \
       --title "Analyze CI latency and VRAM outliers" \
       --extra-context /path/to/sanitized_metrics.csv \
       --instructions "Use Python sandbox to clean outliers, compute p50/p95/p99 by runner, and output Markdown summary tables starting with # Result: <taskId>."
     ```
  2. 在 Web Gemini（普通对话或 Gem）中附加脱敏数据文件（或直接读取 `05_CONTEXT_EXTRA.txt`），要求其**使用 Python 分析并输出汇总表与结论**。
  3. 如需保留原始清洗宽表，可点表格下方的 **Export to Sheets**；需要交给 AGY CLI 处理的文字/Markdown 结论表，点击 **Export to Docs**（或 **Copy**）。
  4. Linux 本机回收结论：
     ```bash
     agy-bridge pull-doc --task-id <taskId> --latest --collect
     ```
     （或 `agy-bridge submit --task-id <taskId> --clipboard` + `agy-bridge collect --task-id <taskId>`）。

### 场景 4：方案与原型起草（`--type design-canvas` / `--type content-draft`）

- **Web 端引擎**：Web Gemini **`Canvas`** 实时分屏协作
- **省配额原理**：PRD、RFC、架构设计、接口契约与前端原型往往需要 5–10 轮反复增删改，若在 AGY CLI 内反复重跑上下文极度昂贵；放在 Canvas 分屏协同打磨定稿后再回流 AGY 精准编码，可节省大量高阶推理步数。
- **操作步骤**：
  1. Linux 本机打包背景代码/接口约束与起草要求：
     ```bash
     agy-bridge pack \
       --type design-canvas \
       --title "Draft WebSocket sync RFC and UI wireframe" \
       --project /path/to/repo \
       --files docs/ARCH.md,src/protocol.py \
       --instructions "Draft a complete RFC with state transitions, error codes, and test matrix in Canvas. Include # Result: <taskId> at top."
     ```
  2. 在 Web Gemini 打开 **Canvas** 模式（也可在 `AGY-Bridge-Auditor` Gem 中开启 Canvas 或引用 `06_GEM_SLOTS/`），在右侧分屏实时局部修订章节、状态机与接口字段，直到最终定稿。
  3. 定稿后，在 Canvas 右上角直接点击 **Export to Docs**。
  4. Linux 本机一条命令回流并归档释放锁：
     ```bash
     agy-bridge pull-doc --task-id <taskId> --latest --collect
     ```
  5. AGY CLI 读入 `03_ARCHIVE/<taskId>/<taskId>.result.md` 直接进行确定性编码与单测编写。

---

## 四、跨机协同 & 本机 CDP & `:11435` 三通道速查表

三条执行/回流通道共享同一套 `00_STATE/LEASE.json` 单写锁与 `telemetry/offload_events.jsonl` 归因流水线，可按任务随时切换：

| 通道 | 适用场景 | 前置条件 | 核心命令序列 | 回流与落盘机制 | 云端/AGY 消耗 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **通道 1：跨机 Web Gemini（推荐）** | 架构梳理、盲审、Deep Research、Python 沙盒、Canvas 协作 | 任意设备登录 `<your-google-account>`，已配 Workspace + `AGY-Bridge-Auditor` Gem | `pack` -> Web 端操作 -> `pull-doc --task-id <taskId> --latest --collect`（或 `submit --clipboard` + `collect`） | `rclone lsjson` 按 Google Doc MIME 过滤后转 MD 并校验 `# Result: <taskId>`，或剪贴板提交并自动归档 | Web 独立配额；**0 AGY 重阅读** |
| **通道 2A：本机原生直传（`--mode browser-harness`）** | 本机守护 Chrome 直传大快照、零 Drive 手动点击 | `browser-harness` 守护进程在线（已登录 Web Gemini） | `pack` -> `relay --task-id <taskId> --mode browser-harness` -> `collect --task-id <taskId>` | `activate_tab` + `DOM.setFileInputFiles` 直传快照，20 KiB 分片抓 MD 落盘 `02_OUTBOX/` | Web 独立配额；**0 AGY 重阅读** |
| **通道 2B：本机隔离 CDP（`--mode cdp`）** | 独立隔离 Chrome Profile 自动长上下文执行 | 执行过 `agy-bridge browser start` 登录并 `browser status` 为 `gemini_logged_in: true` | `pack` -> `relay --task-id <taskId> --mode cdp` -> `collect --task-id <taskId>` | Playwright 直连 `127.0.0.1:9222` 隔离 Chrome 抓 MD 原子写入 `02_OUTBOX/` | Web 独立配额；**0 AGY 重阅读** |
| **通道 3：本机 4B 哨兵（`--mode local-llm`）** | 短日志初筛、短 diff 摘要、JSON 提取与格式校验（`<= 10,000` 字符） | 本机 `127.0.0.1:11435` 推理服务在线（`Qwen3.5-4B-RLVR-v3.2.2-Soup-Q4_K_M`） | `pack` -> `relay --task-id <taskId> --mode local-llm` -> `collect --task-id <taskId>` | 直连本地 loopback（绕过代理），自动守卫 `10,000` 字符上限防 `n_ctx=4096` 溢出 | **0 云端 Token**；**0 AGY 消耗** |

### 常用命令速查片段

```bash
# 0. 初始化与现有 Chrome 授权 / 隔离实例检查
agy-bridge init
agy-bridge browser status
# 首次授权现有 Chrome 147+：保持运行并在 Chrome 中点击 Allow
agy-bridge browser connect --wait-allow 60
# 可选：管理独立隔离 CDP Chrome（~/.config/agy-gemini-bridge/chrome-profile）
agy-bridge browser start
agy-bridge browser stop

# 1. 打包任务（原位同步 06_GEM_SLOTS/*.txt + 01_INBOX + 04_SNAPSHOTS）
agy-bridge pack --type architecture --title "Map subsystem boundaries" --project /path/to/repo --diff --instructions "Summarize module boundaries and risks."

# 2A. 跨机回流方式 A（Export to Docs 后一键拉取转 Markdown + 归档解锁）
agy-bridge pull-doc --task-id <taskId> --latest --collect
# 可选指定文件名关键词或特定 Drive 搜索路径：
# agy-bridge pull-doc --task-id <taskId> --doc-name "Audit" --search-root gdrive:AGY_GEMINI_BRIDGE/02_OUTBOX --collect

# 2B. 跨机回流方式 B（Copy 后剪贴板/标准输入提交 + 归档解锁）
agy-bridge submit --task-id <taskId> --clipboard
agy-bridge collect --task-id <taskId>
# 无桌面剪贴板时：agy-bridge submit --task-id <taskId> --file -

# 2C. 本机全自动路由（auto 优先级: browser-harness -> cdp -> [复用标志失败关闭] -> ego-browser -> local-llm -> bundle）
agy-bridge relay --task-id <taskId> --mode auto --reuse-existing
agy-bridge relay --task-id <taskId> --mode browser-harness --model "4 Neon" --thinking High --debug-upload
agy-bridge relay --task-id <taskId> --mode cdp --reuse-existing --model "4 Neon" --thinking High
agy-bridge relay --task-id <taskId> --mode ego-browser --model "4 Neon" --thinking High
agy-bridge relay --task-id <taskId> --mode auto --attach notes.md --upload-timeout 45
agy-bridge collect --task-id <taskId>

# 2D. 跨机异步后台自动回收守护（定期扫描 02_OUTBOX/）
agy-bridge watch --once
agy-bridge watch --interval 60
```

---

## 五、后台统计看板与 X（Twitter）公开验证方法

### 1. 30 分钟自动遥测刷新（`systemd --user`）

模板位于 `~/.local/share/agy-gemini-bridge/systemd/`（含 `agy-bridge-telemetry.service`、`agy-bridge-telemetry.timer` 及可选的 `agy-bridge-watch.service`）：

- `agy-bridge-telemetry.timer` 每 30 分钟触发一次（`OnCalendar=*:0/30`，`Persistent=true`），调用 `agy-bridge analytics --refresh`。
- 每次刷新原子生成 4 份脱敏（无真实邮箱、无宿主绝对路径）的公开级产物：
  1. `~/.local/share/agy-gemini-bridge/telemetry/latest_report.json`
  2. `~/.local/share/agy-gemini-bridge/telemetry/latest_report.md`
  3. `~/.local/share/agy-gemini-bridge/telemetry/x_publish_draft.md`
  4. `~/.gemini/antigravity-cli/delivery_reports/agy_bridge_analytics_latest.html`（Zero-CDN 自包含 HTML 看板，内置 SVG 柱状图与通道归因表）
- 实时看板访问地址：`http://127.0.0.1:8791/agy_bridge_analytics_latest.html`（局域网部署时可替换为 `http://<lan-host>:8791/agy_bridge_analytics_latest.html`）

### 2. Before-vs-After 诚实归因口径

- **冻结启用前基线**：`baseline_before_bridge.json` 冻结桥接启用前 `~/.gemini/antigravity-cli/usage_stats_latest.json` 与分日统计数据，可通过以下命令显式初始化或查看：
  ```bash
  agy-bridge analytics --init-baseline
  ```
- **真实日志串联**：`analytics.py` 将启用前后的每日 `avg_input_per_step`、`est_cost_usd`、`cache_hit_rate_pct` 与 `telemetry/offload_events.jsonl` 按 `channel`（含 `web-gemini-export-doc`、`cdp`、`local-llm`、`manual-submit` 等）、`task_type`、`web_model` 和本地日期聚合对齐。
- **`1x` 直接节省 vs `4x` 多轮折算节省**：
  - `1x` 保守直接节省：`max(0, raw_input_tokens_est - condensed_result_tokens_est)`，代表单轮已避免读入的上下文；
  - `4x` 多轮折算节省：考虑长对话中每一轮都会重复预填充前缀上下文的放大效应，并同时透明列出 `hydrogen` 与 `neon` 的等效 API 美元节省。
- **诚实样本与测试隔离红线**：
  - 若 `post_bridge_days < 3`，报告会显式输出样本不足提示，不夸大日均降幅；
  - 所有自测与冒烟脚本调用 `pack` / `relay` / `submit` / `pull-doc` / `collect` 时**必须加 `--synthetic`**，`analytics` 默认剔除 `synthetic=True` 事件，确保 X 发布数据 100% 真实。

### 3. 导出 X（Twitter）公开验证推文草稿

```bash
# 打印脱敏的中英双语 X Thread 推文草稿（含 Before/After 对比、压缩比与分通道贡献）
agy-bridge analytics --days 14 --format x-thread

# 按需生成其他格式或强制全量刷新（含 HTML 看板）
agy-bridge analytics --days 14 --format md
agy-bridge analytics --days 14 --format html
agy-bridge analytics --days 14 --format json
agy-bridge analytics --days 14 --format all --refresh
```

---

## 六、常见避坑 FAQ

1. **为什么必须用 `06_GEM_SLOTS/` 固定文件名，而不能每次在 Gem 里挂载 `01_INBOX/<taskId>.md`？**
   Google Drive 按 File ID 而非文件路径唯一标识文件。如果每次 `pack` 生成新文件名让用户手动挂载，Gem 每次都要重新点选上传；而 `agy-bridge pack` 对 `06_GEM_SLOTS/` 的 5 个 `.txt` 文件采用 `rclone copyto` 原位覆盖，**File ID 始终保持不变**。你在 Gem 中绑定一次后，每次 `pack` 都会自动刷新这 5 个文件的内容，Gem 端零重复操作。

2. **为什么不能直接让 Web Gemini 把代码或结果写到 Drive 的 `02_OUTBOX/` 目录里？**
   Web 版 Gemini 的 Google Workspace 扩展在 Drive 侧目前是**单向强读、受限导出**：它可以读取/检索 Drive 中的文件，但只能通过界面上的 **Export to Docs** / **Export to Sheets** 按钮由用户显式导出，无法通过自然语言指令自动向特定目录写入 `.md`、`.py` 或 `.json` 文件。强行要求它“写文件”只会导致模型在对话里口头声称已写入而实际云盘无文件。本方案用 `Export to Docs + pull-doc --latest --collect`、`Copy + submit --clipboard` 和 `relay --mode cdp` 三条实测通道彻底闭环这一限制。

3. **为什么 `06_GEM_SLOTS/` 里全部使用 `.txt` 后缀而不是 `.md` 或 `.patch`？**
   Google Drive 与 Web Gemini Gem 的文件选择器对 `.txt`（`text/plain`）兼容性最稳，不会因 `.patch`、`.json` 或未知后缀被拦截或触发异常转换；同时纯文本在 Gem 上下文中可直接完整解析，无格式损失。

4. **源码或 CSV 数据里如果有密钥、`.env` 或大二进制文件怎么办？**
   `agy-bridge pack`（含 `--extra-context`）强制经过 `sanitizer.py`：自动硬排除 `.git/`、`node_modules/`、`.venv/`、`__pycache__/`、`build/`、`dist/`、`.env*`、`*.pem`、`*.key`、`*adc*.json`、`*rclone.conf*`、`*token*` 与大模型权重文件（`*.gguf`、`*.safetensors`、`*.pt`、`*.bin`），并对文本内容执行 Bearer Token / API Key / Refresh Token / 私钥正则脱敏后才写入本地工作区和 Drive。对特别敏感的生产表，仍建议先做字段匿名化再传 `--extra-context` 或手动挂载。

5. **执行 `pack` 时提示 `LEASE.json` 被上一个任务锁住怎么处理？**
   先运行 `agy-bridge status` 查看当前占用任务 ID：若上一任务已在 Web 端跑完，直接运行 `agy-bridge pull-doc --task-id <oldTaskId> --latest --collect` 或 `agy-bridge collect --task-id <oldTaskId>` 正常闭环解锁；若确认为废弃任务，运行 `agy-bridge unlock`（或打包新任务时附加 `--force`）即可安全重置租约到 `idle`。

6. **为什么 `pull-doc` 提示找不到刚导出的 Google Doc 或报 `# Result: <taskId>` 校验失败？**
   Export to Docs 默认可能把文档导出到你的 **My Drive 根目录（`gdrive:`）** 并以文档首行标题命名。自 `v2.2.0` 起，`pull-doc` 通过 `rclone lsjson` 严格只匹配 `MimeType == "application/vnd.google-apps.document"` 的 Google Doc（避免误抓普通 `.md` 文件），并强制校验导出结果包含 `# Result: <taskId>` 标题后才写入 `02_OUTBOX/`。请确认：(a) 回答第一行包含 `# Result: <taskId>`；(b) 执行 `agy-bridge pull-doc --task-id <taskId> --latest --collect`（若确需导入未带 `# Result:` 头的历史文档，可显式附加 `--allow-unmatched-header`）；(c) 若你手动将文档移入了子目录，可加 `--doc-name "<标题关键词>"` 与 `--search-root gdrive:<子目录>` 精确拉取。同时注意，所有 `--task-id` 参数均受严格白名单（`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`）与工作目录边界保护。

7. **为什么长任务或带 `--attach` 的任务执行 `relay --mode local-llm` 或 `--mode auto` 时没走本地 `:11435` 模型？**
   本地 4B 模型的上下文窗口为 `n_ctx=4096`，因此 `bridge.py` 内置了 `MAX_LOCAL_LLM_PROMPT_CHARS = 10000` 安全护栏（且 `local-llm` 不支持直接上传 `--attach` 文件）：超过 `10,000` 字符或携带附件时若强行发往 `:11435` 会触发 `HTTP 400 exceed_context_size_error` 或上下文丢失。`--mode auto` 会自动按优先级 `browser-harness -> cdp ->`（若启用 `--reuse-existing`/`--no-launch` 且两者都不可用则 fail-closed）`-> ego-browser -> local-llm`（仅限无 `--attach` 且 `<= 10,000` 字符）`-> bundle` 路由；需要强制只复用现有 Chrome 且禁止自动启动新浏览器时，请附加 `--reuse-existing` / `--no-launch`。
