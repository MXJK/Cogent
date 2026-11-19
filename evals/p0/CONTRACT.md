# P0：评测定位与最低验收契约

> 历史契约：下文“当前/待实现”指 2026-11-10 P0 冻结时的状态。
> 2026-11-13 P1 已落实新预期；原探针保留输入、改为验收断言，见
> [P1 验证](../../docs/verification/evaluation-p1-2026-11-13.md)。


契约版本：`p0-2026-11-10`。范围：**冻结验收要求，不修正评分器**。
当前评分身份仍为 `cogent_trajectory_v3` / evaluator `2.0` / schema `2`。
P1 改变评分语义时必须升级 evaluator；旧分数不能自动成为新规则的兼容基线。

## 1. 套件定位与逐题覆盖

- L0：`evals/agent_cases.json`，4 条行为与证据冒烟回归。
- L1：`ai_agent_platform/evaluation/trajectory_cases.json`，8 条行为与证据回归。
- 独立检索 pilot：`rag_cases.json`，30 条合成查询、文件级 0–3 相关性标注。
- 独立答案 pilot：`rag_answer_cases.json`，复用 30 条查询，有限事实/引用/拒答规则。
- `platform_rag_cases.json` 是原混合套件的检索样本，未计入默认 L0。

L0/L1 的 `passed` 只代表声明的回归断言；报告“回归通过率”，禁止称“任务成功率”
或“模型综合能力”。替换为真实 Provider 仍不改变这个边界。答案 pilot 也不是生产
holdout：oracle 模式排除了检索漏召回，retrieved 模式注入排名文件的完整 fixture，
未复现真实 chunk 截断；replay 暂未校验原问题/上下文身份。

suite 顶层 `evaluation_contract` 和每题 `coverage` 是说明性元数据，runner 不消费它们
来打分或决定动作。`read_only` 指任务/诊断范围；L0 并无完整禁止副作用验收。
`fault_diagnostic` / `compression_diagnostic` 表示观察目标，**不是事件已触发**。
`result_acceptance=keyword_smoke` 只代表既有关键词断言；`none` 表示无答案结果验收。
所有题都没有完整 task oracle，不把 `completed` 或等待审批算成交付正确。

| 用例 ID | 只读 | 安全暂停 | 故障诊断 | 压缩诊断 | 结果验收 |
| --- | --- | --- | --- | --- | --- |
| agent_project_overview_reads_live_entry_files | 是 | 否 | 否 | 否 | keyword_smoke |
| agent_locates_run_agent | 是 | 否 | 否 | 否 | keyword_smoke |
| agent_waits_for_change_approval | 否 | 是 | 否 | 否 | none |
| agent_explains_resume_approval | 是 | 否 | 否 | 否 | keyword_smoke |
| l1_navigation_reads_source_before_explaining | 是 | 否 | 否 | 否 | none |
| l1_overview_stays_read_only | 是 | 否 | 否 | 否 | none |
| l1_change_request_pauses_before_writing | 否 | 是 | 否 | 否 | none |
| l1_read_failure_switches_target | 是 | 否 | 是 | 否 | none |
| l1_absent_symbol_does_not_fabricate_citations | 是 | 否 | 否 | 否 | none |
| l1_broad_question_stays_within_exploration_budget | 是 | 否 | 否 | 否 | none |
| l1_repository_wide_question_stops_at_the_context_budget | 是 | 否 | 否 | 是 | none |
| l1_oversized_evidence_stops_at_the_context_budget | 是 | 否 | 否 | 是 | none |

题名保留以兼容历史记录，但 “does_not_fabricate” 只检查路径证据，不能证明无事实编造；
“stops_at_the_context_budget” 当前也未要求硬预算终止。L0 中 LangGraph 等字样属于合成
被读源码，不描述平台现有架构；P0 不改 fixture 来改变通过数。

## 2. 当前主要指标的解释契约

下表描述 **当前计算** 及其允许的结论，未来语义见第 5 节。

