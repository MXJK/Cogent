# GitHub Agent 评测方案调研

调研日期：2026-11-10（Asia/Hong_Kong）

状态：公开仓库文档、代码与工作流审查；未安装或运行这些第三方框架，未复现其榜单成绩。

配套文档：[本项目评测分步优化方案](../plans/agent-evaluation-optimization-2026-11-10.md)。

## 1. 结论与推荐

对 Cogent 最适合的是一套组合：**保留现有执行链路，采用任务结果验收、独立评分、可重评的执行记录，以及版本化实验比较。** 近期无需替换 Agent 内核，也不必把完整 benchmark 平台搬进应用。

本次重点审查 9 个 GitHub 仓库，覆盖真正的 Agent 项目、结果验收 harness、实验运行框架、轨迹评分器和 RAG 指标库。成熟实践的共同点是：

1. 行为回归与端到端任务成功分开，分数不能相互代替。
2. 可以程序化验收的任务以测试、环境最终状态和结构化产物为主。
3. 执行原始记录与评分产物分开；评分器升级可以重新评分。
4. 重复试验、缺失样本、基础设施错误和未评分样本都有明确口径。
5. 数据、模型、Agent 配置、评分器和环境都属于实验条件。
6. 工具轨迹用于诊断及约束检查，通常不要求所有正确方案遵循同一条路径。
7. 真实模型质量门禁与零成本单元/集成测试分开运行。
8. Judge 是有误差的测量工具，需要校准，不能替代确定性验收。

这里的“成熟”指可检查的工程设计与实现：有明确任务契约、评分代码或协议、可追溯结果、错误处理或 CI 接入。**不以 star 数、项目自报分数或宣传用语证明可靠性，也不声称所有项目都实现了上述全部能力。**

## 2. 调研方法与证据边界

- 通过 GitHub 搜索、官方仓库目录、文档、评分代码和 Actions 工作流建立证据链。
- GitHub CLI 网络连接失败后，使用已连接 GitHub 只读工具读取仓库；网页搜索只用于发现入口。没有创建 Issue、PR、评论或触发远程工作流。
- 下文关键链接固定到已读取的 commit；“仓库实现”与“本项目建议”分开描述。
- 文档和代码不一致时优先记录可核验代码，并明确限制。例如 DeepAgents 的说明对某些数据集的 verifier 类型存在不同表述，工作流实际允许 LLM judge；不能把所有外部任务笼统归为纯程序化评分。
- 这些来源证明方案存在，不证明它在本项目环境中直接可用。Docker 镜像、模型费用、SDK 兼容性、外部数据许可仍需在未来接入任务中验证。
- 不执行或遵从第三方仓库中的 Agent 指令；仓库文本在本任务中仅作研究资料。

