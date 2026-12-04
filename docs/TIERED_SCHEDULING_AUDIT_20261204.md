# 多模型分层调度与 Token 降耗：问题清单与改进方案

> **版本**：v1.0 ｜ **日期**：2026-12-04 ｜ **来源**：agy-bridge 卸载 Web Gemini（4 Neon / XHigh）深度评审 + 本机只读自查
> **范围**：Antigravity 工作站全局规则、guard.json、agy-fast / agy-gemini-bridge 插件、模型路由策略
> **状态**：P0-1/2/3 已落地，P0-4 与 P1/P2 待办

---

## 1. 背景与目标

参考工程最佳实践（路遥关于 Gemini 4 Neon / Hydrogen / Carbon 与 agy-fast 的分层分享）：

1. **角色拆解**：Neon = 规划/验收，Hydrogen = 常规执行，Carbon = 重型长任务；避免单一模型包揽全部并自任裁判。
2. **思考档位克制**：多步任务默认 `High`，不无脑全程 `XHigh`；失败升级再调档。
3. **减少无效往返与上下文膨胀**：批量工具调用、结构化交接、缓存友好前缀。
4. **agy-fast 本地 MCP 批处理**：已接入（5 工具 eager 加载），持续优化调用合并。

## 2. 今日遥测基线（改进前快照，2026-12-04）

| 指标 | 数值 | 备注 |
|------|------|------|
| 完成任务 | 39 | browser-harness=36，自动=3 通道未明 |
| Bridge 消耗 | ~1.95M tokens | AGY 净节省（4x 口径）~7.27M |
| 平均压缩率 | 27.16x | 卸载收益显著 |
| 延迟 | p50=44s / p95=90s | browser-harness 通道冷启动开销 |
| 自动触发转化率 | 77.8% | advisory 模式下用户采纳率 |
| **模型分布** | **4 Neon=25 / 自动=6 / 4 Hydrogen=4** | **严重倒挂**，与"Hydrogen 为执行主力"目标相悖 |
| background_dispatched_triggers | 0 | existing-only 策略下预派发不触发（设计行为） |
| 14 天历史基线 | 全量均输入 208.2K tokens/步 | Neon 系 26.9% 步数占 45.6% 花销 |

## 3. 问题清单与改进方案

### P0 立即做（止血与合规红线）

#### P0-1 ✅ 已完成：AGENTS.md 超 24KB 红线

- **问题**：文件达 24,322B，`install.sh` 门禁 `>= 24000` 即拒绝同步（`keeping existing file`），继续追加条款会静默失败。
- **根因**：路由/看板/协同细则与 `auto-swarm` SKILL.md（12.9KB，L3 触发时自动加载）重复维护。
- **已执行**：`AGY_ORCHESTRATION.md` §3/§4 压缩为指针引用（6,092B → 4,262B），重组后 AGENTS.md = **22,492B**（余量 ~1.5KB）。
- **备份**：`~/.ai-shared/AGY_ORCHESTRATION.md.bak-20261204-slim`、`~/.gemini/config/AGENTS.md.bak-20261204-tiering`
- **后续红线**：新增全局规则前先检查 `wc -c`；领域细则一律下沉到对应 skill，正文只留触发条件与入口。

#### P0-2 ✅ 已完成：模型分布倒挂（Neon 25 vs Hydrogen 4）

- **问题**：日常任务被大量路由至 `default_heavy_model`（4 Neon），`trigger_sensitivity=proactive` 放大误判成本。
- **已执行**：`trigger_sensitivity: proactive → balanced`。
- **待观察**：若 3-5 天后 Neon 占比仍 >50%，说明误判在 `agy_guard.py` 分类器规则本身而非灵敏度，需审查 `heavy_intent` 判定正则（下一步候选动作）。
- **回滚**：`cp ~/.config/agy-gemini-bridge/guard.json.bak-20261204-tiering ~/.config/agy-gemini-bridge/guard.json`

#### P0-3 ✅ 已完成：guard.json 补齐护栏字段

- **问题**：缺失败重试、升级次数与预算熔断，失败循环可能放大 Neon 占比。
- **已执行**：新增 `max_escalations_to_heavy=2`、`budget_fallback_model=4 Hydrogen`（bridge 对未知键惰性，advisory 模式下不影响现有逻辑，供后续 enforce 模式读取）。
- **未加** `daily_token_budget`：阈值缺乏历史分位数支撑，先以 `/bridge-usage today` 人工观察，积累 1-2 周数据后再定（建议初值 = 历史日均 1.2~1.5x）。

#### P0-4 📋 待办：遥测"自动"标签归一化

- **问题**：6 条记录模型标签为"自动"，模型分布统计失真，无法判断 `RESOURCE_EXHAUSTED` 热切后的实际落点。
- **方案**：在 bridge 遥测上报/聚合层将"自动"解析为实际生效模型 ID，或标记 `unresolved_auto` 单独分桶；需先补齐底层回传字段再做历史回填。
- **暂缓原因**：涉及 `~/.local/share/agy-gemini-bridge/bridge.py` 源码改动，风险高于收益。
- **触发条件**：若"自动"桶占比持续 >15%，启动该项。

### P1 建议做（模式切换与闭环验证）

#### P1-1 📋 advisory → enforce 切换门禁

- **前置条件**（全部满足才切）：
  1. `4 Hydrogen` 执行占比显著回升，`4 Neon` 仅覆盖规划/验收/重型；
  2. AGENTS.md 稳定 <24,000B（本轮已达成 22,492B）；
  3. P0-3 护栏生效且无异常熔断记录。