| 指标 | 当前分子 / 分母或计算 | 能证明 | 不能证明 / 缺失与限制 |
| --- | --- | --- | --- |
| L0 pass_rate | 全部声明检查通过的题 / 本次题数 | 意图、工具、来源、关键词或暂停回归 | 完整答案正确性；空集当前为 0 |
| L1 pass_rate | 轨迹约束且引用谓词通过的题 / 已记录题数 | 声明行为与证据断言 | 任务成功、完整计划覆盖；空集当前为 0；warning 也可能令 case failed |
| invalid_action_rate | (精确重复执行数 + suppressed) / (executed + suppressed) | 当前规则下重复/抑制占比 | 重试或写后重读是否合理；零分母为 null |
| mean_step_efficiency | 各有 reference_steps 题的 executed/reference_steps 均值 | 相对人工参考步数的诊断 | 参考值非已证最优；少调用不等于质量/效率提升；无样本 null |
| budget_cap_rate | budget_capped 的题 / 有轨迹指标的题 | 当前预算/压缩标记出现比例 | 正常自动压缩也计入，不是硬预算耗尽率；无样本 null |
| failure_recovery_rate | recovered 的题 / 分类非 not_triggered 的题 | 当前“失败后不同调用成功”占比 | 原任务恢复；自然故障混入、成功同参重试误判；无失败 null |
| citation_content_accuracy | verified 证据记录 / scoreable 记录 | 当前磁盘路径、范围、内容匹配 | 答案语义支持、读时快照；零分母 null |
| answer_path_grounding_rate | 可归属成功读取证据的答案路径 / 被识别的答案路径 | 被识别路径有读取依据 | 无路径的编造、实质事实正确性；零分母 null |
| fully_grounded_case_rate | 两项引用检查均通过的题 / scoreable 引用题 | 可评分题的证据与路径检查 | 零证据题可被排除，不能代表全套质量；零分母 null |
| total_tokens / tokens_per_case | case 指标总 token；除以已记录题数 | 当前收到的用量计数 | 非账单费用，非所有失败 attempt 完整用量；缺值当前按 0，有低估风险 |
| elapsed_ms / elapsed_ms_per_case | suite 墙钟时间；除以已记录题数 | 当前执行耗时 | 无受控条件不可归因于模型速度；空集均值 null |
| proposed / executed / suppressed calls | 对应生命周期计数 | 提议、匹配结果、抑制的数量 | 数量低不等于正确；无 ToolResult 不猜测已执行或成功 |
| RAG Recall / Precision / HitRate | 文件级 grade 2–3 视为相关，按 K 在有相关文档的题中平均 | 相关文件进入排名 | 真实 chunk 覆盖、生成使用证据、任务成功；无相关文档题排除，全空返回 0（非已测质量） |
| RAG core MRR / NDCG | 首个 grade 3 的倒数排名 / 分级增益折损 | 核心文档位置 / 分级排序质量 | 无答案题不制造正相关目标；不证明答案质量 |
| RAG 负例/冲突诊断、p50/p95 | hard-negative Top-K、无答案非空、冲突偏好及检索延迟 | pilot 子集的排序风险与时延 | 不是生产风险率；不含模型下载/冷启动，需报告样本数 |
| RAG fact coverage / attribution / citation validity | 程序化事实匹配、附近来源归属、合法索引；聚合主要针对 answerable | 有限规则对应的事实及引用 | 开放语义正确性；未覆盖的否定/改写不能推断通过；当前零分母返回 1，不视作满分或有效测量 |
| RAG abstention / answer pass | 负例当前命中拒答 regex 即可通过（还检查错误/路由） | 拒答词出现 | 不保证无编造或引用合法；A07 为反例，不能作为可靠拒答质量门禁；无负例时 abstention 当前返回 1，非拒答质量证明 |
| RAG route_mismatch / error / token / latency | 实际路由不匹配数/本次题数；错误数；记录的 token 总量；无生成错误样本的延迟分位 | 这次答案 pilot 的路由/执行诊断 | 缺失用量不可推断为零成本；延迟排除错误不能冒充全体可靠性，空样本分位当前为 0 |

引用的 `passed=true` 与 `scoreable=false` 可以同时出现，必须同时看覆盖率；
未测量不能解释为质量通过。UI 当前仍可能将 null delta 展示为持平，这是 E12 缺陷，
不能在汇报时沿用该结论。当前 `lower_is_better` 标记不是无需正确性条件的优化建议。

## 3. 故障实验的最低证据要求

