[English](README.md) | [简体中文](README.zh-CN.md)

# agy-gemini-bridge

[![Release](https://img.shields.io/badge/release-v3.2.0-blue.svg)](CHANGELOG.md)
[![CI](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.8+ Zero Deps](https://img.shields.io/badge/python-3.8%2B%20stdlib%20only-3776AB.svg)](pyproject.toml)
[![Tests: 921 Offline](https://img.shields.io/badge/tests-921%20offline-brightgreen.svg)](.github/workflows/ci.yml)
[![Agents: 9 Supported](https://img.shields.io/badge/agents-9%20supported-orange.svg)](#支持全部-9-大-ai-编程宿主含-google-ai-ultra-全部-7-个官方-pilot-工具)

**一行命令，自动大幅削减 AI 编程 Agent 的冗余上下文膨胀与缓存浪费 —— 零 API Key、零第三方依赖、零配置文件手改。**

写代码时真正把额度烧干的，从来不是你敲的那几句指令，而是 Agent 动不动整本吞进来的几百行大文件、几十 KB 的编译/测试废话日志、全库探索和盲审。`agy-gemini-bridge` 在 **9 大主流 Coding Agent** 中无感拦截这些上下文黑洞（相比裸用原生 Agent：大文件载荷直降 **`-97%`**、长日志直降 **`-90%`**、主模型新输入与缓存读取大幅缩水）—— 完整覆盖 **Google AI Ultra 30 天免费额度 Pilot 的全部 7 款官方工具**（**OpenCode、Pi、omp、Amp、Hermes、OpenClaw、Vercel fx**）以及 **Antigravity (AGY)** 与 **Claude Code** —— 自动把重上下文分析分流到你浏览器里现成的 **Web Gemini**（复用现有登录态，不烧主额度）或本地开源小模型（`127.0.0.1:11435`，零云端 Token），只把高密度摘要与行号锚点还给主模型。

[60 秒一键安装](#60-秒一键部署与激活) · [不用 vs 用之后的真实差距](#不用-vs-启用-agy-gemini-bridge-的真实差距本地实测样例) · [9 大宿主兼容矩阵](#支持全部-9-大-ai-编程宿主含-google-ai-ultra-全部-7-个官方-pilot-工具) · [三大核心黑科技](#核心工作原理为什么能省这么多) · [隐私安全与 FAQ](#隐私安全与常见问题-faq) · [架构深入文档](docs/ARCHITECTURE_DEEP_DIVE.md)

---

## 60 秒一键部署与激活

**环境要求**：Python `3.8+`（核心 100% 纯标准库，零 `pip` / `npm` 依赖）、`git`，支持 Linux / macOS / Windows（及 WSL2）；Chrome `147+` 可选（即使暂不开浏览器，零步原地日志压缩与本地 AST 导航也即装即生效）。

```bash
# Linux / macOS / WSL2 —— 自动探测并无感接通本机所有已装 Agent + 默认开启后台 Sidecar 预热常驻
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash

# 常用可选参数：先干跑预览 / 强行预接全部 7 个 Google AI Ultra Pilot 工具 / 关闭默认后台常驻
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --dry-run
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --hosts ultra
curl -fsSL https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.sh | bash -s -- --no-autostart
```

```powershell
# Windows 10/11 (PowerShell 5.1+ / 7+ —— 零 pip/setuptools 依赖，自动生成 .cmd 包装器)
irm https://raw.githubusercontent.com/tomato991/agy-gemini-bridge/main/install.ps1 | iex
```

### 3 步立刻上手

1. **各宿主无感激活**：
   - **OpenCode V2**：零修改 `opencode.json`，热重载即时生效（已开窗口敲 `/reload`），直接多出原生 `agy_bridge_offload` / `agy_bridge_status` 工具、`<2ms` Sidecar 预热摘要秒命中与大日志原地压缩。
   - **Pi / omp**：敲 `/reload` 或新开会话，零依赖原生扩展自动接管 `before_agent_start`、`tool_result` 并注册 `agy_bridge_offload` / `agy_bridge_status`。
   - **AGY / Claude Code / Amp / Hermes / OpenClaw / fx**：新开一个会话即可自动生效。
2. **3 秒连通免费 Web Gemini（一次性）**：
   - 在已登录 Gemini 的 Chrome 地址栏打开 `chrome://inspect/#remote-debugging` 打开远程调试开关（复用你现有登录态）；**或者**运行 `agy-bridge browser start` 拉起独立 `:9222` 窗口登录一次。
3. **验证与查账**：
   ```bash
   agy-bridge doctor                         # 全量只读体检（所有宿主、Chrome、Sidecar 状态一目了然）
   agy-bridge run "帮我梳理这个项目的核心架构" --project .
   agy-bridge usage --days 7 --show-cost     # 随时查看你本机真实省下的 Token 与成本
   ```

日后又新装了其他 Coding Agent？补跑一句 `agy-bridge setup --hosts auto` 即可增量接通。想彻底卸载？运行 `~/.local/share/agy-gemini-bridge/install.sh --uninstall`（Windows 运行 `.\install.ps1 -Uninstall`），100% 保留你的原有配置、归档与历史遥测。完整参数见 [docs/ONE_CLICK_DEPLOY.md](docs/ONE_CLICK_DEPLOY.md)。

---

## 不用 vs 启用 `agy-gemini-bridge` 的真实差距（本地实测样例）

实际降幅会随仓库大小、单文件长度、模型组合与会话时长波动。下面直接对比 **「不用本工具（原生裸奔 Agent）」** 与 **「启用 `agy-gemini-bridge` (`v3.2.0`)」** 在同一台多仓库研发机上的真实差距（实测样本：连续 `11h` 真实夜间研发 / `1,869` 步 AGY 请求 + 同步 OpenCode V2 会话，零合成测试事件、全程零宕机；裸奔缓存暴雷基线取自 `76` 份真实未加防会话）。任何用户均可在本机通过 `agy-bridge usage --days 7 --show-cost` 跑出自己的真实对照账单。

| 对比维度 | 不用 Bridge（原生裸奔 Agent） | 启用 `agy-gemini-bridge` (`v3.2.0`) | **相对不用时的差距 / 省幅** |
| :--- | :---: | :---: | :---: |
| **主模型新输入计费量 (`U`)** | `100%`（样例等价 `22.94M` 原文） | `73.4%`（实耗 `16.83M`，`6.11M` 分流卸出） | **直降 `-26.6%` 至 `-30.0%`**（剔除自然 TTL `-35.8%`） |
| **每轮滚雪球缓存读取量 (`C`)** | `100%`（样例等价 `455.23M` 未压缩上下文） | `57.6%`（实耗 `262.11M`，免除 `193.12M`） | **直降 `-42.4%` 至 `-43.9%`** |
| **大文件读取载荷 (`>250L` / `>16 KiB`)** | `1.0x` 整本原文直接灌入 | 精炼摘要 + AST 行号（`34.3x` 压缩） | **载荷直降 `-97.1%`**（命中 Sidecar `<2ms`） |
| **测试/构建废话日志与读档 (OpenCode V2)** | `1.0x` 原文直吞（样例 `68` 次共 `1.85 MiB`） | 压缩至 `0.18 MiB`（日志 `10.4x` / Sidecar `18.8x`） | **载荷直降 `-90.3%`**（单夜无感净省 `1.67 MiB`） |
| **中途切换思考档位导致缓存暴雷** | `43.2%` 暴雷（`med -> xhigh` 高达 `76.7%`） | `0.0%`（`model_switch_guard` 锁防） | **直接清零（`-43 ~ -77 pp`）** |
| **活跃对话缓存稳定性 (`0–30s` 间隔)** | `1.89%` miss（有效利用率 `77.4%`） | `0.16%` miss（有效利用率 `84.1% – 88.5%`） | **活跃 miss 暴降 `~12 倍`**（利用率 `+6.7 ~ +11.1 pp`） |
| **重度探索 / 盲审的额度消耗来源** | `100%` 燃烧付费主模型 / Ultra 额度 | 分流至免费 Web Gemini / 本地 `:11435`（卸出 `8.22M`） | **Autopilot 成功率 `95.9%`**（`0` 笔未闭合异常） |

> **本组本地实测样本统计摘要**：连续运行时长 `11.0h` · `1,869` 步 AGY 请求（`90` 个会话）+ `68` 次 OpenCode V2 无感拦截（`62` 次原地压缩 + `6` 次 `<2ms` 跨宿主 Sidecar 摘要秒命中）· `167` 笔完成卸載任务（Autopilot `162/169` 成功，`0` 笔未闭合）· 硬拦截 `shell` 绕过率 `0.0%`（`0/9`）· 零步摘要复读率 `0.0%`（`0/3`）。

---

## 支持全部 9 大 AI 编程宿主（含 Google AI Ultra 全部 7 个官方 Pilot 工具）

| 宿主工具 | Ultra Pilot | 一键安装自动接入项 | 开箱无感体验 |
| :--- | :---: | :--- | :--- |
| **OpenCode V2** | 支持 | `~/.config/opencode/plugins/opencode-agy-bridge` *（零改 `opencode.json`）* | `<2ms` 跨宿主命中 Sidecar 摘要、大日志/大文件原地压缩、Code Mode 原生工具 `agy_bridge_offload` / `agy_bridge_status`、`guard.json` 实时热同步 |
| **Pi** (`pi-coding-agent`) | 支持 | `~/.pi/agent/extensions/agy-gemini-bridge` + `~/.pi/agent/skills/` | 零依赖原生 TS/ESM 扩展：`before_agent_start`、`tool_result` Sidecar 命中与压缩、纯 JSON Schema `agy_bridge_offload` / `agy_bridge_status` |
| **omp** (`oh-my-pi`) | 支持 | `~/.omp/extensions/agy-gemini-bridge` + `~/.omp/agent/skills/` | 复用同源零依赖扩展（规避编译版内部导入失效坑）+ Skill |
| **Amp** | 支持 | `~/.config/amp/settings.json`（`amp.mcpServers`，带 `.bak`）+ Skill | 幂等写入原生 MCP 服务 + Agent Skill |
| **Hermes Agent** | 支持 | `~/.hermes/config.yaml`（带标记块保留原注释 + `.bak`）+ Skill | 幂等写入 `mcp_servers` + Skill |
| **OpenClaw** | 支持 | `~/.openclaw/skills/agy-gemini-bridge` + `~/.agents/skills/` | 自动发现分流 Skill + CLI |
| **Vercel fx** | 支持 | `~/.fx/skills/agy-gemini-bridge` + `~/.agents/skills/` | 自动发现分流 Skill + CLI |
| **Antigravity (AGY)** | 核心 | `~/.gemini/config/plugins/agy-gemini-bridge` + `~/.agents/skills/` | 完整 5 生命周期钩子、零步 `PostToolUse` AST/摘要覆写、零重启 Hot-MCP |
| **Claude Code** | 核心 | `~/.claude/settings.json`（4 生命周期钩子，带 `.bak`） | 读写预算守卫、大日志压缩与自动分流提示 |

---

## 核心工作原理：为什么能省这么多？

![Why agy-gemini-bridge v3.2.0](assets/why_agy_bridge_advantages.svg)

1. **零步原地压缩 + 跨宿主 `<2ms` 共享 Sidecar 摘要缓存**：
   - 不靠烦人的报错硬拦截打断 Agent 思路，而是在工具返回结果瞬间原地净化：超过 `8 KiB` 的测试/构建废话日志原地提炼为「开头 + `FAILED/Traceback` 诊断块 + 结尾」（原始全文安全落盘 `~/.cache/agy-guard/`），合法 JSON 与 `diff --git` 补丁原样放行绝不破坏。
   - **AGY、OpenCode V2、Pi、omp 共享同一套 SHA-256 预热摘要缓存（`04_SNAPSHOTS/digests/by_sha/`）** —— 后台刚预热过的大文件，在任意一个宿主里打开都能在 **`<2ms`** 内直接秒出 Web Gemini 深度摘要 + AST 精确行号，不花一分钱云端 Token。
2. **后台常驻副驾驶（Swarm Sidecar：Linux `systemd` / macOS `launchd`）**：
   - 趁你平时写代码、浏览器标签空闲时静默干三件事：提前把高频大文件喂给免费 Web Gemini 生成预热摘要、自动对活跃 Git Worktree 增量 Diff 做盲审预警、以及离线零 LLM 压缩失败日志。
   - 安装时默认开启并打印清晰提示；随时一行命令停用或用 `agy-bridge guard mode off` 让全部宿主即时静默（无需重启任何软件）。
3. **纯标准库多池路由、零重启 Hot-MCP 与 Worktree 协作**：
   - 重规划/盲审走 Web Gemini `4 Neon / XHigh`，常规摘要与日常分析走 `4 Hydrogen / High`，短文本分流走可选本地小模型 `:11435`（零云端 Token），并严格控制前台同步等待 `<= 45s`，死死避开 `45–60s` 提示词缓存过期悬崖。
   - 内置**零重启 Hot-MCP**（`agy-bridge upgrade` 平滑热切代码不掉线）、**`AGY_PATCH_V1` 双端补丁工厂**以及纯标准库 SQLite WAL **`collab` 多 Worktree 协作看板**（MIT 致谢 `mingzi206-gh/GemBridge`）。

![System Architecture](assets/architecture.svg)

---

## 高频常用命令

```bash
agy-bridge doctor                         # 只读体检：检查全部 9 宿主、Chrome、Sidecar 与版本状态
agy-bridge run "审计鉴权模块隐患" --project . --files src/auth.py src/jwt.py
agy-bridge run "盲审我这次改动" --diff --preset wish-audit
agy-bridge usage --days 7 --show-cost     # 查看真实省流率、Wave10 CPT 账本与多宿主省流战报
agy-bridge sidecar status                 # 查看后台预热副驾驶运行状态与限流保护器
agy-bridge guard mode hybrid|advisory|off # 实时切换守卫模式（AGY/OpenCode/Pi/omp 同步生效）
agy-bridge upgrade                        # 零重启热更新（拉代码 + 预检 + Hot-MCP 平滑切换）
agy-bridge collab list                    # 查看多并行 Git Worktree 协作看板
```

---

## 隐私安全与常见问题 FAQ

- **会上传我的私密代码或密钥吗？**
  - `sanitizer.py` 在任何内容离开本机前自动剔除 `.env`、私钥、JWT/OAuth/API Key、代理凭据和个人路径。
  - 在任何敏感私有仓库根目录放一个 `.agy-bridge-policy.toml`（写入 `airgap = true`）即可硬禁止任何外部上传，同时保留本地 `:11435` 模型与零步原地压缩。
  - 全程 **100% 本地运行、零遥测上报、零第三方依赖**。详见 [SECURITY.md](SECURITY.md)。
- **我没装 Antigravity (AGY)，只用 OpenCode / Pi / Claude Code 能用吗？**
  - 完全可以！安装器自动跳过未安装的宿主，零步原地压缩、跨宿主 Sidecar 预热、以及 OpenCode/Pi 原生 `agy_bridge_offload` 工具全部独立可用。
- **不想开后台常驻怎么关？**
  - 安装时加 `--no-autostart`；装完后随时可停用：
    - Linux：`systemctl --user disable --now agy-bridge-sidecar.service agy-bridge-telemetry.timer`
    - macOS：`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.agy-bridge.sidecar.plist ~/Library/LaunchAgents/com.agy-bridge.telemetry.plist`
- **遇到 Chrome 147+ 弹窗授权或代理限流怎么办？**
  - 运行 `agy-bridge browser connect --wait-allow 60` 在弹窗点 **Allow** 即可；详细排障与 40 个子命令手册见 [docs/ARCHITECTURE_DEEP_DIVE.md](docs/ARCHITECTURE_DEEP_DIVE.md)。

---

## 文档索引与致谢

- [English README](README.md) · [一键部署与回滚指南](docs/ONE_CLICK_DEPLOY.md) · [架构深潜与完整 CLI/配置手册](docs/ARCHITECTURE_DEEP_DIVE.md)
- [Wave 10/11 红蓝对抗实证研究](docs/WAVE10_RED_BLUE_UPGRADE_PLAN.md) · [Web Gemini 实战手册](WEB_GEMINI_SETUP_AND_PLAYBOOK.md)
- [Pi / omp 扩展文档](plugins/pi-agy-bridge/README.md) · [OpenCode V2 插件文档](plugins/opencode-agy-bridge/README.md)
- [更新日志 CHANGELOG](CHANGELOG.md) · [安全与隐私白皮书 SECURITY.md](SECURITY.md) · [贡献指南 CONTRIBUTING.md](CONTRIBUTING.md)

致谢：离线零 LLM 日志压缩器与 SQLite WAL Worktree 协作看板（`collab`）基于 MIT 协议参考并适配自 `mingzi206-gh/GemBridge` v0.8.0。

**开源协议**：[MIT License](LICENSE) (`Copyright (c) 2026 agy-gemini-bridge contributors`)。
