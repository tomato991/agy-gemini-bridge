# Bridge 阶段 0：会话归属埋点（2026-12-04）

> 状态：**已完成并验证** ｜ 性质：纯增量、零行为变化、可随时回滚
> 前置评审：Kiro (amazon-ergo) 交叉评审 + 本机 AGY 数据分析

## 1. 背景与目标

用户希望最大化 agy-gemini-bridge 的 offload 量以节省 AGY 云端配额。今日实测发现：

- bridge 完成 offload **43** 次，但按 task_type 合计 **49**、按 model 合计 **45**，**计数口径不一致**；
- guard 自动钩子今日评估 19 次全部 `below_threshold`，0 次自动派发 —— 43 次几乎全是 **Agent 主动调用**；
- `offload_events.jsonl` **缺会话归属字段**，无法回答"哪个会话调了哪次、省了多少"。

Kiro 评审结论：方向 B（Agent 主动扩量）短期空间远大于方向 A（guard 调灵敏度），但**必须先把账算清（阶段 0），再精细化扩量（阶段 1+）**，否则在糊涂账上扩量有"轻活也甩 bridge 白等 52s / 重试虚增调用量"的风险。

## 2. 本次改动（阶段 0）

**唯一改动文件**：`~/.gemini/config/plugins/agy-gemini-bridge/scripts/mcp_server.py`（L462-L478）

在 `bridge_run` 入口加 15 行兜底逻辑：当调用方未传 `trigger_id`/`decision_id` 时——

- 从环境变量 `ANTIGRAVITY_CONVERSATION_ID` 读会话标识，生成 `trigger_id = agent:<会话前8位>`；
- 生成 `decision_id = uuid4().hex[:16]` 串联同一次 run 的 start/end/collect；
- 调用方已传值则尊重原值；整段 `try/except` 包裹，**埋点失败绝不影响 offload 主流程**。

关键架构事实：bridge **不是常驻服务**，每个 AGY 会话各拉起一个 `mcp_server.py` 进程（今日 9 个）。因此：

- 无需重启任何服务；当前运行中的会话继续用旧代码（零影响）；
- 新拉起的会话自动用新代码，开始记录会话归属。

## 3. 验证证据（全部通过）

| 验证项 | 结果 |
|---|---|
| 语法检查 `ast.parse` | ✓ syntax OK |
| 兜底逻辑单测（空值填充 / 尊重调用方 / 无会话兜底） | ✓ 3 用例全过 |
| `test_usage_and_autotriggers.py` | ✓ 7 passed |
| `test_analytics.py`（报表口径） | ✓ 24 passed |
| 模拟新会话进程跑真实改动代码块 | ✓ `trigger_id=agent:99998888` 归属正确 |

**回滚备份**：
- `~/.gemini/config/plugins/agy-gemini-bridge/scripts/mcp_server.py.bak-20261204-172841`
- `~/.local/share/agy-gemini-bridge/bridge.py.bak-20261204-172806`
- `~/.local/share/agy-gemini-bridge/telemetry/*.bak-20261204-172806`

## 4. 后续计划（阶段 1 准入门槛）

新代码自然积累 **1~2 天**（或 ≥30 次带归属 offload）后做对账，**全过以下门槛才进阶段 1 精细化扩量**：

| 检查项 | 达标线 |
|---|---|
| 计数差异可解释 | 43/45/49 类不一致能说出原因 |
| 事件关联率 | ≥95% offload 挂上会 ID |
| 净节省基线表 | 按 task_type/model 列出日净节省，作为扩量对照基准 |

阶段 1 要点（达标后执行）：规则从"≥3 大文件才读 bridge"改为白名单（blind-audit/architecture 且预计 C_local≥40k）或 ≥2 大文件跨文件综合；灰区(15k~40k)只走后台；加 `session+turn+task_fingerprint` 去重（目标重复率≤1%）；目标 1x 净省≥2.39M/日、4x≥9.55M/日（+20%），S/W 降幅≤20%，失败率≤10%。

阶段 2/3（远期）：guard 白名单 shadow（不全局 proactive）；按延迟分解决定是否启用 warm tab。