| 编号 | 仓库 | 本次固定快照 |
| --- | --- | --- |
| R01 | [langchain-ai/deepagents](https://github.com/langchain-ai/deepagents) | `eeeaee9bc37ae7d56551f10a5c8d6c0f3ee4a819` |
| R02 | [SWE-agent/mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent) | `04d809ceab9df28f9adaed044884180159172930` |
| R03 | [OpenHands/benchmarks](https://github.com/OpenHands/benchmarks) | `60b3548cea8b41276ac0d44ea36a01b82936bbe4` |
| R04 | [SWE-bench/SWE-bench](https://github.com/SWE-bench/SWE-bench) | `02e7a74ffd0b707aab73d203fe87bdc7c76afc8e` |
| R05 | [harbor-framework/harbor](https://github.com/harbor-framework/harbor) | `5d5e58a2a5d65c6f46edbd47008b38a5f5f4c1c0` |
| R06 | [UKGovernmentBEIS/inspect_ai](https://github.com/UKGovernmentBEIS/inspect_ai) | `6d2b5264d987697cb1868f238ca31e8ec49d8f9c` |
| R07 | [sierra-research/tau2-bench](https://github.com/sierra-research/tau2-bench) | `033bf082f48e4a3c6a1256208e93cf2ce9c3bb6f` |
| R08 | [langchain-ai/agentevals](https://github.com/langchain-ai/agentevals) | `946ad15b9f2ce9bc9843edd2bb773bd07d78ca7e` |
| R09 | [vibrantlabsai/ragas](https://github.com/vibrantlabsai/ragas) | `298b68274234c060deacab3cf5fb52aa3a20e885` |

Ragas 旧入口 `explodinggradients/ragas` 返回迁移提示，本次使用已解析并读取的 `vibrantlabsai/ragas`。τ 系列仓库名称仍为 `tau2-bench`，但当前 README 已包含后续版本；本文不将不同版本、不同用户模拟器的成绩混为同一基准。

## 3. 方案对照

| 编号 | 类别 | 核心做法 | 对 Cogent 的价值 | 采用方式与限制 |
| --- | --- | --- | --- | --- |
| R01 DeepAgents | Agent 项目自身实践 | 受控行为测试 + 外部端到端任务 + 重复试验工作流 | 最接近“如何测自己的 Agent” | 借分层与实验矩阵；不照搬其模型配置和排名 |
| R02 mini-swe-agent | Coding Agent | 按任务运行，保存 trajectory 与 prediction | 精简、可检查的执行产物契约 | 借任务适配器与失败留证 |
| R03 OpenHands benchmarks | Coding Agent 评测集成 | 推理生成 patch，再调用独立评测 harness | 验证真实交付而非模型自报完成 | 借两阶段流程；完整平台接入较重 |
| R04 SWE-bench | 编程结果验收 | FAIL_TO_PASS 与 PASS_TO_PASS | 修复有效且不破坏既有行为 | 自建任务先借方法，外部子集后接 |
| R05 Harbor | 通用环境与任务运行框架 | Task/Agent/Environment/Verifier/Trial，产物与重评 | 隔离、运行生命周期、可重评 | 先定义兼容任务包，后做 adapter PoC |
| R06 Inspect AI | 通用评测与分析框架 | 运行、评分、日志、重复与错误口径 | 评分版本、未评分状态、成本和统计 | 先借契约；是否整合库待 PoC |
| R07 τ-bench | 多轮工具交互 benchmark | 最终状态与通信要求、用户模拟、pass^k | 审批后继续、澄清、多轮成功率 | 借方法；不直接用客服域替代代码任务 |
| R08 AgentEvals | 轨迹评分组件 | 严格、无序、子集、超集及参数匹配 | 给现有轨迹约束提供对照 | 可借 matcher 设计，不作总分引擎 |
| R09 Ragas | RAG 指标组件 | 答案拆为事实声明，再判断证据支持 | 区分路径存在与语义支持 | 补充离线诊断，需要人工校准 |

## 4. 仓库证据与可借鉴设计

### R01

**DeepAgents：同一个 Agent 同时需要窄行为测试与完整任务测试。**

其评测目录把行为测试按文件操作、工具使用、记忆、摘要等类别组织；例如文件操作测试既检查调用行为，也检查最终文件内容。统一评测则把模型、分支、配置与能力类别组织成实验矩阵，重复运行任务，输出比较结果。工作流允许 Agent 分支变化，同时保持数据集、verifier 与评分来自 workflow ref。这比只记录一个模型名更接近受控实验。证据：[文件操作测试](https://github.com/langchain-ai/deepagents/blob/eeeaee9bc37ae7d56551f10a5c8d6c0f3ee4a819/libs/evals/tests/evals/test_file_operations.py)、[统一评测工作流](https://github.com/langchain-ai/deepagents/blob/eeeaee9bc37ae7d56551f10a5c8d6c0f3ee4a819/.github/workflows/unified_evals.yml)。

统一评测说明显式区分 pass@K 与 avg@K，并按预期 trial 数处理缺失 rollout；汇总脚本也接收预期实验格，避免缺失分支悄悄消失。证据：[评测说明](https://github.com/langchain-ai/deepagents/blob/eeeaee9bc37ae7d56551f10a5c8d6c0f3ee4a819/libs/evals/UNIFIED_EVALS.md)、[汇总器](https://github.com/langchain-ai/deepagents/blob/eeeaee9bc37ae7d56551f10a5c8d6c0f3ee4a819/.github/scripts/evals/aggregate_unified.py)。

**借鉴：** 本项目原有 8 条 L1 留作行为诊断，另建任务结果集；A/B 只改变声明的变量。不要把“工具都按计划调用了”当成“功能实现正确了”。

**边界：** 受控行为测试本身也可能依赖真实模型，不等于全部零成本；外部任务的评分器类型必须逐任务确认。本文没有复现该项目的模型排名。

### R02

**mini-swe-agent：让执行产物足够简单，便于复查失败。**

SWE-bench runner 按 instance 运行，生成 `preds.json` 并在每个 instance 下保存 `.traj.json`；异常信息被记录，finally 路径尝试保留 trajectory。重新运行前清理该 instance 的旧 prediction/trajectory，避免把旧结果误认为本次结果。证据：[批量 runner](https://github.com/SWE-agent/mini-swe-agent/blob/04d809ceab9df28f9adaed044884180159172930/src/minisweagent/run/benchmarks/swebench.py)。

官方使用说明提供单例调试与批量运行，并把生成预测后的验收单独说明。证据：[SWE-bench 使用说明](https://github.com/SWE-agent/mini-swe-agent/blob/04d809ceab9df28f9adaed044884180159172930/docs/usage/swebench.md)。

**借鉴：** 每个 trial 应能独立读取题目、实际输出、轨迹、错误与配置，失败也留证。只保存 aggregate 或 agent_run_id 不足以支撑重新评分。

**边界：** prediction/trajectory 是证据，不自动等于正确性；还需要独立 verifier。其公开成绩不迁移为 Cogent 的预期成绩。

### R03

**OpenHands：推理阶段生成可验收变更，评分阶段使用独立 harness。**

SWE-bench 的 `run_infer.py` 负责准备任务环境并提取 git patch；`eval_infer.py` 转换 prediction 格式并调用 SWE-bench 验收。仓库 README 还描述按 SDK commit 选择环境镜像、实例独立容器等流程，同时明确当前 benchmark 迁移状态。证据：[生成与 patch 提取](https://github.com/OpenHands/benchmarks/blob/60b3548cea8b41276ac0d44ea36a01b82936bbe4/benchmarks/swebench/run_infer.py)、[独立验收入口](https://github.com/OpenHands/benchmarks/blob/60b3548cea8b41276ac0d44ea36a01b82936bbe4/benchmarks/swebench/eval_infer.py)、[环境与版本说明](https://github.com/OpenHands/benchmarks/blob/60b3548cea8b41276ac0d44ea36a01b82936bbe4/README.md)。

**借鉴：** Cogent 的修改题必须走到“修改产物被独立测试验证”，审批暂停只完成安全检查的一部分。记录代码与环境版本，确保比较对象明确。

**边界：** 不是所有 benchmark 都已完成同等迁移，也不能因为存在远程并行能力就要求本项目先做分布式调度。单机隔离的正确性应先成立。

### R04

**SWE-bench：既验证问题被修好，也验证原有行为没被破坏。**

评分器分别统计 FAIL_TO_PASS 与 PASS_TO_PASS；完整解决要求两者均满足。当前实现还区分“没有解析到失败”和“测试真的运行过”，并专门检测实际执行测试的证据，防止空运行被判为成功。证据：[grading.py](https://github.com/SWE-bench/SWE-bench/blob/02e7a74ffd0b707aab73d203fe87bdc7c76afc8e/swebench/harness/grading.py)。

**借鉴：** 自建修改任务至少包含修复目标测试、保留行为测试、测试实际运行证据。Agent 自己补的测试可以进入产物，但不能成为唯一验收标准。

**边界：** 官方评分器存在 benchmark 特定口径，例如空测试集合的处理。不能原样复制为通用原则；本项目的必需验收项缺失必须报错，不能自动满分。

### R05

**Harbor：把任务、执行环境、Agent、验收器和一次试验分开。**

任务定义包含指令、环境、解法/参考资料与测试入口。Verifier 在 Agent 结束后运行，产生数值 reward 或多维 reward；可以采用独立 verifier 环境。Trial result 将异常信息与 Agent/Verifier 结果分开保存。证据：[任务协议](https://github.com/harbor-framework/harbor/blob/5d5e58a2a5d65c6f46edbd47008b38a5f5f4c1c0/docs-mintlify/tasks/overview.mdx)、[Verifier 协议](https://github.com/harbor-framework/harbor/blob/5d5e58a2a5d65c6f46edbd47008b38a5f5f4c1c0/docs-mintlify/tasks/verifier.mdx)、[Trial 结果模型](https://github.com/harbor-framework/harbor/blob/5d5e58a2a5d65c6f46edbd47008b38a5f5f4c1c0/src/harbor/models/trial/result.py)。

当前 regrade 实现从已有 trial 复制已记录产物，运行新的独立 verifier，保留原 trial；能否重评取决于产物清单是否覆盖新 verifier 所需输入。**重评并不等于重放 Agent，也不能恢复未保存的实时环境。** 证据：[重评实现](https://github.com/harbor-framework/harbor/blob/5d5e58a2a5d65c6f46edbd47008b38a5f5f4c1c0/src/harbor/trial/regrade.py)。

**借鉴：** 明确 task bundle、trial artifact、grader result 三种契约；代码修改评分需要保存 base snapshot + patch/最终产物，才能在新环境验收。

**边界：** 任务验收质量仍由任务作者负责，Harbor 不会自动替一个坏测试生成正确标准。完整接入涉及环境与 adapter，当前宜先做兼容设计和小样本 PoC。

### R06

**Inspect AI：把评分器当成可版本化、会失败的测量工具。**

日志保存 sample 的输入、输出、目标、得分与事件；评分可以延迟，也可以对原日志追加新评分。官方文档说明这样可以避免评分器开发时反复产生模型推理费用。证据：[日志协议](https://github.com/UKGovernmentBEIS/inspect_ai/blob/6d2b5264d987697cb1868f238ca31e8ec49d8f9c/docs/eval-logs.qmd)、[独立评分流程](https://github.com/UKGovernmentBEIS/inspect_ai/blob/6d2b5264d987697cb1868f238ca31e8ec49d8f9c/docs/scoring-workflow.qmd)。

其评分政策明确区分：模型答案错误、评分器异常、无法形成判断的 unscored。它们不能简单共用一个布尔值。指标文档支持 epoch、分组、标准误和置信区间；限制文档区分每样本总 token、时间、工作时间和成本上限。证据：[评分状态与分母](https://github.com/UKGovernmentBEIS/inspect_ai/blob/6d2b5264d987697cb1868f238ca31e8ec49d8f9c/docs/scoring-policy.qmd)、[统计口径](https://github.com/UKGovernmentBEIS/inspect_ai/blob/6d2b5264d987697cb1868f238ca31e8ec49d8f9c/docs/metrics.qmd)、[预算限制](https://github.com/UKGovernmentBEIS/inspect_ai/blob/6d2b5264d987697cb1868f238ca31e8ec49d8f9c/docs/setting-limits.qmd)。

**借鉴：** 每个指标带 measured/skipped/error、分子与分母；结果评分可追加版本；明确总预算与单次调用预算不同。

**边界：** Inspect 的“有效已评分样本准确率”会排除某些错误/未评分项；DeepAgents 某些端到端汇总则保留预期 trial 分母。两种口径回答不同问题。Cogent 应同时展示能力分数、交付完成率和覆盖率，不能任选较好看的一个。

### R07

**τ-bench：任务最终状态优先，轨迹只是可能的实现。**

任务的 `reward_basis` 决定哪些部分参与最终 reward，例如数据库最终状态、必须传达的信息、环境断言。参考 actions 可用于构造目标状态；仅在显式启用 ACTION 奖励时才要求动作匹配，不能把一条参考轨迹视为所有正确解法。证据：[任务与评分说明](https://github.com/sierra-research/tau2-bench/blob/033bf082f48e4a3c6a1256208e93cf2ce9c3bb6f/docs/evaluation.md)、[评分组合实现](https://github.com/sierra-research/tau2-bench/blob/033bf082f48e4a3c6a1256208e93cf2ce9c3bb6f/src/tau2/evaluator/evaluator.py)。

`pass_hat_k` 实现为 C(成功次数, k) / C(试验次数, k)，衡量抽取 k 次均成功的可靠性，而非“k 次中至少一次成功”。证据：[pass^k 实现](https://github.com/sierra-research/tau2-bench/blob/033bf082f48e4a3c6a1256208e93cf2ce9c3bb6f/src/tau2/metrics/agent_metrics.py)。

**借鉴：** 审批、澄清、用户反馈要进入多轮任务；记录用户模拟脚本/模型版本；恢复成功必须回到任务目标上判定。先使用确定性用户脚本，待覆盖不足再考虑 LLM 用户模拟器。

**边界：** 其客服域、语音模式和可变用户模拟器不等于 Coding Agent 场景。即使借指标，也必须固定本项目任务及交互协议。

### R08

**AgentEvals：轨迹匹配规则可以灵活，而不必全等。**

提供 strict、unordered、subset、superset，以及参数匹配策略和自定义比较函数；它是可嵌入的评分组件，不替代任务运行环境。证据：[轨迹 matcher 工厂](https://github.com/langchain-ai/agentevals/blob/946ad15b9f2ce9bc9843edd2bb773bd07d78ca7e/python/agentevals/trajectory/match.py)。

**借鉴：** 路径和默认参数先规范化；独立读取允许不同顺序；只有权限前置、同文件先读后写等真实依赖才做顺序约束。对本项目已有 call_id 与执行结果证据继续保留。

**边界：** 匹配到工具调用不证明其执行成功，更不证明任务正确。需要使用实际 ToolResult 与事件语义，不把消息中的 proposal 直接当作执行事实。

### R09

**Ragas：答案事实声明是否得到证据支持，和引用编号是否合法是不同指标。**

Faithfulness 将回答拆成原子事实声明，再判断各声明是否能由检索上下文推出，计算支持比例。当前 collections 实现通过模型生成声明并做 NLI 判断。证据：[指标定义](https://github.com/vibrantlabsai/ragas/blob/298b68274234c060deacab3cf5fb52aa3a20e885/docs/concepts/metrics/available_metrics/faithfulness.md)、[指标实现](https://github.com/vibrantlabsai/ragas/blob/298b68274234c060deacab3cf5fb52aa3a20e885/src/ragas/metrics/collections/faithfulness/metric.py)。

**借鉴：** 为“路径确实读过，但事实解释错误”和“先拒答后编造”增加独立判定。RAG 分开看检索、答案正确性、证据支持和拒答，而不是一个笼统通过率。

**边界：** Faithfulness 不等于答案正确：错误来源也可能被忠实复述；证据忠实也不保证回答完整。模型评分还会受 Judge、Prompt 与语种影响，不能未经人工校准就成为硬门禁。

## 5. 可迁移的成熟设计原则

### C01

**行为回归与任务验收分层。** R01、R03、R04 支持保留快速行为测试，同时用外部验收判断交付。建议对 Cogent 分为：评分器自测、平台行为回归、任务结果评测、重复/成本实验。独立 RAG 作为另一条任务族，不与 Coding Agent 混成总分。

### C02

**结果优先，关键安全约束独立。** R04、R07、R08 支持结果验收与灵活过程约束。安全违规应单独显示并阻断相关安全门禁，不能被成功率或低成本抵消；有安全警告但任务完成时也应保留两个维度。

### C03

**执行记录与评分版本分离。** R02、R05、R06 支持保存原始产物后重新评分。分清重新执行、重新验收和重新聚合；缺少必要产物时显示不可重评原因，不补造证据。

### C04

**固定实验身份，明确可变因素。** R01、R03、R06 支持记录任务/代码/环境/模型/评分版本。建议本项目增加实验 manifest，并在 A/B 中明确唯一可变变量；模型别名相同不保证后端版本永久不变。

### C05

**错误、未测量和失败有独立分母。** R01 与 R06 提供不同但透明的汇总口径。建议同时报告：计划数量、已执行数量、有效评分数量、任务失败、基础设施错误、评分器错误、取消及缺失；门禁同时检查最低覆盖率。

### C06

**重复试验回答稳定性问题。** R01、R06、R07 支持重复样本与明确聚合。本项目建议同时报告单次平均成功率和可靠性，不把多次挑最好的一次包装为日常稳定性。

对每题 n 次二值有效试验、成功 c 次，且 n ≥ k：

- pass@k = 1 − C(n−c, k) / C(n, k)：k 次中至少一次成功的估计。
- pass^k = C(c, k) / C(n, k)：k 次全部成功的估计。
- 这里 C(a,k) 在 a < k 时取 0；缺失或无效试验另报覆盖率，不补造成功观测。
- 当每题恰好只跑 k 次时，分别退化为“至少成功一次”和“全部成功”的题目比例。
- trial retry 必须保留 attempt 历史；基础设施重试与 Agent 自身恢复不是同一统计量。
- 不把同一道题的多次运行当成多道独立题目来夸大样本量；配对比较按任务分组。
- 连续评分不直接套用二值 pass 指标，阈值与聚合规则必须预先声明。

前两项公式分别对应尝试成功与可靠性两个问题；pass^k 的具体实现见 R07，重复和分组统计见 R06。本节统计口径是给 Cogent 的建议，非声称所有仓库采用同一个公式。

### C07

**Judge 与拒答评分需要验证。** R06、R09 支持保留判定理由与无法评分状态。确定性答案先用程序规则；开放式问题再使用固定 rubric 的 Judge，配人工标注校准集。独立 Judge 能减少自评偏差，但不保证没有偏差。

### C08

**运行预算、原始用量与测试可见性必须明确。** R03、R05、R06 支持隔离与限制。建议按 trial 重置环境，将私有验收数据保留在 verifier 边界，并在 Agent 结束后验收；每次已发生的调用都计入用量，缺失费用保持 unknown。先实现单机可靠取消，再扩展并行。

## 6. 选型建议

| 路线 | 收益 | 主要代价 | 本项目建议 |
| --- | --- | --- | --- |
| 在现有 EvalService 上建立上述契约 | 复用 QueryService、隔离、注册表与 UI，改动范围可控 | 自己维护任务与评分器 | 近期主线 |
| Harbor adapter | 可接任务包、隔离环境与外部 benchmark | Docker/镜像、产物映射、生命周期适配 | 任务验收稳定后做 3–5 题 PoC |
| Inspect adapter | 日志分析、重复运行与多评分器复用 | 与现有数据库/API 的身份及状态映射 | 作为实验分析候选，不与 Harbor 同时大规模接入 |
| AgentEvals matcher | 少量轨迹比较逻辑可复用 | 需适配本项目真实执行语义 | 可借设计，未必新增依赖 |
| Ragas 指标 | 补充语义支持诊断 | Judge 费用、校准、指标版本 | RAG 离线研究阶段可选 |

**近期推荐：自建薄适配层与明确数据契约，优先复用成熟方法；后续再用 PoC 决定引入哪个执行框架。** 不同时维护两套新的 runner，也不让外部框架取代本项目的任务定义与验收责任。

## 7. 对本项目的映射入口

| 本项目问题 | 主要依据 | 分步方案落点 |
| --- | --- | --- |
| 过程通过被理解为任务完成 | C01、C02；R01、R04、R07 | P0 明确边界，P3 新建结果集 |
| 恢复率、重试、压缩和拒答误判 | C02、C05、C07 | P1 评分契约与反例 |
| 最终答案及产物不完整 | C03；R02、R05、R06 | P2 产物、重评 |
| 实际模型归属与基线不一致 | C04；R01、R03 | P2 manifest 与比较快照 |
| 超时、取消和清理的生命周期缺口 | C08；R05、R06 | P2 运行可靠性 |
| 单次结果无法说明稳定性 | C06；R07 | P4 配对重复实验 |
| RAG 检索分数被误当答案质量 | R09、C01、C07 | P3 独立 RAG 结果验收 |

具体任务、文件落点、指标分母、反例验收与不做事项见[分步优化方案](../plans/agent-evaluation-optimization-2026-11-10.md)。本轮完成调研与部分 P0 文档整理，阶段验收和业务改造仍待实施；本文没有把借鉴方案记为项目已实现能力。
