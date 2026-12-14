[English](README.md) | [简体中文](README.zh-CN.md)

# agy-gemini-bridge

[![Release](https://img.shields.io/badge/release-v3.2.0-blue.svg)](CHANGELOG.md)
[![CI](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/tomato991/agy-gemini-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python 3.8+ Zero Deps](https://img.shields.io/badge/python-3.8%2B%20stdlib%20only-3776AB.svg)](pyproject.toml)
[![Tests: 921 Offline](https://img.shields.io/badge/tests-921%20offline-brightgreen.svg)](.github/workflows/ci.yml)
[![Agents: 9 Supported](https://img.shields.io/badge/agents-9%20supported-orange.svg)](#支持全部-9-大-ai-编程宿主含-google-ai-ultra-全部-7-个官方-pilot-工具)

**一行命令，自动大幅削减 AI 编程 Agent 的冗余上下文膨胀与缓存浪费 —— 零 API Key、零第三方依赖、零配置文件手改。**

写代码时真正把额度烧干的，从来不是你敲的那几句指令，而是 Agent 动不动整本吞进来的大文件探索、几十 KB 的编译/测试废话日志、全库扫描和盲审。`agy-gemini-bridge` 覆盖 **9 大主流 Coding Agent** —— 完整支持 **Google AI Ultra 30 天免费额度 Pilot 的全部 7 款官方工具**（**OpenCode、Pi、omp、Amp、Hermes、OpenClaw、Vercel fx**）以及 **Antigravity (AGY)** 与 **Claude Code** —— 默认保留原生文件读取结果不破坏编辑上下文，同时原地压缩冗长构建/测试日志、提供 `<2ms` 隔离作用域 Sidecar 摘要缓存，并将重上下文探索与盲审自动分流至你浏览器里现成的 **Web Gemini** 或本地开源小模型（Linux `127.0.0.1:11435` 或 macOS 自动发现的回环 `oMLX :9999`，零云端 Token）。

[60 秒一键安装](#60-秒一键部署与激活) · [实测基准与遥测](#实测基准与真实遥测) · [9 大宿主兼容矩阵](#支持全部-9-大-ai-编程宿主含-google-ai-ultra-全部-7-个官方-pilot-工具) · [三大核心黑科技](#核心工作原理为什么能省这么多) · [隐私安全与 FAQ](#隐私安全与常见问题-faq) · [架构深入文档](docs/ARCHITECTURE_DEEP_DIVE.md)

---

## 60 秒一键部署与激活

**环境要求**：Python `3.8+`（核心 100% 纯标准库，零 `pip` / `npm` 依赖）、`git`，支持 Linux / macOS / Windows（及 WSL2）；Chrome `147+` 可选（即使暂不开浏览器，零步原地日志压缩与本地 AST 导航也即装即生效）。

```bash
# Linux / macOS / WSL2 —— 自动探测并无感接通本机所有已装 Agent + 默认开启后台 Sidecar 常驻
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
   - **OpenCode V2**：零修改 `opencode.json`，热重载即时生效（已开窗口敲 `/reload`），直接多出原生 `agy_bridge_offload` / `agy_bridge_status` 工具、`<2ms` Sidecar 摘要命中与大日志原地压缩。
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

## 实测基准与真实遥测

实际省幅会随仓库体量、单文件长度、模型组合与交互节奏波动。下表给出**适用于所有上下文卸载类工具的客观 100 分评价矩阵**与最新冻结观测结果（非因果 A/B 对照；同主机 `>=3` 活跃工作日 / `>=300` 任务的配对实测仍在进行中）。任何用户均可在本机通过 `agy-bridge usage --days 7 --show-cost` 跑出自己的真实账单。

### 最新本地观测结果

| 汇总维度 | PR #65 后最新实测 (`3.70h`, `337f344`) | `2026-12-13` 全天累计 (`22.15h`) | `v3.2.0` 历史本地对照 (`11.0h`) |
| :--- | :--- | :--- | :--- |
| **样本范围与分流** | `2,403` 步 AGY（`2,209` App + `194` CLI，`39` 会话）；`153` 任务（`126` Web / `23` AST / `4` 回环 `oMLX`） | `11,046` 步 AGY（`10,017` App + `1,029` CLI，`121` 会话）；`536` 任务（含当日升级前时段） | `1,869` 步 AGY（`90` 会话）+ `68` 次 OpenCode V2 拦截；`167` 任务 |
| **全口径上下文节省** | 新输入 **`-28.22%`**（卸出 `7.74M` / 实耗 `19.68M`；ex-TTL `-32.84%`）；缓存读 **`-34.40%`**（免除 `+300.12M`）；回撤仅 `14.1K` | 新输入 **`-17.52%`**（`21.20M` / `99.81M`；ex-TTL `-20.94%`）；缓存读 **`-25.53%`**（免除 `+913.70M`）；回撤 `67.0K` | 新输入 **`-26.6%`**（ex-TTL `-35.8%`）；缓存读 **`-42.4%`**（免除 `+193.12M`）；OpenCode 噪日志 `-90.3%` |
| **延迟、缓存与稳定性** | `p50 17.48s` / `p95 28.19s`；缓存命中 `96.68%`；`expired_redo=0` 且 `queue_wait=0`；`U_bridge 66.67%`；Sidecar 命中 `79.09%`；`:11435` 误探测 **0 次**；`18/19` 成功（`1` 笔 360s Web 超时） | `p50 16.25s` / `p95 26.89s`；缓存命中 `96.39%`；`expired_redo=0` 且 `queue_wait=0`；`U_bridge 65.25%`；Sidecar 命中 **`85.96%`**（`300/349`）；`0` 未闭合/错配 | 切思考档位暴雷 `0.0%`；活跃间隔 miss `0.16%`；Autopilot `95.9%` 完成（`0` 未闭合） |

### 客观 100 分评价评分矩阵（防刷分口径）

专用于横向评估各类 AI 编程上下文卸载工具，拒绝只晒单次压缩比（`34x/480x`）或剔除失败任务刷分；通过**硬顶封顶规则**防止“省了输入却爆了缓存”或拿短窗观测冒充因果结论：

| 评价维度 | 权重 | 客观计分档位与防刷分硬闸门 | `337f344` (`3.70h`) 实测得分 |
| :--- | :---: | :--- | :---: |
| **1. 真实净省流** | **30 分** | 扣 `Read clawback` 后的全口径 `eta_in`（`>=30%` 得 18、`>=25%` 得 15、`>=18%` 得 11）+ `eta_cache`（`>=35%` 得 12、`>=25%` 得 9）。单次压缩比与单独 `ex-TTL` 不计分。 | **`24 / 30`**（`28.22%` 得 15；`34.40%` 得 9） |
| **2. 提示词缓存安全** | **25 分** | 工具责任 `mid_zero`（`expired_redo + queue_wait` 为 `0%` 得 12）+ `eff_util`（`>=85%` 得 8）+ `cache_hit`（`>=95%` 得 5）。**硬闸门**：工具责任 `mid_zero > 2%` 总分封顶 `<= 60`。 | **`25 / 25`**（`0/0`；`87.21%`；`96.68%`） |
| **3. 采纳率、命中与延迟** | **20 分** | `p95 <= 30s`（8 分，`<=45s` 得 5，`>45s` 得 0）+ `U_bridge >= 65%`（6 分）+ `sidecar_hit >= 75%`（6 分）。直接暴露旁路流失与后台空转。 | **`20 / 20`**（`28.19s`；`66.67%`；`79.09%`） |
| **4. 可靠性与记账完整** | **15 分** | 未闭合与遥测错配均为 `0`（5 分）+ `err_rate <= 2%`（6 分，`<=6%` 得 4，`>10%` 得 0）+ 统一 App+CLI 且剔除合成事件（4 分）。丢弃失败任务直接取消计分资格。 | **`13 / 15`**（`0/0` 得 5；`5.26%` 得 4；台账 4） |
| **5. 因果与质量闭环** | **10 分** | 同主机配对/holdout（`>=3` 活跃工作日且 `>=300` 任务）证明净 `eta_net`（5 分）+ `wave15a_canary_gate` 质量无损验证（5 分）。**硬闸门**：未闭环前最高 `90/100`（`暂定观测分`）。 | **`0 / 10`** *（收样中 `COLLECTING`）* |
| **总分** | **100 分** | **运行期实测分（`P1-P4`：`82 / 90`）+ 因果与质量分（`P5`：`0 / 10`）** | **`82 / 100`（暂定观测分）** |

> 完整分档细则、原始分子分母、异机升级前 `72h` Linux 参考数据、样本排除规则与可复现命令，请见 **[docs/benchmarks/README.md](docs/benchmarks/README.md)**。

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
| **Antigravity (AGY)** | 核心 | `~/.gemini/config/plugins/agy-gemini-bridge` + `~/.agents/skills/` | 完整 5 生命周期钩子、默认保留原生读档的温和分流提示、大日志原地压缩、Desktop App + CLI 统一用量监控、零重启 Hot-MCP |
| **Claude Code** | 核心 | `~/.claude/settings.json`（4 生命周期钩子，带 `.bak`） | 读写预算守卫、大日志压缩与自动分流提示 |

---

## 核心工作原理：为什么能省这么多？

![Why agy-gemini-bridge v3.2.0](assets/why_agy_bridge_advantages.svg)

1. **无损读档温和提示 + 原地日志压缩 + 四元组隔离 `<2ms` Sidecar 缓存**：
   - 默认不覆写、不硬拦截主模型对源码文件的原生读取（超大读档仅给温和卸载提示，保障编辑上下文精确无损），同时在工具返回瞬间原地压缩超过 `8 KiB` 的测试/构建废话日志为「开头 + `FAILED/Traceback` 诊断块 + 结尾」（原始全文安全落盘 `~/.cache/agy-guard/`），合法 JSON 与 `diff --git` 补丁原样放行绝不破坏。
   - **AGY、OpenCode V2、Pi、omp 共享四元组作用域隔离的 Sidecar 摘要缓存**（`workspace_hash`、`permission_scope`、`file_sha256`、`read_range`，位于 `bridge_work/04_SNAPSHOTS/digests/`）—— 在不串库、不串范围的前提下 **`<2ms`** 秒出 Web Gemini 摘要 + AST 行号。
2. **后台常驻副驾驶（Swarm Sidecar：Linux `systemd` / macOS `launchd`）**：
   - 安装时默认开启自启（可加 `--no-autostart` 跳过），聚焦三类高价值后台任务：活跃 Git Worktree 增量 Diff 盲审预警、活跃脏文件摘要刷新、以及离线零 LLM 压缩失败日志（`log_compactor.py`）。空闲 Chrome 标签预热（`sidecar_idle_prefetch`）默认**关闭（`false`）**，不抢占前台浏览器标签。
   - 受 `guard.json` 实时热控制；随时一句 `agy-bridge guard mode off` 即可让全部宿主即时静默（无需重启任何软件）。
3. **纯标准库多池路由、零重启 Hot-MCP、统一用量监控与 Worktree 协作**：
   - 重规划/盲审走 Web Gemini `4 Neon / XHigh`，常规摘要与日常分析走 `4 Hydrogen / High`，短文本分流走可选本地小模型（Linux `:11435` 或 macOS 自动发现的回环 `oMLX :9999`，支持按端点隔离健康缓存与 macOS `ego-browser` 通道），并设置 `<= 45s` 前台同步延迟预算以尽量避开 `45–60s` 提示词缓存过期悬崖（自然停顿导致的 TTL 过期仍按实记账）。
   - `agy-bridge usage` 统一纳入 **Antigravity Desktop App + CLI** 消耗统计，并内置**零重启 Hot-MCP**（`agy-bridge upgrade` 平滑热切代码不掉线）、**`AGY_PATCH_V1` 双端补丁工厂**以及纯标准库 SQLite WAL **`collab` 多 Worktree 协作看板**（MIT 致谢 `mingzi206-gh/GemBridge`）。

![System Architecture](assets/architecture.svg)

---

## 高频常用命令

```bash
agy-bridge doctor                         # 只读体检：检查全部 9 宿主、Chrome、Sidecar 与版本状态
agy-bridge run "审计鉴权模块隐患" --project . --files src/auth.py src/jwt.py
agy-bridge run "盲审我这次改动" --diff --preset wish-audit
agy-bridge usage --days 7 --show-cost     # 查看真实省流率、Wave10 CPT 账本与多宿主省流战报
agy-bridge sidecar status                 # 查看后台 Sidecar 运行状态与限流保护器
agy-bridge guard mode hybrid|advisory|off # 实时切换守卫模式（AGY/OpenCode/Pi/omp 同步生效）
agy-bridge upgrade                        # 零重启热更新（拉代码 + 预检 + Hot-MCP 平滑切换）
agy-bridge collab list                    # 查看多并行 Git Worktree 协作看板
```

---

## 隐私安全与常见问题 FAQ

- **会上传我的私密代码或密钥吗？**
  - `sanitizer.py` 在任何内容离开本机前自动剔除 `.env`、私钥、JWT/OAuth/API Key、代理凭据和个人路径。
  - 在任何敏感私有仓库根目录放一个 `.agy-bridge-policy.toml`（写入 `airgap = true`）即可硬禁止任何外部上传，同时保留本地模型（`:11435` / macOS 回环 `oMLX :9999`）与原地日志压缩。
  - 全程 **100% 本地运行、零遥测上报、零第三方依赖**。详见 [SECURITY.md](SECURITY.md)。
- **我没装 Antigravity (AGY)，只用 OpenCode / Pi / Claude Code 能用吗？**
  - 完全可以！安装器自动跳过未安装的宿主，原地日志压缩、跨宿主 Sidecar 摘要缓存、以及 OpenCode/Pi 原生 `agy_bridge_offload` 工具全部独立可用。
- **不想开后台常驻怎么关？**
  - 安装时加 `--no-autostart`；装完后随时可停用：
    - Linux：`systemctl --user disable --now agy-bridge-sidecar.service agy-bridge-telemetry.timer`
    - macOS：`launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.agy-bridge.sidecar.plist ~/Library/LaunchAgents/com.agy-bridge.telemetry.plist`
- **遇到 Chrome 147+ 弹窗授权或代理限流怎么办？**
  - 运行 `agy-bridge browser connect --wait-allow 60` 在弹窗点 **Allow** 即可；详细排障与 40 个子命令手册见 [docs/ARCHITECTURE_DEEP_DIVE.md](docs/ARCHITECTURE_DEEP_DIVE.md)。

---

## 文档索引与致谢

- [English README](README.md) · [基准测试与真实遥测台账](docs/benchmarks/README.md) · [一键部署与回滚指南](docs/ONE_CLICK_DEPLOY.md) · [架构深潜与完整 CLI/配置手册](docs/ARCHITECTURE_DEEP_DIVE.md)
- [Wave 10/11 红蓝对抗实证研究](docs/WAVE10_RED_BLUE_UPGRADE_PLAN.md) · [Web Gemini 实战手册](WEB_GEMINI_SETUP_AND_PLAYBOOK.md)
- [Pi / omp 扩展文档](plugins/pi-agy-bridge/README.md) · [OpenCode V2 插件文档](plugins/opencode-agy-bridge/README.md)
- [更新日志 CHANGELOG](CHANGELOG.md) · [安全与隐私白皮书 SECURITY.md](SECURITY.md) · [贡献指南 CONTRIBUTING.md](CONTRIBUTING.md)

致谢：离线零 LLM 日志压缩器与 SQLite WAL Worktree 协作看板（`collab`）基于 MIT 协议参考并适配自 `mingzi206-gh/GemBridge` v0.8.0。

**开源协议**：[MIT License](LICENSE) (`Copyright (c) 2026 agy-gemini-bridge contributors`)。
