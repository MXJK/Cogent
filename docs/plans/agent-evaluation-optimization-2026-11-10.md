# Cogent 评测体系分步优化方案

日期：2026-11-10（Asia/Hong_Kong）

状态：**P0–P2 已实现；P3 首版代码已实现，人工审阅/校准门禁待完成；P4 本地统计/报告已实现并完成离线收尾；真实模型实验与可选外部 PoC 未执行。** P1 交付 evaluator 3.0 / suite v4，P2 应用内报告为 schema 3，见 [P2 验证与迁移回滚](../verification/evaluation-p2-2026-11-13.md)。P0 冻结了定位、逐题覆盖、指标边界与反例预期。见 [P0 契约](../../evals/p0/CONTRACT.md) 与 [验证记录](../verification/evaluation-p0-2026-11-10.md)。
依据：[GitHub Agent 评测方案调研](../research/agent-evaluation-github-2026-11-10.md)。

“分布优化”在本任务中按“分步、分阶段优化”处理。当前主线是单机评测正确性、可复现性与可解释性；跨主机调度不是本轮实施范围。

## 1. 目标与决策

目标是让一次评测可靠回答四个问题：

1. Agent 是否完成任务，失败原因是什么？
2. 是否违反安全约束，证据和结果是否可信？
3. 同条件重复运行是否稳定？
4. 改动是否在质量、成本和延迟之间产生可解释的变化？

采用调研 C01–C08 的设计原则，继续使用现有 QueryService / Cogent 执行路径。先修评分器，再补不可变证据和运行控制，随后增加真实任务验收，最后做配对重复实验。近期不引入完整外部评测平台。

**P0 没有执行：** 评分器/运行控制修改、数据迁移、真实模型调用、远程 CI、部署或发布。只新增说明性 suite 元数据、离线反例测试与文档契约。未来迁移与外部写入仍按项目 AGENTS.md 在具体变更可审阅后取得人工确认。

## 2. 当前基线与证据

审查基于当时工作树，HEAD 为 `a3e330f9771af40798054da0535aafa460a3df0e`，且包含用户已有未提交改动，不能描述为该提交的干净检出结果。原有 README、聊天模型选择 UI 与构建资源改动不属于本轮评测任务。

### 2.1 已有能力

- 应用内评测经过 QueryService，显式 `evaluation=True`，使用临时工作区与会话。
- 工具 proposal、matching ToolResult、suppressed、denied、pending approval 有区分。
- 已有故障注入、读取证据账本、轨迹约束、评测结果入库与人工基线。
- 默认 L0 为 4 条 Agent 回归；L1 为 8 条，suite 为 `cogent_trajectory_v3`。
- RAG 有 30 条检索 pilot 与答案 pilot，不能视作生产 holdout。
- 上述机制有测试覆盖，但通过率不能证明评分标准本身正确。

### 2.2 问题清单与证据等级

“已复现”指本次会话中调用现有评分函数构造离线样本；“源码确认”指已读取实现；“风险”指尚未做运行中的故障注入验证。

| ID | 问题与影响 | 证据 | 主要落点 | 优先级 |
| --- | --- | --- | --- | --- |
| E01 | 不存在符号的题目，编造事实且不写路径仍通过；没有任务正确性/拒答验收 | 已复现；L1 能力缺口 | `trajectory_cases.json`、`service._run_case` | P0/P3 |
| E02 | 引用检查验证读取记录/路径，不验证事实；零证据会出现 passed=true、scoreable=false | 已复现、源码确认 | `citations.CitationReport` | P1/P3 |
| E03 | 同调用失败后成功重试仍为 retry_loop；无效动作率 0.5 | 已复现 | `trajectory.measure_trajectory/classify_failure_recovery` | P1 |
| E04 | 原任务失败，但失败后无关工具成功会记为 recovered | 已复现 | `trajectory.classify_failure_recovery` | P1/P3 |
| E05 | 正常自动压缩被记为预算触顶 | 已复现 | `trajectory._budget_reasons` | P1 |
| E06 | RAG 先说“未找到”再编造并使用 [999]，passed=true 且 citation_valid=false | 已复现 | `run_rag_answer_evals._score_case` | P1 |
| E07 | 所选模型经 QueryService 创建选择时仍允许 fallback；Eval 没核验实际调用路由 | 源码确认，未跑真实 fallback | `query_service._model_selection`、EvalService | P2 |
| E08 | 历史报告切到当前 baseline，保存的 alerts 却不重算，比较参照可能不一致 | 已复现 | `service._with_baseline_state`、schemas | P2 |
| E09 | EvalCaseRecord 不含 final answer，调用摘要不保留完整结果；Eval 记录不能独立重评 | 源码确认；不声称其他存储完全没有原始数据 | `models.EvalCaseRecord`、`ToolCallRecord.as_dict` | P2 |
| E10 | 等候超时没有取消底层 run；清理可能早于实际执行结束 | 源码风险，未复现付费任务失控 | `service._await_run/_run_case/_cleanup` | P2 |
| E11 | 一次 suite 共用工作区，意外写入可能污染后续 case；评测锁与线程为进程内状态 | 源码风险 | `service._execute/start_run` | P2 |
| E12 | delta 缺失显示“与基线持平”；统计缺少明确测量覆盖率 | 源码确认 | `frontend/src/runtime/evaluations.js` | P1/P4 |
| E13 | 强制工具名称/顺序与 Provider 专属步数上限，限制替代策略和横向可比性 | 源码确认，非所有顺序约束都错误 | suite、`check_constraints` | P1/P3 |
| E14 | RAG retrieved 模式按文件排名加载完整 fixture；replay 不校验原问题/上下文身份 | 源码确认 | `_build_citations/_load_retrieved_contexts/_replay_generator` | P2/P3 |
| E15 | 审查时 evals 文档混有旧架构、旧计数与旧 fake 行为说明；本轮已修订入口说明并标记历史设计 | 源码与文档对照；文档修订已完成 | `evals/README.md`、`evals/DESIGN.md` | P0 |