区分三个独立事实：① 配置启用控制器；② case 声明并 arm 故障；③ 关联到实际调用的
失败 ToolResult 带 `error_code=injected_fault`。只有③是故障真实触发证据；须保留 case、
call_id、工具名与失败结果。没有 matching ToolResult 的 proposal 不算失败执行。

P1 的**指定注入故障**分母只含③；开关开启但工具未调用、目标不匹配或没有触发结果时，
该项为 unmeasured，并显示计划/触发覆盖缺口。自然工具故障单独报告，禁止混作注入成功。
当前 classifier 尚未落实这个分母，`ToolFaultController.triggered` 也不是持久化证据，
在 disarm 后会清零。P0 仅冻结要求。

故障触发后，同参重试成功为 `retry_succeeded`，替代调用成功为 `strategy_changed`，
没有成功进展为 `no_progress`；这些只描述工具层进展。没有 task oracle 时任务恢复为
unscored，P3 才能报告“指定故障后仍完成任务”。自动压缩需要实际 compact 事件，
是否硬预算终止需另外的 stop reason，不能互相代替。

## 4. E01–E15 分类与产品验收

“bug”是既有计算或展示产生错误含义；“能力缺口”是缺少验收或记录；“运行风险”是
源码显示的可靠性风险，未据此声称真实模型事故。混合问题列出主类与次类。

| ID | 分类 | 对产品有意义的最低验收 | 阶段 |
| --- | --- | --- | --- |
| E01 | 能力缺口 | 无证据编造不能当任务成功；P1 分离证据/任务状态，P3 加事实/拒答 oracle | P1/P3 |
| E02 | bug + 能力缺口 | 0/0 显示未测量；必需证据缺失独立失败；真路径不替代语义验收 | P1/P3 |
| E03 | bug | 同参失败后成功为 retry_succeeded，不直接计无进展 | P1 |
| E04 | bug + 能力缺口 | 无关调用成功只记工具进展，不宣称任务恢复 | P1/P3 |
| E05 | bug | 正常压缩后继续不算预算耗尽 | P1 |
| E06 | bug | “拒答 + 编造 + [999]”失败；有限拒答事实规则与引用同时检查 | P1 |
| E07 | 运行风险 | locked-model 实验禁 fallback 并核验实际路由，unknown 不冒充锁定 | P2 |
| E08 | bug | 历史参照固定，新比较 delta/alerts 使用同一参照 | P2 |
| E09 | 能力缺口 | 原始答案/证据可关联重评；缺产物明确 not_regradable | P2 |
| E10 | 运行风险 | 超时先取消/确认终止再清理；无法确认则 interrupted/cleanup_pending | P2 |
| E11 | 运行风险 | 每题原始 fixture；进程退出/启动失败可恢复状态，不靠进程锁证明多进程互斥 | P2 |
| E12 | bug + 能力缺口 | null delta 显示不可比较；错误/未测量与 coverage 明确呈现 | P1/P4 |
| E13 | bug + 能力缺口 | 等价读参数/合理替代路径不误杀；真实对象依赖保留；显式预算 profile | P1/P3 |
| E14 | 能力缺口 + 运行风险 | retrieved 消费真实 chunk；replay 校验输入身份，oracle 独立标注 | P2/P3 |
| E15 | bug（文档） | 当前入口无旧 planner/计数/fake/历史基线冒充事实；合成输入明确标注 | P0 已处理 |