## 5. 关联文档

- 今日分层调度审计：`docs/TIERED_SCHEDULING_AUDIT_20261204.md`
- Kiro 评审原始输出：本会话 artifact / `.system_generated/steps/2065/output.txt`

## 6. 加载验证与自发率对照实验（2026-12-04 补）

阶段 0A 只读验证结论（Kiro 评审要求的"规则/工具加载验证 + 合成重任务测试"）：

| 检查项 | 结果 |
|---|---|
| 全局规则是否含 bridge 触发条件 | ✅ 在 `plugins/agy-gemini-bridge/rules/AGENTS.md`（always-on 注入）+ `~/.ai-shared/AGY_GEMINI_BRIDGE_GUARD.md`（硬门禁） |
| `bridge_run` 工具对模型可见可调 | ✅ 本会话实测 `bridge_usage` 调用成功 |
| guard 提醒后模型跟进率 | `triggers_followed` 19/25 = **76%**（提醒到位时模型愿意调） |

**两个合成对照实验（用户不提 bridge，观察 Agent 是否自发）：**

| 实验 | 任务 | 该调吗 | Agent 实际 | 判定 |
|---|---|---|---|---|
| 重任务 | 4 个 >1300 行文件跨文件架构审计 | ✅ | ✅ 自发 offload（blind-audit + 4 Neon/XHigh 后台），本地只做行号级交叉验证 | **recall ✓** |
| 轻任务 | 单文件 104 行问版本号 | ❌ | ✅ 正确本地直通（引用规则第5条"琐碎本地工作不卸载"） | **precision ✓** |

**关键修正**：先前判断"Agent 从不自发调 bridge"**不准确**。真相是——当任务命中硬门禁（≥3 大文件全文推理）时 Agent 会自发调；之前统计的"34 个未提 bridge 的会话没调"，是因为它们大多是**不够重的短任务**（本就不该调）。Agent 决策复盘原话："规则在我这起了决定性作用，我把它当作硬性 pre-flight 门禁执行了。"

**真正剩余的自发率缺口**：(1) "够不够重"的边界模糊地带（如 2 个大文件）Agent 可能不调；(2) 短会话中少数该调未调的需标注才能算清真实自发率分母。

**附带产出**：重任务实验顺手完成一份 agy-gemini-bridge 架构盲审，发现 3 个 Critical 缺陷（遥测污染 / 后台任务 Lost Update / 同步队列崩溃丢数据），全部经本地逐行核实，已记入 `README.md` Known Issues 与 `CHANGELOG.md` [Unreleased]。

## 7. 缺口对账修正（2026-12-04 补）

对"完全没调 bridge"的会话做全量标注（重任务信号 / 文件提及数 / transcript 长度三维判定），结果**推翻缺口 2**：

| 标注维度 | 结果 |
|---|---|
| 未调 bridge 的会话 | 33 个 |
| 有重任务信号（审计/架构/跨文件/≥3大文件） | **0 个** |
| 提及 ≥2 个文件 | **0 个** |
| transcript 异常长（>3000 行） | **0 个** |

**结论**：
- **缺口 2（该调未调）不存在** —— 33 个未调会话全是真轻任务（单行命令/小问答/状态查询/子智能体后台任务），Agent 没有漏调。
- **缺口 1（边界模糊地带）成为唯一真实空间** —— 当前"≥3 大文件才调"的门槛把一部分"2 个大文件需跨文件综合"的边界活归入了"轻任务"放走。这是提升 recall 的唯一抓手。
- **当前 Agent offload 判断 precision 很高**（不乱调），剩下的唯一权衡是：**是否牺牲少量 precision 换 recall**，把门槛降到"≥2 个大文件且确需跨文件综合"。这需要灰度验证 S/W（净节省/ Web 消耗）不显著恶化后才可放量。

**对阶段 1 的影响**：阶段 1 的扩量重点从"堵漏"改为"下探边界"——优先做"2 个大文件"灰区任务的后台 offload 灰度，而非修正误判（因为误判率本来就低）。