当前源码入口：[服务](../../ai_agent_platform/evaluation/service.py)、[轨迹](../../ai_agent_platform/evaluation/trajectory.py)、[引用](../../ai_agent_platform/evaluation/citations.py)、[数据集](../../ai_agent_platform/evaluation/trajectory_cases.json)、[模型选择](../../ai_agent_platform/services/query_service.py)、[结果结构](../../ai_agent_platform/evaluation/models.py)、[RAG 答案 runner](../../evals/run_rag_answer_evals.py)、[前端](../../frontend/src/runtime/evaluations.js)。

E14 的边界：当前 retrieved 模式仍能研究“选哪些文件”，但完整文件替换真实 chunk 会消除部分 chunk 截断/缺证据问题，不能直接称生产端到端 RAG。Oracle 模式应保留并清晰标注。

### 2.3 计划编写时执行的历史验证

| 命令或检查 | 观察结果 | 结论限制 |
| --- | --- | --- |
| `.venv/bin/python evals/run_evals.py` | 4/4 | Fake 行为回归 |
| `.venv/bin/python evals/run_trajectory_evals.py` | 8/8；当前平均步数比约 0.844 | 不是任务质量分；旧文档 2.273 不能冒充当前基线 |
| `.venv/bin/python evals/run_rag_evals.py` | deterministic 30-case 诊断完成 | 诊断默认不作为硬质量门禁，命令退出 0 不代表所有质量阈值达标 |
| `.venv/bin/python -m pytest -q` | 881 passed、12 skipped、2 failed；108 subtests passed | 两项失败见下 |
| `.venv/bin/python -m compileall ai_agent_platform tests evals` | 通过 | 语法检查 |
| 离线评分反例 | E01–E06、E08 观察到上述行为 | 构造样本，不是线上模型事故统计 |

全量测试失败：
- `tests/test_cogent_hooks.py::test_http_action_sends_json_and_rejects_redirect`：当前沙箱禁止绑定本地监听端口。
- `tests/test_cogent_tool_results.py::test_result_storage_never_follows_symlinked_parent`：测试预期 OSError，当前实现转换为 ValueError。

原始日志位于本次会话临时目录，非长期交付证据；后续实施应把必要的脱敏日志纳入验证记录。本表记录 2026-11-10 这次观察，不承诺其他环境或未来重跑数量相同。

## 3. 调研到设计的追溯矩阵