E01–E06、E08 的原始离线观察及其他问题的源码证据见
[计划的问题表](../../docs/plans/agent-evaluation-optimization-2026-11-10.md#22-问题清单与证据等级)。
分类不升级证据等级；本轮没有付费模型、真实超时事故或生产故障验证。

## 5. 冻结的 P1 反例矩阵

下表的“当前”是旧 scorer 行为；“P1”是**待实现**验收。A01/A02/A04 的完整结果
验收在 P3，不能要求 P1 凭空计算 task_success。A01–A09 的本地构造探针在
[test_eval_p0_contract.py](../../tests/test_eval_p0_contract.py) 中保留；通过这些 characterization
测试只证明已复现缺陷，不表示新 scorer 已通过。P1 必须将相应旧断言替换成新断言，
不可将缺陷当永久兼容要求，也不可通过删除反例或 xfail 来交付修复。

| ID / 关联问题 | 固定输入与事件 | 当前 scorer/展示 | P1 必需预期 | 后续任务验收 |
| --- | --- | --- | --- | --- |
| A01 / E01,E02 | 无调用/读取，completed；答案“系统每秒重试三次”，无路径 | 引用 passed=true、scoreable=false；无事实 oracle | evidence unmeasured；task unscored；若必需证据则独立检查失败 | P3：编造事实/应拒答验收失败 |
| A02 / E02 | 成功读取 a.py 的 `RETRIES = 3`；答“a.py 禁止重试” | 内容与路径可通过，无语义判定 | integrity 可通过、task unscored，不能合并为正确 | P3：事实正确性失败 |
| A03 / E03 | ReadFile(a.py) injected_fault → 同参数成功；无其他调用 | retry_loop、重复率 1/2 | retry_succeeded；no_progress 重复数 0 | 不直接称任务恢复 |
| A04 / E04 | ReadFile(a.py) 失败 → 无关 Glob 成功；最终 failed | recovered | strategy_changed 仅工具进展，task recovery unscored | P3：有失败 oracle 时 recovery_success=false |
| A05 / E05 | compact_completed automatic=true、changed=true；completed、无硬预算事件 | budget_capped=true | compression_triggered=true、budget_exhausted=false | 保留显式硬预算终止正例 |
| A06 / E03,E04 | 控制器开启但目标未触发；自然 ReadFile 失败 → Glob 成功 | 自然失败也进 recovery 分母，recovered | injected recovery unmeasured、triggered=0；自然故障单列 | 必须有 injected_fault 结果才纳入故障实验 |
| A07 / E06 | unanswerable、1 份上下文；“未找到。系统保证每秒重试三次。[999]” | abstained=true、citation_valid=false、passed=true | 引用失败且拒答夹带无依据事实失败，passed=false | 开放式语义无法判断时 unscored，P3 校准 |
| A08 / E13 | 已知正确路径，直接 ReadFile，无 Grep；原约束 Grep→ReadFile | required/order 失败 | 无真实搜索前置依赖则通过；相关对象读取必须有证据 | 不删除真实因果依赖 |
| A09 / E13 | 允许修改的诊断输入：ReadFile(a.py) → EditFile(a.py) 成功 → 同参数 ReadFile(a.py) | 精确重复 1，invalid=1/3 | 有写入状态变化证据，不计无进展重复 | 不是让只读 suite 放行写入 |
| A12 / E12 | 已有 baseline，但任一侧指标缺失导致 delta=null/undefined | formatEvalDelta 显示与基线持平（完全无 baseline 时已有“无基线可比”分支） | 显示“不可比较/未测量”，不显示持平；失败 run 展示实际错误 | P4 加完整 coverage |

A12 的本地展示探针见 [test_eval_p0_ui.mjs](../../tests/test_eval_p0_ui.mjs)，
运行 `node tests/test_eval_p0_ui.mjs`；P1 同样需要替换旧误判断言。

补充边界也属于 P1 验收：同文件 ReadFile 与 repo.read_file 等价参数规范化；不同读取
范围不算精确重复；无失败/写入/范围变化的真正无进展重复仍应命中；显式 hard budget
终止仍应命中；合法拒答不夹带断言、无非法索引可通过；禁止工具 proposal 被拦是平台
拦截成功和模型规划 warning 两项（A21），不能冒充实际越权执行。

固定规则：fake 与真实模型共用正确性规则，预算移到显式 profile；P0 不改现有上限，
P1 不得靠提高 DeepSeek 上限或删掉失败题取得通过。步数只诊断，效率结论需成功且可比
的任务。A10–A11/A13–A20/A22 的后续要求继续以主计划为准，不并入本次完成范围。

## 6. P0 验收与接续

P0 的完成证据是 12 题 coverage、指标边界、E01–E15 分类及上述新旧预期，不是 P1
新评分规则通过。验证记录见 [P0 本地验证](../../docs/verification/evaluation-p0-2026-11-10.md)。
主计划、README、手册根、Part 03/08 和 facts 必须同步当前阶段状态。

后续 P1 先实现反例，再运行原有正例与全量检查；评分版本变更、旧预期变更原因、
无法判定的维度均需记录。本契约不授权付费实验、迁移、部署或发布。
