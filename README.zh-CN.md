[English](README.md) | [简体中文](README.zh-CN.md)

# agy-gemini-bridge

[![Release](https://img.shields.io/badge/release-v3.5.0-blue.svg)](CHANGELOG.md)
[![Go Binary](https://img.shields.io/badge/go%20binary-v4.0--alpha2%20(0%20deps)-00ADD8.svg)](#go-单文件二进制版v40-抢先体验)
[![CI](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.8+ Zero Deps](https://img.shields.io/badge/python-3.8%2B%20stdlib%20only-3776AB.svg)](pyproject.toml)
[![Tests: 1093+ & Go Race](https://img.shields.io/badge/tests-1093%2B%20%2B%20Go%20race-brightgreen.svg)](.github/workflows/ci.yml)
[![Agents: 9 Supported](https://img.shields.io/badge/agents-9%20supported-orange.svg)](#支持全部-9-款主流-coding-agent)

**让 9 款主流 AI 编程助手（以及单对话个人开发者）直接调用你现有的 Web Gemini（含 Deep Research、Canvas、生图与 `@Skills`）及本地模型 -- 零 API Key、零第三方依赖、跨 macOS / Linux / Windows。**

写代码时真正把上下文和额度烧干的，往往不是你敲的那几句指令，而是动辄整本读入的大文件、几十 KB 的编译报错日志、深度资料调研和反复全库扫描。`agy-gemini-bridge` 同时照顾两类开发者：

- **轻量个人 / 单对话省钱用户（零 AGY 消耗）**：提供 **`6.8 MB` 零依赖 Go 单文件二进制（`v4.0-alpha2`）**，无需 Python、无需 Node、无需 `pip`/`venv`，连上已登录 Chrome 后直接把代码审查、Deep Research 和 Canvas 生成卸载到 Web Gemini，**完全不消耗 AGY 额度**。
- **高并发重度多 Agent 用户**：60 秒一键接入 **OpenCode、Pi、omp、Amp、Hermes、OpenClaw、Vercel fx、Antigravity (AGY)、Claude Code** 全部 9 款宿主，内置双标签并行热池（默认 `relay_pool_size=2`，支持 `1..8` + P0 前台席位保护）、多账号熔断路由、`<2ms` Sidecar 缓存与本地回环 `oMLX :9999` / `:11435` 快速通道。
- **命令行直调 Gemini Web 原生重武器（`v3.6.0+`）**：一行命令直调 `--tool-mode deep_research`（600s 保底 + 自动点击开始研究 + 抽取 `## Cited Sources` 引用源）、`--tool-mode canvas`（自动切 `Code` 视图并导出 `.html/.tsx/.py/.svg`）、`--tool-mode create_image`（生图并归档本地）以及 SHA-256 锁定校验的 `--skill @agy-bridge-auditor`。
- **透明的数据边界与人工审批日常接力**：发往浏览器前本地自动脱敏密钥与个人路径；私密仓库放 `.agy-bridge-policy.toml`（`airgap = true`）即可硬阻断外部上传；内置 `<7ms` Chat 界面安全预检与人工审批闭环。

[60 秒快速上手](#60-秒快速上手) | [Go 单文件版 (v4.0)](#go-单文件二进制版v40-抢先体验) | [Gemini 原生工具与 Skills](#cli-直调-gemini-web-原生工具与-skills) | [核心工作原理](#核心工作原理) | [9 款支持宿主](#支持全部-9-款主流-coding-agent) | [实测基准与评分矩阵](#实测基准与评分矩阵) | [安全与隐私边界](#安全与隐私边界)

---

## 60 秒快速上手

按你的日常使用方式选择最顺手的路径：

| 你的使用画像 | 推荐上手路径 | 环境要求 | 跑通耗时 |
| :--- | :--- | :--- | :--- |
| **多 Agent / 重度并发开发者** *（AGY、Claude Code、OpenCode、Pi 等）* | 一行脚本 `install.sh` / `install.ps1`（自动接通 9 款宿主 + Sidecar + 热池） | Python `3.8+`、`git` *（Chrome 可选）* | **60 秒** |
| **轻量个人 / 单对话省钱用户** *（极简零依赖，直连 Web Gemini 省额度）* | **Go 单文件二进制（`go/cmd/agy-bridge`）** -- 原生 CDP + MCP + 守卫 | 编译需 Go `1.22+` *（运行期 0 Python / 0 Node）* | **10 秒** |

### 方式一：一行命令全自动部署 9 款宿主（Linux / macOS / Windows）

```bash
# Linux / macOS / WSL2 -- 自动识别本机已装 Agent 并开启后台 Sidecar 常驻
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash

# 常用参数：只预览不写入 / 预接全部 7 款 Google AI Ultra Pilot 宿主 / 关闭默认自启
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --dry-run
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --hosts ultra
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --no-autostart
```

```powershell
# Windows 10/11（PowerShell 5.1+ / 7+，无需 pip/setuptools）
irm https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.ps1 | iex
```

### 方式二：一键 AI 自动安装（复制粘贴给你的编程 Agent）

直接把下面这段提示词贴给 Antigravity、Claude Code、OpenCode、Pi 或 Codex。它会先 `--dry-run` 展示计划修改的配置清单、等你明确确认后再写入，并用 `agy-bridge doctor` 验证健康度（全程零浏览器 Cookie 或钥匙串读取）：

```text
请帮我在本机安装并验证 agy-gemini-bridge（v3.5.0）：
1. 克隆 https://github.com/tomato991/agy-gemini-bridge，先运行 `agy-bridge setup --hosts auto --dry-run`（macOS/Linux 可用 `./install.sh --dry-run`，Windows 可用 `.\install.ps1 -DryRun`），向我列出计划修改的宿主配置文件清单。
2. 暂停并等待我明确确认后再写入任何配置。
3. 确认后基于同一版本完成安装，运行 `agy-bridge doctor`（验证内置 stdio MCP 握手与已检测宿主钩子通过），并打印对应平台的卸载回滚命令（macOS/Linux：`~/.local/share/agy-gemini-bridge/install.sh --uninstall`；Windows：`.\install.ps1 -Uninstall`）。
```

### 3 步跑通第一条真实工作流

1. **刷新或新开编程 Agent 会话**：
   - **OpenCode V2 / Pi / omp**：执行 `/reload`（零修改 `opencode.json`）即可解锁 `agy_bridge_offload`、`agy_bridge_status`、`<2ms` Sidecar 命中与大日志原地压缩。
   - **AGY / Claude Code / Amp / Hermes / OpenClaw / fx**：新开一个会话即可自动生效。
2. **3 秒连通现有 Web Gemini（一次性、可选）**：
   - 在已登录 Gemini 的 Chrome 地址栏打开 `chrome://inspect/#remote-debugging` 开启开关（复用现有登录态）；或运行 `agy-bridge browser start` 拉起独立 `:9222` 窗口登录一次。
3. **体检并执行你的第一批真实任务**：
   ```bash
   agy-bridge doctor                                                  # 只读体检：检查 9 宿主、Chrome、本地模型与 Sidecar
   agy-bridge run "审查鉴权边界隐患" --project . --files src/auth.py src/jwt.py
   agy-bridge run "盲审我当前未提交的改动" --diff --preset wish-audit
   agy-bridge run --tool-mode canvas "生成一个单文件延迟对比图表"
   agy-bridge usage --days 7 --show-cost                              # 随时核查你本机真实省下的 Token 与缓存指标
   ```

日后新装了其他 Coding Agent，补跑 `agy-bridge setup --hosts auto` 即可增量接通。需要彻底卸载？运行 `~/.local/share/agy-gemini-bridge/install.sh --uninstall`（Windows 运行 `.\install.ps1 -Uninstall`），完整保留你的原有配置、归档与历史数据。详见 [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md)。

---

## Go 单文件二进制版（v4.0 抢先体验）

![Go 单文件版快速上手与实测性能对比](assets/v400_go_quickstart_and_benchmarks.svg)

`go/` 模块（`v4.0.0-alpha2`，**纯 Go 标准库、零第三方依赖**）直接编译为单个静态二进制（macOS arm64 **`6.8 MB`** / Linux amd64 **`7.2 MB`**）。个人用户可完全脱离 Python/Node 独立跑通原生 Web Gemini CDP 与 MCP 服务；重度用户则可启用常驻 Goroutine 热池守护进程与多账号路由，遇到尚未迁移的旧版重型命令时自动通过绞杀榕模式无感透传给 Python 引擎。

### 10 秒安装或源码编译

```bash
# 方式 A：一行命令安装带 SHA-256 校验的静态二进制（macOS / Linux）
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install-go.sh | bash
# 或本地零依赖源码编译（全支持 macOS / Linux / Windows 5 大平台）：
./install-go.sh --from-source

# 方式 B：直接 go build
cd go && go build -ldflags="-s -w" -o ~/.local/bin/agy-bridge-go ./cmd/agy-bridge

# 1. 环境体检（探测 Chrome CDP、内置 AGY_DOM_JS v5 与本地模型）
agy-bridge-go doctor
agy-bridge-go pools --json

# 2. 轻量单对话零 AGY 消耗直连 Web Gemini（原生 RFC 6455 CDP + 内嵌 DOM v5）
agy-bridge-go run --preview "审查 src/auth.py"                     # 6.29 ms 本地脱敏 + SHA-256 凭证
agy-bridge-go run --native "分析这份缓存失效链路"
agy-bridge-go run --native --tool-mode canvas "做一个交互式 KPI 看板"
agy-bridge-go run --native --tool-mode deep_research "对比 Go 与 Rust 的 UDS IPC 延迟"

# 3. 100% 本地零云端通道（仅允许回环 oMLX :9999 / :11435，内置 SSRF 阻断）
agy-bridge-go run --local-llm "总结这段 40 行 pytest 报错根因"

# 4. 重度并发用户：常驻 Goroutine 热池、用量汇总、守卫切换与极速 MCP
agy-bridge-go daemon start --pool-size 2                           # AF_UNIX 0o600 热池 + P0 前台席位保护
agy-bridge-go daemon status --json
agy-bridge-go usage --days 7 --json                                # 纯 Go 聚合 JSONL 遥测（零 Python 启动）
agy-bridge-go autopilot status --json                              # 原子读写 guard.json
agy-bridge-go mcp-server                                           # 7.05 ms 标准库 stdio JSON-RPC 2.0（4 工具）
```

---

## CLI 直调 Gemini Web 原生工具与 `@Skills`

![CLI 直调 Gemini Web 原生工具与 Skills 流程图](assets/v360_gemini_tools_and_skills_flow.svg)

无需额外膨胀 MCP 工具数量（严守 `4` 工具上限 `<= 8`），直接通过命令行把 Gemini Web 2026 的原生重武器接进你的日常开发流，且内置**故障关闭（Fail-Closed）通道锁**（绝不在静默降级到 `local-llm` / `http-api` / 历史缓存时偷偷丢掉你的 `--skill` 或 `--tool-mode`）：

| 原生能力 | CLI 参数 | 自动完成的动作 | 本地归档产出 |
| :--- | :--- | :--- | :--- |
| **Deep Research 深度研究** | `--tool-mode deep_research` | 默认超时保底 `>= 600s`、幂等单击确认 `"Start research"` 计划、监听全页进度条并抓取外部引用源 | `02_OUTBOX/<id>.result.md` 自动追加 `## Cited Sources` |
| **Canvas 代码画布** | `--tool-mode canvas` | 自动将 2026 内联 `Preview` 切换至 `Code` 视图、提取 Monaco/DOM 源码（`<= 512 KiB` 上限）、无面板时拒读残留历史代码 | `03_ARCHIVE/<id>/assets/canvas_artifact.{html,tsx,py,svg}` |
| **Create Image 原生生图** | `--tool-mode create_image` | 自动打开工具菜单触发 Create Image、等待图片渲染落定并下载原图 | `03_ARCHIVE/<id>/assets/*.{png,webp}` |
| **固定校验 `@Skills`** | `--skill agy-bridge-auditor` | 核验 `skills/web/*/manifest.json` SHA-256 指纹、适配 2026 `@` 提及面板（兼容 `/` 回退）、保留 Skill 胶囊并追加提示词 | 缺失即报错 `SKILL_NOT_FOUND`，绝不裸发提示词 |

```bash
# 发前零联网预览（先校验固定 Skill SHA-256 与敏感词脱敏）
agy-bridge run --preview --skill agy-bridge-auditor --tool-mode canvas "审查缓存层"

# 一键启动 Deep Research 并自动保存带引用链接的研报
agy-bridge run --tool-mode deep_research "对比 2026 主流端侧 LLM 量化方案与实测吞吐"

# 一键用 Canvas 生成前端/代码产物并自动落盘到 assets/
agy-bridge run --tool-mode canvas "生成一个交互式 Token 消耗瀑布图 HTML 页面"

# 调用随仓附带的 6 套只读 Web Skills（支持 slug、@slug 或 /slug）
agy-bridge run --skill @agy-bridge-auditor --diff "盲审我当前暂存区改动"
```

---

## 核心工作原理

![Why agy-gemini-bridge](assets/why_agy_bridge_advantages.svg)

1. **无损读档 + 原地日志压缩 + `<2ms` 作用域隔离 Sidecar 缓存**：
   - 默认不覆盖主模型对源码的原生读取（保证改代码行号 100% 准确），仅在超大读档时给出温和卸载提示；超过 `8 KiB` 的构建/测试噪声日志原地裁剪为「开头 + 失败诊断块 + 结尾」（完整原日志落盘在 `~/.cache/agy-guard/`，合法 JSON 与 `diff --git` 补丁原样放行）。
   - **AGY、OpenCode V2、Pi、omp** 共享按四元组隔离的 Sidecar 摘要缓存（`workspace_hash`、`permission_scope`、`file_sha256`、`read_range`），命中时 **`<2ms`** 直接返回摘要与 AST 行号，杜绝跨仓库串味。
2. **双标签并行热池与多池智能路由**：
   - 内置持久化热池守护进程（默认 `relay_pool_size=2`，可调 `1..8`），配备 **P0 前台席位保护**（`POOL_RESERVED_FOR_P0`）、25 轮自动换页与渲染假死隔离，两笔并发任务落在独立标签页同时执行。
   - 重架构与大 Diff 盲审走 Web Gemini `4 Neon / XHigh`，常规摘要走 `4 Hydrogen / High`，短文本分流与离线日志压缩可路由至本机 OpenAI 兼容小模型（macOS 自动发现回环 `oMLX :9999`，Linux `:11435`，零云端 Token）。
3. **Gemini Agent 安全预检与人工审批日常接力**：
   - 每次 Web Gemini 调度前自动执行 `<7ms` Chat 界面安全预检（实测 0 越界），防止普通代码卸载误触独立消耗额度的 Gemini Agent 任务面。
   - 随仓附带 6 套只读固定 Web Skills（`skills/web/` 下含 `agy-bridge-auditor`、`paper-anatomy-extractor`、`tech-breakthrough-radar` 等），提供「先看清内容、再人工批准派发」的日常开发接力流水线（`pack-context -> intake --from-doc -> approve --dispatch`，配套 10 次交接硬熔断评测 `agy-bridge scheduled scorecard --days 7`）以及主动研报入库总线（`agy-bridge intel sync -> promote` 写入 `docs/INTEL_ROADMAP.md`）。
4. **后台常驻副驾驶、零重启 Hot-MCP 与 Worktree 协作**：
   - 默认启用轻量后台 Sidecar（macOS `launchd` / Linux `systemd --user`，安装加 `--no-autostart` 可关），自动刷新活跃修改文件摘要与增量 Diff 盲审；执行 `agy-bridge guard mode off` 可跨全部宿主即时暂停，无需重启软件。
   - 内置零重启 Hot-MCP（`agy-bridge upgrade` 热升级不断连）与纯标准库 SQLite WAL 多 Worktree 协作看板（`agy-bridge collab list`）。

![System Architecture](assets/architecture.svg)

---

## 生态定位对比

不同工具面向不同场景，以下按品类客观对比，方便你按自身平台和工作流选型：

| 工具品类 | 最适合的场景 | 架构形态与客观取舍 |
| :--- | :--- | :--- |
| **`agy-gemini-bridge`** | 兼顾**单对话省钱个人用户（6.8 MB Go 单文件版）**与**跨平台多 Agent 重度并发团队**（日志压缩、并行盲审、Gemini 原生工具、本地模型兜底） | 支持 macOS / Linux / Windows (WSL2)；Go 零依赖单文件（`v4.0` 抢先版）+ 纯 Python 3.8+ 完整核心；复用个人 Web Gemini 会话（非托管 API 网关）或本机回环模型（`oMLX :9999` / `:11435`）。 |
| **macOS 桌面 App 封装类工具** | 仅在 Mac 上使用原生 Gemini 桌面应用，希望快速把桌面端变成单一后台子代理 | 单平台 Mac 场景上手轻量；强绑定 macOS 与桌面端行为，通常不含跨 OS 兼容、多宿主钩子体系或大日志原地压缩。 |
| **付费 API Key 路由 / 网关** | 需要标准 HTTP API 端点、团队配额计量与商业 SLA 的服务或应用 | 遵循标准 API 协议、适合生产级服务端集成；需要付费 API Key 并按 Token 计费，而非复用个人浏览器订阅。 |

---

## 支持全部 9 款主流 Coding Agent

完整覆盖 **Google AI Ultra Pilot 全部 7 款工具**，加上 **Antigravity (AGY)** 与 **Claude Code**：

| 宿主工具 | 一键安装自动接入项 | 开箱即得能力 |
| :--- | :--- | :--- |
| **OpenCode V2** | `~/.config/opencode/plugins/opencode-agy-bridge` *（零修改 `opencode.json`）* | `<2ms` Sidecar 摘要命中、大日志原地压缩、原生 `agy_bridge_offload` / `agy_bridge_status`、`guard.json` 热同步 |
| **Pi** (`pi-coding-agent`) | `~/.pi/agent/extensions/agy-gemini-bridge` + `~/.pi/agent/skills/` | 零依赖原生 TS/ESM 扩展（`before_agent_start`、`tool_result` Sidecar 命中与压缩、分流工具） |
| **omp** (`oh-my-pi`) | `~/.omp/extensions/agy-gemini-bridge` + `~/.omp/agent/skills/` | 复用同源零依赖扩展 + Agent Skill |
| **Amp** | `~/.config/amp/settings.json`（`amp.mcpServers`，带 `.bak`）+ Skill | 幂等写入原生 MCP 服务 + Agent Skill |
| **Hermes Agent** | `~/.hermes/config.yaml`（保留原注释 + `.bak`）+ Skill | 幂等写入 `mcp_servers` + Agent Skill |
| **OpenClaw** | `~/.openclaw/skills/agy-gemini-bridge` + `~/.agents/skills/` | 自动发现分流 Skill + CLI |
| **Vercel fx** | `~/.fx/skills/agy-gemini-bridge` + `~/.agents/skills/` | 自动发现分流 Skill + CLI |
| **Antigravity (AGY)** | `~/.gemini/config/plugins/agy-gemini-bridge` + `~/.agents/skills/` | 5 生命周期钩子、无损读档温和提示、日志原地压缩、Desktop App + CLI 统一用量台账、零重启 Hot-MCP |
| **Claude Code** | `~/.claude/settings.json`（4 生命周期钩子，带 `.bak`） | 读写预算守卫、大日志压缩与分流提示 |

---

## 实测基准与评分矩阵

实际节省幅度会随仓库体量、文件长度、模型组合与开发节奏变化。我们只公布**全口径观测实数**（绝不拿单次压缩比冒充整体省幅，绝不剔除失败任务），并公开一套可用于横向对比任意同类工具的 **100 分防刷分评价矩阵**：

| 实测维度 | 观测结果 | 统计口径与分母说明 |
| :--- | :--- | :--- |
| **Go v4.0 单文件版热路径实测** | `run --preview` **`5.24 - 6.29 ms`**（**`22.7x`**）；`guard` **`6.56 ms`**（**`8.2x`**）；`usage` **`15.55 ms`**（3.3 MB 日志）；`pools` **`11.09 ms`** | Apple M5 Max（`-ldflags="-s -w"`）对比 Python 3.11 标准库（`142.59 ms` / `53.76 ms`）。静态产物体积：macOS arm64 **`6.8 MB`** / Linux amd64 **`7.2 MB`**，零三方依赖。 |
| **全口径新输入净省幅** | **`17.5% - 28.2%`** | 多会话观测工作流（`2,403` 至 `11,046` 步 AGY 真实轨迹）在扣除重读回撤后的净新输入省幅；**明确标注为观测数据，非因果 A/B 实测**。 |
| **缓存读减负与命中稳定度** | 缓存读减负 **`25.5% - 34.4%`**；提示词缓存命中 **`96.4% - 96.7%`** | 提示词缓存命中率衡量的是「不破坏主模型缓存」的稳定度（工具责任缓存清零为 `0`），不等于省钱比例；Sidecar 摘要本地查询 **`<2ms`**（命中率 `79% - 86%`）。 |
| **双标签并行热池实测** | 2 路并发总耗时 **`32.3s`** | 真实双路同时提交：任务 A（`p1` SPA 热复用 `23.6s`）与任务 B（`p2` `31.7s`）完全重叠并发，零 `POOL_BUSY` 排队（稳态 Web 卸载 `p50 ~17s / p95 ~28s`）。 |
| **表面安全门禁与 100 分矩阵** | 预检 **`<7ms`**（`0` 越界）；**`82 / 100`** *（暂定观测分）* | macOS `136` 次预检 `p50 4.0ms / p95 9.0ms`，Linux `51` 次预检 `p50 6.1ms`；100 分矩阵设有硬封顶规则（多日配对对照完成前上限 `90/100`）。 |

> 完整原始分子分母、各轮次实测台账、Linux 多日参考基线、**100 分上下文卸载评价矩阵**、**100 分 Gemini Agent 集成评分卡（`A1-A4`）**及可复现命令，请查阅 **[docs/benchmarks/README.md](docs/benchmarks/README.md)**。你随时可在自己机器上跑 `agy-bridge usage --days 7 --show-cost` 独立核验。

---

## 高频常用命令

```bash
agy-bridge doctor                         # 只读体检：检查 9 宿主、实时 MCP stdio 握手、Chrome、本地模型与 Sidecar 状态
agy-bridge run --preview "审计鉴权模块" --project . --files src/auth.py  # 零联网发前预览（文件清单、脱敏计数、Token 估算、airgap 校验）
agy-bridge run "审计鉴权模块隐患" --project . --files src/auth.py src/jwt.py
agy-bridge run "盲审我这次改动" --diff --preset wish-audit
agy-bridge run --tool-mode deep_research "调研 2026 本地大模型量化与推理优化方案"
agy-bridge run --tool-mode canvas "生成一个交互式 SVG 性能基准页"
agy-bridge run --skill @agy-bridge-auditor --diff "盲审安全边界"
agy-bridge intel sync --from-doc          # 拉取、脱敏并隔离扫描外部 Gemini 研报写入 INTEL_INBOX
agy-bridge intel promote <id> --repo .    # 审批研报卡片升格至 docs/INTEL_ROADMAP.md（14 天 TTL）
agy-bridge daemon status                  # 查看双标签并行热池（p1/p2）实时健康态
agy-bridge pools --json                   # 并发探测 Chrome CDP、热池守护进程与本地 oMLX :9999 / :11435
agy-bridge usage --days 7 --show-cost     # 查看真实净省幅、缓存稳定度与多宿主省流汇总
agy-bridge guard mode hybrid|advisory|off # 跨 AGY / OpenCode / Pi / omp 即时切换守卫模式
agy-bridge scheduled pack-context --kind migration --repo .  # 打包脱敏上下文供 Gemini Agent 执行
agy-bridge scheduled scorecard --days 7   # 查看表面安全门禁与 10 次交接熔断考核得分
agy-bridge upgrade                        # 零重启热更新（拉取 + 预检 + Hot-MCP 平滑切换）
```

---

## 安全与隐私边界

- **明确的数据去向边界**：当你把任务派发给 Web Gemini 时，经过本地脱敏的上下文会经由你自己的浏览器会话发往 Google Gemini；凡涉及不可外发的公司/私密仓库，只需在仓库根目录放置 `.agy-bridge-policy.toml`（写入 `airgap = true`）即可硬阻断一切外部上传，同时保留本地模型（`oMLX :9999` / `:11435`）与原地日志压缩。
- **100% 本地运行、零遥测回传**：无任何远端埋点或云端中转服务器，Go 与 Python 核心均零第三方运行依赖；`--local-url` 与 CDP 地址强制回环校验，防止 SSRF。
- **自动敏感信息脱敏（`sanitizer.py` 与 Go `cli`）**：发往浏览器前自动剔除 `.env`、私钥、JWT/OAuth/API Key、代理凭据和个人主机路径。
- **可逆安全安装**：每修改一个宿主配置均保留 `.bak.pre-agy-bridge` 备份，`--uninstall` 只清理本工具写入项。完整威胁模型见 [SECURITY.md](SECURITY.md)。

### 常见问题 FAQ

- **我只是个人单对话使用，不想装 Python 也不想配一堆宿主插件，能直接用吗？**
  - 可以！直接编译或下载 **`6.8 MB` Go 单文件二进制（`go/cmd/agy-bridge`）**，在 Chrome 里打开一次 `chrome://inspect/#remote-debugging`，即可直接运行 `agy-bridge-go run --native ...` 或 `agy-bridge-go mcp-server`，零 Python、零 Node、零 AGY 额度消耗。
- **我没装 Antigravity (AGY)，只用 Claude Code / OpenCode / Pi 能用吗？**
  - 可以。安装脚本自动跳过未安装的宿主，日志原地压缩、Sidecar 摘要缓存与各宿主原生工具全部独立生效。
- **不想开后台常驻 Sidecar 怎么关？**
  - 安装时加 `--no-autostart`；装完后随时可停用（Linux：`systemctl --user disable --now agy-bridge-sidecar.service agy-bridge-telemetry.timer`；macOS：`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.agy-bridge.sidecar.plist ~/Library/LaunchAgents/com.agy-bridge.telemetry.plist`）。
- **遇到 Chrome 147+ 弹窗授权怎么办？**
  - 运行 `agy-bridge browser connect --wait-allow 60`，在浏览器弹窗点一次 **Allow** 即可。

---

## 文档索引与致谢

- [English README](README.md) | [实测基准、原始台账与 100 分矩阵](docs/benchmarks/README.md) | [一键部署、Go 单文件版与回滚指南](docs/ONE_CLICK_DEPLOY.md) | [架构深潜与完整 CLI/配置手册](docs/ARCHITECTURE_DEEP_DIVE.md)
- [Web Gemini 实战手册](WEB_GEMINI_SETUP_AND_PLAYBOOK.md) | [Pi / omp 扩展文档](plugins/pi-agy-bridge/README.md) | [OpenCode V2 插件文档](plugins/opencode-agy-bridge/README.md)
- [更新日志 CHANGELOG](CHANGELOG.md) | [安全白皮书 SECURITY.md](SECURITY.md) | [贡献指南 CONTRIBUTING.md](CONTRIBUTING.md) | [第三方许可声明 THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)

### macOS Gemini.app 伴侣（可选）

除 Web Gemini 通道外，macOS 上还可选用本地辅助功能（AX）伴侣与适配层（`integrations/gemini_app_ext/`、`gemini_app_backend.py`），通过 `agy-bridge gemini-app ...`（`mode-status`、`conversations`、`models`、`sidebar-filter`、`sidebar-toggle`、`probe-view`、`chat`、`image`、`video`、`agent`、`agent-status`、`task --preset`、`capabilities`、`route`、`mcp`）驱动原生 `Gemini.app`（`com.google.GeminiMacOS`），且不修改已 vendored 的 `integrations/geminidock/`。

- **静默后台与如实状态口径**：`image`、`video`、`agent`、`agent-status` 默认干跑（须显式 `--submit`）且默认静默后台（关闭 `--allow-focus`，不激活窗口、不注入 `CGEvent`），与无头 `gflow-cli` 零隐式回退。在 `Gemini.app 1.159.5.1849` 上实测：`image --submit` 达 `SUBMITTED`，`video --format gif --aspect 16:9 --submit` 达 `RENDERED`（`local_artifact_path: null`），非 GIF `video --format video` 仅干跑未实测，`agent --mode readonly --submit` 达 `SUBMITTED`（需 `build-helper` 核验 `mounts_folder_mode`；`0700`/`0400` 快照非 OS 沙盒，`os_sandbox: false`）。`TESTED_GEMINI_APP_VERSIONS` 保持 `("1.153.4",)`，120 项注册表保持 **21 项 `LIVE_VERIFIED`**、38 `SCHEMA_ONLY`、42 `GUI_CONFIRM_REQUIRED`、6 `DELEGATED`、8 `BLOCKED`、5 `UNKNOWN`。
- **安全与 `airgap` 边界**：`Gemini.app 1.159.5.1849` 带有 `app-sandbox=false`、`automation.apple-events=true`、`network.server=true` 权限。脱敏后 `0400` 只读快照与外部 SHA-256 清单只校验挂载副本本身（被篡改返回 `readonly_violation`），不能限制宿主机其余目录，也不能阻止内容发往云端；仓库内 `.agy-bridge-policy.toml` 设置 `airgap = true` 可硬阻断桥接侧发起的 Gemini.app 云端派发，同时保留本地回环模型。
- **焦点、自动续跑与入站 MCP**：URL `open-view`/`open-conv` 会在约 2 秒后激活 App，必须显式加 `--allow-focus`。上游任务模式可能自动发送续跑提示：PR #97 如实披露重试遥测（`upstream_auto_continue`），`--require-single-dispatch` 当前直接拒绝派发（`single_dispatch_unavailable`），单次派发包装器留待 PR-3。可选只读 MCP 试验服务（`ping`、`get_capabilities` 上限 50、`read_public_receipt` 不超过 32 KiB）尚未注册，必须由人工在 **Settings > Connected Apps** 中配置并设 `AllowFullFileAccess: false`（若界面强制为 `true` 必须立即中止）。

详细文档：[Gemini.app 集成路线图（英文）](docs/GEMINI_APP_INTEGRATION_ROADMAP.md) | [`gemini_app_ext` 说明](integrations/gemini_app_ext/README.md)。

如果这个工具确实帮你的日常开发省下了上下文与等待时间，欢迎在 GitHub 点一颗 Star 让更多开发者看到它。

### 代码改编致谢（Credits — Code Adapted）

- **[GemBridge](https://github.com/mingzi206-gh/GemBridge)**（`v0.8.0`，MIT）：确定性日志压缩器（`log_compactor.py`）与 SQLite WAL Worktree 协作看板（`collab_sessions.py`）。
- **[GeminiDock-Win](https://github.com/zj895168-SHEEP/geminidock-win)**（`de497b7`，MIT）：Gemini 网页端后备选择器与输入区状态标记（`gemini_dom_js.py`、`web_relay.py`）。
- 完整上游版权声明与 MIT 许可原文见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

### Gemini 开源生态相关项目与设计参考（Related Projects）

衷心感谢纯 Gemini 开源社区各位作者的探索与启发（以下项目均**非**本项目依赖，代码实现彼此独立）：

- **[hejingzhouai/geminidock](https://github.com/hejingzhouai/geminidock)**（MIT）：macOS 原生 `Gemini.app` 后台 CLI/MCP 委派方案与体检诊断交互参考。
- **[xsser/agx](https://github.com/xsser/agx)**（MIT）：Antigravity × Gemini 网页访问网关与一键 AI 安装引导思路参考。
- **[Sword-New-New/Gemini-Bridge](https://github.com/Sword-New-New/Gemini-Bridge)**（MIT）：浏览器扩展云到端桥接方案与发前审批预览交互参考。
- **[mingzi206-gh/GemBridge](https://github.com/mingzi206-gh/GemBridge)**（MIT）：面向云端 Gemini Web 的 HTTPS/OAuth 2.1 反向 Remote MCP 网关。
- **[jamubc/gemini-mcp-tool](https://github.com/jamubc/gemini-mcp-tool)** 与 **[tkaufmann/claude-gemini-bridge](https://github.com/tkaufmann/claude-gemini-bridge)**（MIT）：官方 Gemini CLI MCP 封装与 Claude Code 自动委派钩子参考。

**开源协议**：[MIT License](LICENSE) (`Copyright (c) 2026 agy-gemini-bridge contributors`)。
