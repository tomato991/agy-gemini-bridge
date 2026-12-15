[English](README.md) | [简体中文](README.zh-CN.md)

# agy-gemini-bridge

[![Release](https://img.shields.io/badge/release-v3.5.0-blue.svg)](CHANGELOG.md)
[![CI](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.8+ Zero Deps](https://img.shields.io/badge/python-3.8%2B%20stdlib%20only-3776AB.svg)](pyproject.toml)
[![Tests: 1084 Offline](https://img.shields.io/badge/tests-1084%20offline-brightgreen.svg)](.github/workflows/ci.yml)
[![Agents: 9 Supported](https://img.shields.io/badge/agents-9%20supported-orange.svg)](#支持全部-9-款主流-coding-agent)

**让 9 款主流 AI 编程助手直接调用你现有的 Web Gemini 与本地模型做代码审查、大文件探索和日志压缩 -- 零 API Key、零第三方依赖、跨 macOS / Linux / Windows。**

写代码时真正把上下文和额度烧干的，往往不是你敲的那几句指令，而是动辄整本读入的大文件、几十 KB 的编译报错日志和反复全库扫描。`agy-gemini-bridge` 把这些重上下文任务分流到你浏览器里现成的 Web Gemini（或你本机配置的 `oMLX :9999` / `:11435` 本地模型），让主编程 Agent 专心改代码，不打断原有开发节奏。

- **60 秒一键接入 9 款 Coding Agent**：支持 **macOS、Linux、Windows（WSL2）**，核心基于纯 Python 3.8+ 标准库（零 `pip`/`npm` 依赖），自动接通 **OpenCode、Pi、omp、Amp、Hermes、OpenClaw、Vercel fx、Antigravity (AGY)、Claude Code**。
- **双标签并行热池（默认 `relay_pool_size=2`）**：常驻预热 2 个 Web Gemini 标签页，两笔独立审查或探索任务直接并发执行，不再挤在单标签页里排队超时。
- **不破坏读档的日志原地压缩 + `<2ms` Sidecar 缓存**：保留主模型对源码文件的原生读取，原地裁剪超过 `8 KiB` 的构建/测试冗余日志，并在跨宿主间 `<2ms` 复用工作区隔离摘要。
- **透明的数据边界与人工审批日常接力**：发往浏览器前自动在本地剔除密钥与个人路径；私密仓库放一个 `.agy-bridge-policy.toml`（`airgap = true`）即可硬断外部上传；内置 `<7ms` Chat 界面安全预检与人工审批闭环（`pack-context -> intake --from-doc -> approve --dispatch`）。

[60 秒快速上手](#60-秒快速上手) | [核心工作原理](#核心工作原理) | [生态定位对比](#生态定位对比) | [9 款支持宿主](#支持全部-9-款主流-coding-agent) | [实测基准与评分矩阵](#实测基准与评分矩阵) | [安全与隐私边界](#安全与隐私边界)

---

## 60 秒快速上手

**环境要求**：Python `3.8+`（核心零三方包依赖）、`git`，支持 Linux / macOS / Windows（及 WSL2）。Chrome `147+` 为可选项 -- 即使不开浏览器，本地日志原地压缩、AST 索引与本地模型分流也能即装即用。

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

### 一键 AI 自动安装（复制粘贴给你的编程 Agent）

直接把下面这段提示词贴给 Antigravity、Claude Code、OpenCode、Pi 或 Codex。它会先 `--dry-run` 展示计划修改的配置清单、等你明确确认后再写入，并用 `agy-bridge doctor` 验证健康度（全程零浏览器 Cookie 或钥匙串读取）：

```text
请帮我在本机安装并验证 agy-gemini-bridge（v3.5.0）：
1. 在 tag `v3.5.0` 克隆 https://github.com/tomato991/agy-gemini-bridge，先运行 `agy-bridge setup --hosts auto --dry-run`（macOS/Linux 可用 `./install.sh --dry-run`，Windows 可用 `.\install.ps1 -DryRun`），向我列出计划修改的宿主配置文件清单。
2. 暂停并等待我明确确认后再写入任何配置。
3. 确认后基于同一版本完成安装，运行 `agy-bridge doctor`（验证内置 stdio MCP 握手与已检测宿主钩子通过），并打印对应平台的卸载回滚命令（macOS/Linux：`~/.local/share/agy-gemini-bridge/install.sh --uninstall`；Windows：`.\install.ps1 -Uninstall`）。
```

### 3 步跑通第一条真实工作流

1. **刷新或新开编程 Agent 会话**：
   - **OpenCode V2 / Pi / omp**：执行 `/reload`（零修改 `opencode.json`）即可解锁 `agy_bridge_offload`、`agy_bridge_status`、`<2ms` Sidecar 命中与大日志原地压缩。
   - **AGY / Claude Code / Amp / Hermes / OpenClaw / fx**：新开一个会话即可自动生效。
2. **3 秒连通现有 Web Gemini（一次性、可选）**：
   - 在已登录 Gemini 的 Chrome 地址栏打开 `chrome://inspect/#remote-debugging` 开启开关（复用现有登录态）；或运行 `agy-bridge browser start` 拉起独立 `:9222` 窗口登录一次。
3. **体检并执行一次真实代码盲审**：
   ```bash
   agy-bridge doctor                                                  # 只读体检：检查 9 宿主、Chrome、本地模型与 Sidecar
   agy-bridge run "审查鉴权边界隐患" --project . --files src/auth.py src/jwt.py
   agy-bridge run "盲审我当前未提交的改动" --diff --preset wish-audit
   agy-bridge usage --days 7 --show-cost                              # 随时核查你本机真实省下的 Token 与缓存指标
   ```

日后新装了其他 Coding Agent，补跑 `agy-bridge setup --hosts auto` 即可增量接通。需要彻底卸载？运行 `~/.local/share/agy-gemini-bridge/install.sh --uninstall`（Windows 运行 `.\install.ps1 -Uninstall`），完整保留你的原有配置、归档与历史数据。详见 [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md)。

---

## 核心工作原理

![Why agy-gemini-bridge](assets/why_agy_bridge_advantages.svg)

1. **无损读档 + 原地日志压缩 + `<2ms` 作用域隔离 Sidecar 缓存**：
   - 默认不覆盖主模型对源码的原生读取（保证改代码行号 100% 准确），仅在超大读档时给出温和卸载提示；超过 `8 KiB` 的构建/测试噪声日志原地裁剪为「开头 + 失败诊断块 + 结尾」（完整原日志落盘在 `~/.cache/agy-guard/`，合法 JSON 与 `diff --git` 补丁原样放行）。
   - **AGY、OpenCode V2、Pi、omp** 共享按四元组隔离的 Sidecar 摘要缓存（`workspace_hash`、`permission_scope`、`file_sha256`、`read_range`），命中时 **`<2ms`** 直接返回摘要与 AST 行号，杜绝跨仓库串味。
2. **双标签并行热池与多池智能路由**：
   - 内置持久化热池守护进程（默认 `relay_pool_size=2`，可在 `guard.json` 按需调至 `1..8`），两笔并发任务分别落在独立标签页同时执行，不再因单槽串行触发排队超时。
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
| **`agy-gemini-bridge`** | 跨平台、多 Coding Agent 联用，需要上下文/日志压缩、并行后台盲审及本地模型兜底 | 支持 macOS / Linux / Windows (WSL2)；纯 Python 3.8+ 零依赖；复用意图明确的个人 Web Gemini 会话（非托管 API 网关）或另行配置的本地模型（`oMLX` / `:11435`）。 |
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
agy-bridge intel sync --from-doc          # 拉取、脱敏并隔离扫描外部 Gemini 研报写入 INTEL_INBOX
agy-bridge intel promote <id> --repo .    # 审批研报卡片升格至 docs/INTEL_ROADMAP.md（14 天 TTL）
agy-bridge daemon status                  # 查看双标签并行热池（p1/p2）实时健康态
agy-bridge usage --days 7 --show-cost     # 查看真实净省幅、缓存稳定度与多宿主省流汇总
agy-bridge guard mode hybrid|advisory|off # 跨 AGY / OpenCode / Pi / omp 即时切换守卫模式
agy-bridge scheduled pack-context --kind migration --repo .  # 打包脱敏上下文供 Gemini Agent 执行
agy-bridge scheduled scorecard --days 7   # 查看表面安全门禁与 10 次交接熔断考核得分
agy-bridge upgrade                        # 零重启热更新（拉取 + 预检 + Hot-MCP 平滑切换）
```

---

## 安全与隐私边界

- **明确的数据去向边界**：当你把任务派发给 Web Gemini 时，经过本地脱敏的上下文会经由你自己的浏览器会话发往 Google Gemini；凡涉及不可外发的公司/私密仓库，只需在仓库根目录放置 `.agy-bridge-policy.toml`（写入 `airgap = true`）即可硬阻断一切外部上传，同时保留本地模型（`oMLX :9999` / `:11435`）与原地日志压缩。
- **100% 本地运行、零遥测回传**：无任何远端埋点或云端中转服务器，核心无第三方 `pip`/`npm` 依赖。
- **自动敏感信息脱敏（`sanitizer.py`）**：发往浏览器前自动剔除 `.env`、私钥、JWT/OAuth/API Key、代理凭据和个人主机路径。
- **可逆安全安装**：每修改一个宿主配置均保留 `.bak.pre-agy-bridge` 备份，`--uninstall` 只清理本工具写入项。完整威胁模型见 [SECURITY.md](SECURITY.md)。

### 常见问题 FAQ

- **我没装 Antigravity (AGY)，只用 Claude Code / OpenCode / Pi 能用吗？**
  - 可以。安装脚本自动跳过未安装的宿主，日志原地压缩、Sidecar 摘要缓存与各宿主原生工具全部独立生效。
- **不想开后台常驻 Sidecar 怎么关？**
  - 安装时加 `--no-autostart`；装完后随时可停用（Linux：`systemctl --user disable --now agy-bridge-sidecar.service agy-bridge-telemetry.timer`；macOS：`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.agy-bridge.sidecar.plist ~/Library/LaunchAgents/com.agy-bridge.telemetry.plist`）。
- **遇到 Chrome 147+ 弹窗授权怎么办？**
  - 运行 `agy-bridge browser connect --wait-allow 60`，在浏览器弹窗点一次 **Allow** 即可。

---

## 文档索引与致谢

- [English README](README.md) | [实测基准、原始台账与 100 分矩阵](docs/benchmarks/README.md) | [一键部署与回滚指南](docs/ONE_CLICK_DEPLOY.md) | [架构深潜与完整 CLI/配置手册](docs/ARCHITECTURE_DEEP_DIVE.md)
- [Web Gemini 实战手册](WEB_GEMINI_SETUP_AND_PLAYBOOK.md) | [Pi / omp 扩展文档](plugins/pi-agy-bridge/README.md) | [OpenCode V2 插件文档](plugins/opencode-agy-bridge/README.md)
- [更新日志 CHANGELOG](CHANGELOG.md) | [安全白皮书 SECURITY.md](SECURITY.md) | [贡献指南 CONTRIBUTING.md](CONTRIBUTING.md) | [第三方许可声明 THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)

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