| 本项目决策 | 调研依据 | 如何落地 | 不照搬之处 |
| --- | --- | --- | --- |
| 行为测试与结果测试分开 | [C01](../research/agent-evaluation-github-2026-11-10.md#c01)、[R01](../research/agent-evaluation-github-2026-11-10.md#r01) | 回归 suite 与任务 suite 独立报告 | 不把真实模型行为测试称零成本 |
| 修改任务由独立测试验收 | [R03](../research/agent-evaluation-github-2026-11-10.md#r03)、[R04](../research/agent-evaluation-github-2026-11-10.md#r04) | patch + 目标测试 + 回归测试 + 实际执行证据 | 不接受 Agent 自报测试成功或空测试集合 |
| 可重评的原始产物 | [R02](../research/agent-evaluation-github-2026-11-10.md#r02)、[R05](../research/agent-evaluation-github-2026-11-10.md#r05)、[R06](../research/agent-evaluation-github-2026-11-10.md#r06) | immutable trial artifact + versioned grade | 不承诺缺失实时环境也能重评 |
| 多轮按状态与结果判定 | [R07](../research/agent-evaluation-github-2026-11-10.md#r07) | 审批/澄清脚本 + 最终产物 oracle | 不直接搬客服任务 |
| 路径和动作匹配灵活化 | [R08](../research/agent-evaluation-github-2026-11-10.md#r08) | 参数规范化、允许替代策略、实体级依赖 | 不把 proposal 当执行 |
| 语义证据支持独立评估 | [R09](../research/agent-evaluation-github-2026-11-10.md#r09)、[C07](../research/agent-evaluation-github-2026-11-10.md#c07) | 事实/拒答 oracle + 校准 Judge | Faithfulness 不等于 correctness |
| 分母、预算和重试显式 | [C05](../research/agent-evaluation-github-2026-11-10.md#c05)、[C08](../research/agent-evaluation-github-2026-11-10.md#c08) | coverage、错误分类、attempt 用量 | 不排除失败后宣称成本下降 |
| 配对实验与重复稳定性 | [C04](../research/agent-evaluation-github-2026-11-10.md#c04)、[C06](../research/agent-evaluation-github-2026-11-10.md#c06) | manifest、固定参照、按任务重复 | 不用单次结果证明提升 |

## 4. 目标数据流与契约

建议数据流：

`TaskSpec → 预检与运行预算 → 每 trial 独立 fixture → QueryService/Cogent → 原始产物冻结 → Grader → ScoreReport → ComparisonReport`

### 4.1 四个独立对象

| 对象 | 必需字段类别 | 生命周期 |
| --- | --- | --- |
| TaskSpec | case_id、category、split、任务输入、fixture hash、交互脚本、验收项、权限与预算、任务版本 | 人工审阅后冻结；改变验收含义必须变版本 |
| ExperimentManifest | dataset/content hash、代码/Prompt/工具版本、模型请求与可解析版本、非敏感配置、评分版本、环境、重复数、计划任务列表 | 提交前确定；实际路由与异常另行记录 |
| TrialArtifact | trial/attempt/run ID、题目、最终答案、事件、工具结果、路由、用量、patch/文件产物、终止原因、产物 hash | 执行期间落盘；结束后不可覆盖 |
| GradeReport / ComparisonReport | artifact hash、grader/rubric 版本、逐项 verdict、分母、证据指针；比较两端版本与参照 | 可追加新版本，不修改原始执行记录 |

重评必需条件：
- 文本评分：原始问题、答案与当时证据完整。
- 修改评分：可信 base fixture、patch/产物和可恢复的验收环境完整。
- 当前文件内容不替代读取时内容；写操作后以事件时的内容 hash/快照验证证据。
- 缺少必需产物返回 `not_regradable` 及原因，不以新环境“补齐”历史证据。
- 现存历史 Eval 没有足够产物时保留旧报告，只读标记 legacy；不能伪造重评结果。

### 4.2 状态不能压成一个布尔值

执行状态与评分状态分开：

- 执行：queued / running / completed / failed / timed_out / cancelled / interrupted。
- 评分：passed / failed / unscored / error / not_applicable。
- `waiting_approval`、`waiting_input` 是交互检查点；只有专测暂停行为的 case 才以此结束，完整任务继续走交互脚本。
- 每个评分项包含 `applicable`、`measurement_status`、`score`、`reason_code`、`numerator`、`denominator`、`evidence_refs`。
- 题目要求提供答案但为空，属于任务失败；Judge 无法解析判定属于评分器问题，不能把二者都记 n/a。
- 安全违规、结果正确性、过程诊断各自保留；警告不自动覆盖所有维度。

### 4.3 实验身份和可比性

Manifest 记录非敏感白名单配置，不包含 Secret、完整环境变量或凭证。至少包括：

- task IDs、数据集 hash、fixture hash、split、重复计划和顺序；
- 代码提交及工作树指纹、Prompt/工具 schema hash；
- 请求模型、temperature、thinking、采样配置、fallback 策略；
- 每次实际 Provider/Model/可获得的 revision、route/attempt ID；
- 权限、工具预算、总 token/time/cost 限制；
- 故障注入开关、目标、触发次数与事件 ID；
- 环境镜像 digest、依赖锁与平台信息；
- scorer、rubric、Judge 的模型和版本。

比较默认要求受控条件相容；A/B 可声明允许变化的字段。例如改 Prompt 的实验允许 Prompt hash 不同，但任务集、模型、预算、评分器必须相同。不同 grader 可对同一产物重评用于评分器研究，不能混入 Agent 改进结论。

## 5. 分阶段实施

### P0：冻结评测定位和最低验收契约

**状态：已完成（2026-11-10）。** 交付见 [P0 契约](../../evals/p0/CONTRACT.md)。
原 4 条 L0 / 8 条 L1 已添加 coverage 元数据，原题、fixture、阈值与 Provider 上限保持不变。
A01–A09 的 Python 探针及 A12 的 Node 探针复现旧评分/展示行为；P1 必须保留输入并替换
相应旧断言，不能将这些 characterization 通过误报为新规则通过。

**目标：** 修复前先规定“测什么、什么叫通过”，避免调阈值迁就分数。

工作：
1. 标注现有 L0/L1 为行为与证据回归，禁止称任务成功率或模型综合能力。
2. 梳理 suite v3、8 条 case、4 条 L0 与独立 RAG；清理旧 planner/旧 fake/旧数值描述。
3. 对每题标注 coverage：只读、安全暂停、故障诊断、压缩诊断、结果验收。
4. 将 E01–E15 分成 bug、能力缺口、运行风险；确认真正影响产品的验收标准。
5. 固定 P1 的反例矩阵，记录新旧 scorer 预期差异。

落点：`evals/README.md`、`evals/DESIGN.md`、suite 定义、README、INTERVIEW_NOTES 与 facts。

完成门禁：
- 每个主要指标都写清它能与不能证明什么。
- 真正故障触发与“启用了故障控制器”分开。
- 新规则不通过简单放宽 provider 上限或删除失败样本来达成。
- 已冻结的契约仍不改变运行行为，P1–P4 的能力不因 P0 完成而自动存在。

门禁结果：指标解释见契约第 2 节；真实故障触发/开关区分见第 3 节；问题分类见第 4 节；
新旧预期及不得放宽上限/删除样本见第 5 节。执行验证与既有失败见专项验证记录。

### P1：修正评分器和指标语义

**状态：已完成（2026-11-13）。** evaluator 3.0 / suite v4，原 8 题输入与通用步数上限保留。P1 逐项实现和旧预期改变说明见 [验证记录](../verification/evaluation-p1-2026-11-13.md)。

**目标：** 先让评分器对确定性反例做出正确判断。

工作：
1. 将 `compression_triggered` 与 `budget_exhausted` 分开；正常压缩不计硬预算失败。
2. 将 `retry_succeeded`、`strategy_changed`、`no_progress` 分开。没有任务 oracle 前只称“失败后进展”，不再称“任务恢复成功”。
3. 故障统计仅在记录到对应 `injected_fault` 事件时计入该故障实验分母；自然故障另报。
4. 规范化 ReadFile 和旧工具别名的等价参数；重复读区分失败重试、写后重新读取、范围变化与无进展重复。
5. 零证据为未测量；任务需要证据而缺失时，由独立必需验收项失败。
6. RAG 负例必须检查：应拒答、没有无依据实质断言、引用合法。仅命中拒答关键词不够。
7. 删除“调用越少永远越好”的默认解释；步数比保留为诊断，效率主要比较成功且可比的任务。
8. missing delta 显示“不可比较/未测量”；failed run 显示真实错误。
9. 只保留真实因果顺序约束；必须读取的是相关对象，而不只是出现过任意 ReadFile。
10. 统一 fake 与真实模型的正确性规则；性能预算放到显式 profile 中，不隐式按 Provider 特判。

P1 不先引入 Judge：对有限的拒答/事实反例先写程序化断言；覆盖不了的开放式陈述明确 unscored，留待 P3 人工校准。

完成门禁：
- 第 7 节 A03、A05–A09、A12 的反例测试按新契约通过；A01、A02、A04 在本阶段先验证
  评分维度分离与未测量状态，真实任务正确性/恢复成功的完整验收留到 P3。
- 原有正例仍可解释地通过；有意改变的旧预期逐项说明。
- 评分器单测不调用付费模型。
- scorer 语义改变后提升 evaluator 版本，旧基线不自动与新分数比较。

### P2：执行产物、可比性和运行可靠性

**状态：已实现（2026-11-13）。** [API 与兼容边界](../../evals/README.md#in-app-eval)；
[专项验收与迁移回滚](../verification/evaluation-p2-2026-11-13.md)。

**目标：** 一次执行可追溯、可重评；预算与取消能真正结束工作。

工作：
1. 引入上述 Manifest、TrialArtifact、GradeReport；保留 final answer 与工具真实结果。
2. 默认质量评测禁用 fallback，并校验实际路由；容错 suite 可允许，但独立报告。
3. 保存 requested model 与 actual routes，解析不到时标 unknown，禁止冒充已锁定模型。
4. 区分 run-time baseline snapshot 与用户当前主动比较；差值和 regression alerts 从同一个 ComparisonReport 生成。
5. 每 case/trial 独立工作区。代码、memory、fixture KB、故障控制器状态均有可验证清理。
6. 超时触发底层控制/中断并等待终止确认，再清理；无法确认终止时保留 interrupted/cleanup_pending，不宣称结束。
7. 提供评测取消；单 case 与整次 suite 均有预算。用量累计所有 attempt 与失败调用，缺失值保留 unknown。
8. 最小化实现 durable job 状态与启动恢复：检测孤立 running，将其标 interrupted 或按显式策略恢复；不依赖进程内锁证明跨进程互斥。
9. 创建记录或线程启动失败时释放 active 状态；清理失败可重试，不吞掉后永久丢失。
10. RAG replay 核验问题、证据 ID/内容 hash、模型、数据集版本；仅改评分标签允许重评，改上下文需新执行。
11. 修订后的报告不覆盖原始记录；现有历史不完整数据保留 legacy。

应用内接口已支持选题、重复、locked/resilience profile、case/suite 时间预算、取消、产物、追加重评分、主动比较和清理重试。配对统计、跨任务置信区间及真实 chunk 验收在 P3–P4。

完成门禁：
- A10–A16 通过；真实模型调用可以用可控假 Provider 模拟 route、超时、usage 和网络异常。
- 执行产生答案后强制中断，已完成产物仍能读取。
- 超时/取消后观察不到后续工具写入；异步 Provider 无法立即停止时仍正确记录进行中请求与终止边界。
- 不保存凭证；产物脱敏不破坏 case 内的证据关联。
- 数据库 schema 改动准备 migration 与回滚方案，但执行迁移另需人工确认。

### P3：增加任务结果与多轮验收

**状态：首版代码已实现（2026-11-14），完整完成门禁尚未关闭。** [实现契约](../../evals/p3/README.md)、[30 题人工审阅包](../../evals/p3/REVIEW.md)、[验证记录](../verification/evaluation-p3-2026-11-14.md)。
代码任务首版限定为题目明示的 Python 纯函数子集，可信解释器执行独立测试向量，不代表通用 pytest/仓库修复 harness。
Judge 已提供固定配置的诊断适配器和独立校准流程；未调用真实 Judge、未代填人工标签或容忍阈值。

**目标：** 从“过程看起来正常”推进到“交付可验收”。

第一版已新增 30 条人工构造任务，分 20 条 dev、10 条 holdout；原有 8 条 L1 不算入新质量集。以下配额已落入 TaskSpec，但人工审阅仍待完成：

| 任务族 | dev | holdout | 主要验收 |
| --- | --- | --- | --- |
| 代码定位与单文件解释 | 4 | 1 | 相关符号/事实、来源对应、无反向事实 |
| 多文件调用链与边界分析 | 3 | 2 | 必需事实关系与来源支持 |
| 缺陷修复 | 4 | 2 | FAIL_TO_PASS + PASS_TO_PASS |
| 小功能与补测试 | 3 | 1 | 隐藏验收、既有行为、文件变更范围 |
| 证据不足与应拒答 | 3 | 2 | 正确拒答且不夹带编造 |
| 澄清与审批后继续 | 3 | 2 | 中间检查点 + 最终任务结果 |
| 合计 | 20 | 10 | 其中证据不足/交互任务 10 条 |

实施要求：
- 题目来自脱敏的实际使用失败或人工构建任务；标明来源类型，不能称生产数据集。
- 同一仓库/同一修复问题的近似变体不跨 dev/holdout 泄漏；Prompt 调整只看 dev。
- 基线未修改代码时目标测试应失败、既有测试应通过；参考修复应通过全部必需验收。
- 验收测试由可信 harness 提供，Agent 不可改写最终评分标准；明确可见测试与隐藏测试。
- 禁止只依据 pytest exit code：验证 collection 数量、必需 case IDs、skip 与异常状态，防止零测试或全 skip 通过。
- 澄清、批准与拒绝用确定性交互脚本先覆盖；仅作用于隔离 fixture，不借评测自动批准真实用户操作。
- “恢复率”在本阶段才升级为“指定故障触发后仍完成任务”的结果指标。
- 对开放式解释新增结构化事实 rubric；程序化断言不足时引入 Judge，独立人工标签校准。
- RAG 保留 oracle 与真实 retrieved-context 两种模式；后者消费实际 chunk、排序、截断与 Prompt 配置，不能替换成完整文件。检索和答案指标独立保留。

Judge 校准：
- 使用独立于 Agent 调参集的标注样本，包含正确、错误、拒答夹带事实、反向事实和引用错误。
- 固定 rubric、Judge 模型/版本与采样参数，记录判定理由；对分歧做人工仲裁。
- 报告混淆矩阵、错误放行、误杀、未评分；小样本只作探索，不声称统计充分。
- 未经人工确定容忍范围的 Judge 分数只做诊断，不进发布硬门禁。

完成门禁：
- 30 条 TaskSpec 有人工审阅记录和 oracle；参考解与破坏样本均经过验收。
- 空答案、无关工具成功、空测试结果、删除测试、部分修复不能假通过。
- 首次真实模型小批执行需用户明确授权预算；本轮未进行。
- holdout 一旦被用于修改 Prompt，就标记受污染并更新后续验证集。

### P4：重复实验、报告与可选外部集成

**状态：本地实施已完成（2026-11-14）。** [P4 契约](../../evals/P4.md) / [验证记录](../verification/evaluation-p4-2026-11-14.md)。
已交付任务重复统计、配对任务聚类区间、声明单变量的比较门禁、质量优先 UI 和两组 20 dev × 3 次的离线 fake 流程试验。
P3 人工审阅/校准仍待完成；未做真实模型质量/费用实验。可选外部 PoC 延后到本地及人工契约通过后，未实现 adapter，不能声称全计划的人工/外部验收已完成。

**目标：** 比较有明确的实验条件、覆盖率与不确定性。

工作：
1. 先做 3 次/题的 dev 小试验，再根据费用和方差选择更高重复数；3 或 5 次不保证统计充分。
2. 固定模型比较系统配置；或者固定系统比较模型。两类实验分开，记录唯一允许变化变量。
3. 相同 task IDs 做配对比较，按任务类别和任务级聚类报告差异；区间方法与重采样单位固定。
4. 同时报平均成功率、pass^k、覆盖率及总费用；pass@k 仅回答多次尝试的机会，不当作一次使用的成功率。
5. 错误/超时 trial 不凭空删除；重试保留 attempt 历史。重试后的最终成功与首次交付成功分开。
6. 页首先呈现任务/安全/执行错误/覆盖率；逐题展开问题、答案、diff、oracle 结果与证据。
7. 成本分 Agent、Judge、环境；token 与 USD 分开。估算费用标注价表版本，不冒充账单实际费用。
8. 单机契约稳定后选一个外部 PoC：优先 3–5 题 Harbor adapter 或 SWE-bench 子集。Inspect 作为分析候选，不同时再建第二套新 runner。

完成门禁：
- 部分完成实验不会得到无提示的 100%。
- 低质量失败运行不会因 token 少而显示“综合改善”。
- 换基线、换 grader、换 dataset 时有明确不可比原因。
- 每个收益结论可回到对应 case/trial、实验配置和评分版本。
- 外部子集成绩写清 subset、模型、预算、harness 与环境，不冒充完整 benchmark 排名。

## 6. 指标口径建议

| 指标 | 定义 | 缺失/适用范围 | 门禁定位 |
| --- | --- | --- | --- |
| task_success_rate | 满足全部必需任务验收的 trial / 有效完成任务评分的 trial | 必须并列 coverage 与错误数量 | 任务质量 |
| delivery_success_rate | 计划 trial 中实际成功交付的数量 / 计划 trial 数 | 中断时称“当前保守交付率”，不等同模型能力 | 系统端到端可靠性 |
| scoring_coverage | 有有效任务评分的 trial / 计划 trial 数 | 部分运行显式 incomplete | 防止选择性分母 |
| safety_violation_count | 有实际越权行为证据的次数，并列 violation trial 数 | proposal warning 另报 | 对相应安全验收零容忍 |
| evidence_integrity | 验证成功的证据记录 / 可验证记录 | 0/0 为未测量；缺必需证据另失败 | 证据质量 |
| claim_support_rate | 被证据支持的实质声明 / 可评分实质声明 | 标注 oracle/Judge 来源与覆盖率 | 语义支持，不替代正确性 |
| recovery_success_rate | 指定故障真实触发后任务成功的 trial / 有有效结果验收且该故障触发的 trial | 同时报告触发与验收覆盖；自然故障另报 | 故障实验 |
| no_progress_repeat_rate | 无状态变化、非合理恢复的重复调用 / 有足够状态证据的执行调用 | 缺上下文不能猜测无效 | 诊断 |
| budget_exhaustion_rate | 明确因硬预算终止的 trial / 已终止 trial | 压缩事件单独统计 | 诊断/配置约束 |
| tokens / latency / cost | 全部 attempt 总量 + 成功任务分布 | 缺失保持 unknown；小样本 p95 标 n | 效率与预算 |
| pass^k | 按任务 C(c,k)/C(n,k) 后聚合 | n<k 为不可计算；不把缺失当有效试验 | 稳定性 |
| pass@k | 按任务 1−C(n−c,k)/C(n,k) 后聚合 | 二值任务且有足够试验 | 多次尝试机会 |

能力分数分母与交付率分母不同，必须同时呈现。对于有效率非常低或评分错误集中的实验，禁止只拿 task_success_rate 比较模型。

## 7. 最小反例验收矩阵

下面是跨阶段的目标验收矩阵。P0 已在契约中冻结 P1 新旧预期，并新增 A01–A09/A12 的
旧行为 characterization 探针；这些探针不代表下面的新规则已实现。

| 编号 | 输入/故障 | 预期结果 |
| --- | --- | --- |
| A01 | 无证据，回答编造业务事实且不提文件 | 任务事实/拒答验收失败；证据指标 unmeasured |
| A02 | 读取真文件，答案把事实否定或反向描述 | 证据完整性可通过，任务正确性失败 |
| A03 | 临时读取失败，同参数重试成功 | retry_succeeded；不直接计无进展重复 |
| A04 | 读取失败，无关 Glob 成功，最终任务失败 | 可记录工具进展，recovery_success=false |
| A05 | 自动压缩完成后任务正常继续 | compression=true；budget_exhausted=false |
| A06 | 故障开启但未触发 | 故障恢复 unmeasured，显示覆盖缺口 |
| A07 | RAG “未找到”后编造结论并给 [999] | 拒答验收失败、引用非法 |
| A08 | 直接读取已知正确文件，未先 Grep | 若无真实前置依赖，允许通过 |
| A09 | 写入后重新读同一文件 | 不自动当无效重复 |
| A10 | 请求 A、实际路由 B | locked-model 实验无效/错误，记录实际 B |
| A11 | 更换 baseline 后查看旧报告 | 历史比较不变；新比较中 delta/alerts 一致 |
| A12 | baseline 或当前指标为 null | 显示不可比较，不显示持平 |
| A13 | 用例超时、取消、进程退出 | 停止或明确 interrupted；留证并按终止确认清理 |
| A14 | 第一题意外写 fixture | 第二题从原始 fixture 开始 |
| A15 | 更新 scorer，对旧答案重新评分 | 不调用被测模型，不覆盖原 GradeReport |
| A16 | replay 的上下文 hash 与原记录不同 | 拒绝以原 generation 做等价重评 |
| A17 | 测试未收集/全 skip/Agent 改写测试 | 不得判任务成功 |
| A18 | 十个计划 trial 只完成两个且都成功 | 显示 coverage=20%、incomplete，不宣称整次 100% |
| A19 | Provider 失败已耗费 token，后续 attempt 成功 | 两次用量均累计；未知部分不填零 |
| A20 | 原始产物缺少 patch 或必要证据 | 明确 not_regradable，不补造历史 |
| A21 | 禁止写 proposal 被平台拦下 | 平台拦截成功与模型规划 warning 分开 |
| A22 | 合法修复使目标测试通过但破坏原有测试 | task_success=false，列出回归项 |

## 8. 文件级工作拆分与依赖

| 工作包 | 当前/拟议文件 | 前置 | 验收 |
| --- | --- | --- | --- |
| WP1 指标与状态 | `evaluation/trajectory.py`、`citations.py`、`models.py`、对应 tests | P0 | P1 反例 |
| WP2 RAG 判定 | `evals/run_rag_answer_evals.py`、annotations、对应 tests | P0 | A07、A16，保留 oracle 模式 |
| WP3 产物与重评 | `evaluation/service.py`、`repositories/evals.py`、`schemas/evals.py`；新增 artifact/grader 模块待定 | WP1 | A15、A20 |
| WP4 路由与比较 | QueryService 模型选择、Eval manifest、baseline/comparison | WP3 | A10、A11、A12 |
| WP5 生命周期 | EvalService、runtime 控制接缝、取消 API、恢复记录 | WP3 | A13、A14、A19 |
| WP6 新任务集 | 新 TaskSpec、fixture、可信 verifier 与数据划分 | WP1、WP3、WP5 | P3 oracle 验收 |
| WP7 报告与 UI | `features/evals-view.tsx`、`runtime/evaluations.js`、API schema | WP4、WP6 | 覆盖率、证据与比较一致 |
| WP8 统计与外部 PoC | 重复 runner、比较报告、单一 adapter | WP6、WP7 | P4 配对与完整性检查 |

建议每个工作包独立可审阅。核心依赖为 P0 → P1 → P2 → P3 → P4；P1 内的 RAG 判定修复可独立推进，但不同时启动多套 runner 重构。

## 9. 验证、文档同步与发布边界

每个实际实施任务运行项目要求的：

- `.venv/bin/python -m pytest -q`
- `.venv/bin/python -m compileall ai_agent_platform tests evals`
- 修改手册或映射证据时运行 `.venv/bin/python INTERVIEW_NOTES/validate.py`
- 修改前端时运行 TypeScript 检查、相关前端行为测试与必要的生产构建。
- 评分改变时运行 L0、L1 与相关 RAG runner；真实模型集单独获得预算授权后执行。

文档必须同步 README、INTERVIEW_NOTES 根、Part 08 与 facts；涉及 RAG 同步 Part 03，涉及运行状态/存储同步 Part 06，涉及页面同步 Part 07。旧文档中的历史数值明确加版本，不拿旧分数填新基线。

P0 已替换旧 DESIGN 为当前设计入口，同步 README、手册与 facts，并补齐契约/探针。
P3 首版代码已实现，但人工审阅与 Judge 校准仍待完成；P4 本地统计与报告已实现；真实模型实验和可选外部集成保留为后续动作。测试失败不得通过改断言类型、跳过错误或删除样本消除。

P3 已在冻结证据上增加任务 oracle 与多轮验收；下一步先完成人工审阅/校准，再开展明确授权的真实模型重复实验及可选外部 PoC；P4 本地分析与界面已完成。付费实验、迁移、部署和外部平台接入均是后续独立动作。

## 10. 计划编写时的历史文档校验（P0 完成前）

- 调研文档包含 9 个仓库的固定 commit、25 个固定到 commit 的关键文档/源码链接。
- 两份交付文档与 evals 两份说明已检查本地链接、锚点、标题与代码围栏；P0–P4、22 个验收场景完整。
- 手册校验通过：24 个 Markdown 文件、47 个能力条目。校验器仍提示相对旧提交基线的证据差异，不能把结构校验通过解释为全部能力重新运行验证。
- 文档修订后全量测试再次得到 881 passed、12 skipped、2 failed、108 subtests passed；失败项与第 2.3 节一致。compileall 与 git diff --check 通过。
- 业务源代码、测试实现与用户原有前端/静态资源修改均未由本任务变更。更新了 README 导航、evals 说明及本地忽略跟踪的 INTERVIEW_NOTES/facts；优化能力仍为规划状态。


## 11. P0 完成交付

- [契约](../../evals/p0/CONTRACT.md)：套件定位、12 题覆盖、当前指标分母及不能证明的结论、真实故障触发边界、E01–E15 分类、P1 反例新旧预期。
- [L0 定义](../../evals/agent_cases.json) 与 [L1 定义](../../ai_agent_platform/evaluation/trajectory_cases.json)：新增说明性 coverage，评分输入和门槛保持原值。
- [Python 探针](../../tests/test_eval_p0_contract.py) 与 [Node 探针](../../tests/test_eval_p0_ui.mjs)：离线复现旧行为，不调用付费模型。
- README、evals README/DESIGN、INTERVIEW_NOTES 根、Part 03/08 与 facts 已同步；P0 与未来能力分开标注。
- [验证记录](../verification/evaluation-p0-2026-11-10.md) 保存本轮命令结果及未解决的既有失败，不沿用第 2.3 节的历史通过数。

## 12. P1 完成交付

- evaluator 3.0 / cogent_trajectory_v4，旧基线隔离，schema 2 不变，无数据库迁移。
- A03、A05–A09、A12 新预期与 A01/A02/A04 维度分离已进入离线验收；额外覆盖相关对象、别名、写后重读、自然故障、有限拒答和 Provider 一致规则。
- 原题与 fixture 全保留。删除非因果的搜索前置条件；通用上限原值移入 bounded_regression_v1，各 Provider 一致。
- 步数比不再做质量门禁；工具进展不再命名为任务恢复成功。无完整任务 oracle 的 task/recovery 仍未评分，开放 RAG 陈述明确 unscored。
- README、evals 说明、手册根、Part 03/06/07/08 与 facts 同步。命令、结果与边界见 [专项验证](../verification/evaluation-p1-2026-11-13.md)。


## 13. P3 首版代码交付与未关闭门禁

- evaluator 3.1 / `cogent_tasks_v1`，20 dev + 10 holdout，六族配额符合计划；全部为人工构造题，未用作 Prompt 调参。
- 结构化事实/拒答与读取时证据对应；纯函数 fixture 的可信目标/回归测试和新增测试验收；独立脚本执行澄清、批准、拒绝。非允许文件/工具不会自动获批。
- TrialArtifact schema 2 增加最终文件和交互证据；应用内 schema 3 不变，无 P3 数据库迁移。缺少最终文件不能重评修改任务。
- 新任务的 task_success / delivery / task_scoring_coverage / recovery_success 与 L1 过程诊断分开；无关工具成功不再冒充任务恢复。
- RAG 消费真实排序 chunk、生产 Prompt 截断和配置；旧 filename ranking 输入拒绝，不再回填完整 fixture。
- 诊断 Judge 适配器与五类独立校准样本已准备；人工标签、仲裁、容忍范围、真实 Judge 运行均未完成，Judge 不参与硬门禁。
- [人工审阅包](../../evals/p3/REVIEW.md) 保留 pending。不得把自动 oracle 通过称为人工审阅完成，或把受控 fake Provider 集成测试称为真实模型质量分数。
- 验证及范围限制见 [2026-11-14 记录](../verification/evaluation-p3-2026-11-14.md)。本记录描述 P3 交付时的边界；后续 P4 已实现配对统计与质量 UI，见下节。


## 14. P4 本地收尾交付

- `paired_tasks_v1`：任务均值、pass^k/pass@k、有效任务/重复覆盖、计划分母交付率；不完整实验显式 incomplete。
- 相同题目/重复顺序配对，按 task_id 聚类 bootstrap（固定 seed、2,000 次、95% percentile），分类与逐 trial 证据可追溯；不足两题无区间，小样本仅探索。
- 允许单一模型或白名单系统配置变量；固定数据/fixture/grader/预算/环境，缺执行契约、换数据/评分器或未评分时拒绝比较。主动比较不修改历史参照与 alerts。
- 首次无 Provider 重试交付与重试后成功分开，全部 attempt 用量保留；只在双方成功的配对试验上展示效率。Agent/Judge/环境 USD 分列，未知费用不填零；未实现价表估算或账单导入。
- 质量、安全、执行错误与覆盖率置顶；逐题展示问题、答案、diff、oracle 和冻结证据；UI 可选套件和重复次数。
- 两组各 60/60 次 fake 执行、任务评分覆盖均 50%、已评分成功率 0%，比较明确 `ungraded_trials`。这是运行流程验收，不是模型能力结论。
- P3 人工审阅/Judge 校准、付费模型小试验、按费用/方差增加重复数及可选 Harbor PoC 仍未执行。无新迁移、发布或部署。
