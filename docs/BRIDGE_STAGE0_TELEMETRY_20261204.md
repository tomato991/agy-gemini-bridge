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

## 8. 边界实测最终结论（2026-12-04 补，推翻缺口 1）

用一对真实的"2 个大文件跨文件"任务（relay_daemon.py 3079 行 ↔ web_relay.py 5025 行，37 处跨文件调用）做边界实测，Agent **没调 bridge，但理由颠覆了"缺口 1"的假设**：

Agent 的决策复盘显示，它不是"该调没调"，而是**权衡后主动选择本地更优**：

1. 该任务是"跨文件引用追踪"——**符号检索密度高、推理密度低**，`quick_outline` + `batch_search` 两次调用即定位全部 24 处引用，比打包发 Web Gemini 更快更准；
2. 证据需精确到行号可 `file://` 回溯，Web Gemini 二手总结会行号漂移；
3. 本地 4 次 MCP 调用每次 <9KB，远在预算内；
4. 明确知道门禁是 `>=3`，2 个文件**按规则本就该本地**，不是误漏。

且 Agent 顺手产出的跨文件分析质量极高（三层进程拓扑、24 处调用点、5 个耦合问题），不逊 offload。

**最终对账（三个缺口全部闭环）：**

| 缺口 | 结论 |
|---|---|
| 该调未调（33 会话） | ❌ 不存在，全是轻任务，0 漏调 |
| 边界模糊（2 大文件） | ❌ 基本不存在，Agent 权衡后正确选择本地更优 |
| Agent 自发 offload 能力 | ✅ 已具备，命中硬门禁自发调，轻重任务都判对 |

**最终结论**：当前 Agent 的 offload 决策已接近最优——`>=3 大文件` 门禁恰好踩在正确边界上（≥3 需通读全文推理才 offload 划算，2 个文件用结构化检索本地更划算）。**没有明显的自发率提升空间**，阶段 1 的"降门槛扩量"不成立（会把本地更优的 2-文件任务也甩给 Web Gemini，反而更慢更贵）。用户手动催 bridge 的习惯与 Agent 自发判断已收敛一致。

**阶段 0 正式收尾**：埋点已补（trigger_id 归因）、加载已验证（规则+工具都在）、自发率已测（recall/precision 双✓）、缺口已对账（三个缺口全闭环）。后续唯一值得做的是 Kiro 提的**历史 43/45/49 计数对账**（验证节省公式），但这不阻塞任何行为改动。

## 9. 历史计数对账与三项 Critical 缺陷修复（2026-12-04 补，阶段 0 延伸）

本节为 §8 遗留的"历史计数对账"闭环，以及与 Kiro 第三轮评审后落地的三项 Critical 缺陷修复。全部由 Swarm 集群（coordinator + reconcile + core-impl + docs + verifier，模型 `kimi-k2.8-preview`，因 `kimi-k3.1-pro` 账户 402 余额不足原位热切）并行完成，独立 verifier 双阶段验收。

### 9.1 历史 43/45/49 计数对账（reconcile，只读）

**结论：三个数字不是同一份快照的内部矛盾，而是对同一个 append-only 实时日志在 2026-12-04 三个不同时刻的读取。** 逐时刻重放 `offload_events.jsonl`（非合成行，`date_local=2026-12-04`，按 `ts_utc` 截断）：

| 快照时刻 (UTC) | completed | task_type 合计 | model 合计 | raw 行 |
|---|---|---|---|---|
| 09:05:08 | 43 | 43 | 43 | 49 |
| 09:25:34 | 45 | 45 | 45 | 51 |
| 09:51:10 (final) | 49 | 49 | 49 | 55 |

每个快照点 `T==M==C`，集合差（`T-M`/`M-C`/`T-C`）全为 0；假设 `C⊆M⊆T` 成立但三者恒等，**不存在 non-model 行或 retry 重复计数**。43→45 新增 2 个 task_id、45→49 新增 4 个，纯粹是后续 offload 落盘。

- **净节省复核 PASS**：final 49 任务 `G(direct_saved)=2,482,067`、`compounded(×4)=9,928,268`、`A(actual)=105,315`、`N(net)=2,376,752`；报告值 ~7.96M/8.46M(4x) 与 as-of 09:05Z/09:25Z 精确吻合 → 同为时点差异，非缩放误差。
- **数据卫生提示（非计数 bug）**：`web_model` 存在非规范标签（`Neon\n高`×3、`Neon`×1、`自动`×8）；`normalize_role_label()` 可归并前者，但 `自动`（fast_run 自动路由）不归入任何 canonical role。
- **guard_funnel 口径警示**：其 `event_type`（guard_decision/stop_audit/bridge_run/...）为生命周期阶段行，**不能当完成数求和**；`bridge_runs` 去重 12 与 offload completed=49 是两套口径，严禁混用。
- 产物：`/tmp/reconcile_stage0/reconcile_stage0.py`（stdlib-only，快照复制 + `path:line` 打标 + importlib 复用 analytics 谓词）、`reconcile_stage0_output.json`；0 bad/empty 行。

### 9.2 三项 Critical 缺陷修复（core-impl + docs，verifier 双阶段 PASS）

集成分支 `fix/critical-telemetry-race-defects`（基于 `main@68fef0c`，HEAD `dd9baec`），Stage-B 终验全量 `206 passed, 0 failed`：

| 缺陷 | 根因 | 修复 | commit |
|---|---|---|---|
| B1 `_effective_synthetic` 环境污染 | flag=True 时写 `os.environ["AGY_BRIDGE_SYNTHETIC"]="1"` 永不恢复，长驻 MCP 进程后续真实任务遥测被污染 | 删除唯一 env 写行，纯函数化（签名/真值表不变，~10 处调用点不动） | `ca9e96a` |
| B2 后台任务丢失更新竞态 | 父进程 Popen 后用陈旧内存 record 二次写，可回滚已 `running/done` 的 worker（终态回退→`wait_job` 死等） | 父进程写前 `_reread_job_record()` 重读最新，仅附 `pid`，终态(`done/failed/error/cancelled`)绝不覆盖；Popen 异常分支同样重读 | `f5d9983` |
| B3 同步队列崩溃丢失 | `_flush_sync_queue` 锁内先截断队列再锁外处理，崩溃永久丢任务 | WAL claim：`sync_flush.lock` 非阻塞互斥 + 同目录原子替换到 inflight + 按行 ack(fsync) + 崩溃恢复未 ack 行 + 失败重排队首；at-least-once | `51958b8` |

**兼容性**：遥测 JSONL schema、27 个 CLI 子命令、MCP 工具 schema、job JSON 格式全部不变（向后兼容）；修复仅对**新 MCP server 进程**生效（存量会话续用旧码直到 respawn，bridge 每会话独立进程天然蓝绿）。CHANGELOG `[Unreleased]` 已记录（`bf698da`）。

**Coordinator 复核披露的已知窄窗**（非阻塞，超出现实威胁模型）：B3 claim 采用"先写 inflight 再截断队列"两步（非同目录 rename），两步间 µs 级崩溃窗口会致该批在下轮重复入队；因 rclone 操作幂等，后果仅为重复执行而非丢失，符合 at-least-once 语义。

**待用户授权**：集成分支 `fix/critical-telemetry-race-defects` 尚未 push、未 `--no-ff` 合入 `main`（需明确授权）。