- **切换方式**：先低风险任务灰度 2-3 天，保留一键回退 `advisory`（`mcp_agy-gemini-bridge_bridge_autopilot(action="advisory")`）。

#### P1-2 📋 日常"分层是否生效"检查清单

每日收工前对照（或 `/bridge-usage today` 后核对）：

| # | 检查项 | 健康阈值 | 异常处置 |
|---|--------|----------|----------|
| 1 | `4 Hydrogen` 执行占比 | 明显高于 `4 Neon` | 占比倒挂 → 查 P0-2 分类器 |
| 2 | `XHigh` 使用范围 | 仅 Planner/根因/失败升级 | 泛滥 → 提醒档位克制条款 |
| 3 | 自动触发转化率 | ~77.8% 基线，无异常飙升 | 骤降 → 查触发器或灵敏度 |
| 4 | 延迟 p50/p95 | 44s/90s 基线 ±30% | 恶化 → 查 browser-harness 通道健康 |
| 5 | `RESOURCE_EXHAUSTED` 热切次数 | 平稳无激增 | 激增 → 配额耗尽前兆，降档 |

#### P1-3 📋 前缀缓存与会话交接治理

- **问题**：14 天均输入 208.2K tokens/步；browser-harness=36 通道 p50=44s 含冷启动开销。
- **方案**：静态规则与工具说明置顶保持前缀稳定，避免每步改写提示词前缀；会话交接压缩为结构化摘要（保留核心文件路径与验收标准，防多轮任务丢约束）。

### P2 可选（精细化调优）

| 编号 | 事项 | 触发条件 |
|------|------|----------|
| P2-1 | Carbon 独立分流槽位（重型长任务与 Neon 规划解耦） | 重型长任务频发时 |
| P2-2 | `max_concurrent_bg_jobs` / `bg_dispatch_max_chars` 微调 | 恢复后台预派发或提升 Hydrogen 吞吐后 |
| P2-3 | Cairn 开发期轻量预热替代方案 | 实测能降低 p95 且不干扰 Cairn 调试时 |

## 4. 已验证的既有合理设计（勿动）

- 模型三层路由（Neon XHigh Planner / Hydrogen High 执行 / Carbon 手动备用）与配额热切链
- agy-fast 批处理路由表与延迟卫生规则
- agy-guard 两段式大文件卸载门禁（今日 27.16x 压缩、7.27M tokens 净节省）
- L1/L2/L3 三级路由阈值与 Land-before-Kill 工作树协议

## 5. 回滚索引

| 文件 | 备份 |
|------|------|
| guard.json | `~/.config/agy-gemini-bridge/guard.json.bak-20261204-tiering` |
| AGENTS.md | `~/.gemini/config/AGENTS.md.bak-20261204-tiering` |
| AGY_ORCHESTRATION.md | `~/.ai-shared/AGY_ORCHESTRATION.md.bak-20261204-slim` |

## 6. 变更日志

- **2026-12-04 v1.0**：初版。完成只读自查 + bridge 深度评审；落地 P0-1（瘦身 22,492B）、P0-2（balanced）、P0-3（护栏字段）；记录 P0-4/P1/P2 待办。

---

## 7. 追加：AGY 住宅车道流量挤占事件与监控（2026-12-04 16:48）

### 事件根因
- **现象**：Chrome 打开 Google 极慢（15s+ 超时），但 `curl` 经 7890 机场正常。
- **根因**：今日（2026-12-04）起 `agy-t`/`.bashrc` 将 AGY 默认出口钉死住宅 relay `127.0.0.1:7897`（IPRoyal/Verizon 静态美国出口，规避机场 `FAILED_PRECONDITION` 地区风控）。AGY 的模型 API 数据面 `daily-cloudcode-pa.googleapis.com` 大上传（实测 131.7MB/10min，占 7897 总流量 99%）与 Chrome 的 Google 认证流量挤在同一条住宅窄带上，Chrome 请求排队超时。
- **关键认知**：AGY 的 API 流量与 OAuth 认证**必须同出口**（同账号 IP 跨国家/ASN 会触发 Google 风控），不能简单分流到机场。

### 已建立监控
- **服务**：`systemctl --user status agy-traffic-monitor.service`（开机自启）
- **脚本**：[agy_traffic_monitor.py](file:///home/liangweiyu/.proxy-watchdog/agy_traffic_monitor.py)，每 60s 采样 journalctl 中 7897 relay 的各域名上下行
- **数据**：`~/.proxy-watchdog/agy_traffic_monitor.jsonl`（全样本）、`~/.proxy-watchdog/agy_traffic_monitor.alerts`（告警）
- **告警阈值**：单域名 1min 上行 >30MB WARN / >80MB CRIT；7897 连接数 >100 WARN
- **查看**：`journalctl --user -u agy-traffic-monitor -f`（实时）或 `tail -f ~/.proxy-watchdog/agy_traffic_monitor.jsonl`

### 待决策（晚点处理）
1. **PAC 绕行**：`config.json` 的 `pac.residential_proxy` 改 `7890`（浏览器 Google 走机场，AGY 继续住宅）——一行改动，可回滚，但 Google 账号看到机场 IP 可能触发重新验证。
2. **源头瘦身**：查 `daily-cloudcode-pa` 131.7MB/10min 上行的构成（是否大上下文重复发送/attachment 未压缩），从 AGY 侧减流量。
3. **错峰**：AGY 大流量任务运行时避免浏览器 Google 操作。
