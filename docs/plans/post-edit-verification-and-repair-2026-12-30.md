# Cogent 改后验证与自主纠错设计

2026-12-30 · 面向 `cogent-v1` 的设计。PR 1–3 内核实验已实现，见[实际验收记录](../verification/post-edit-verification-2026-12-30.md)。PR4 已接通交付契约、ChangeSet、展示和配对评测，见[验收记录](../verification/post-edit-verification-pr4-2026-12-30.md)。PR5 已接入 Django、SymPy 指定基线的预置镜像和同进程来源采集，见[环境与留出集验收](../verification/post-edit-verification-pr5-2026-12-31.md)。PR6 已升级至 `verification-v2`（候选测试排序、受限单条失败定位、保守止损与干预后归因指标），并完成同条件配对复测，见[引导优化与归因验收](../verification/post-edit-verification-pr6-2026-12-31.md)。以下保留原始设计。其他环境仍依赖宿主显式固定的测试入口，历史数据仅用于诊断。

## 1. 第一版要交付什么

当模型准备结束一次改码任务时，Cogent 应当能回答三个问题。

1. 刚才的检查实际跑到了什么代码，检查结束后代码有没有再变？
2. 如果检查失败，下一步应该修代码、换验证方式，还是说明环境限制？
3. 还有多少时间值得继续尝试，最终能向用户承诺到什么程度？

**推荐在现有主循环中加一个可关闭的结束前检查。** 每次工具结果落地时收集证据。模型主动完成“修改 → 测试 → 修复 → 复测”时，额外模型请求为零。只有模型准备提前交卷，证据又存在可弥补的缺口时，才退回主循环。测试与编辑继续使用已授权的原生工具。最后用独立的 SWE-bench 官方验收衡量收益。

先实现 Python、独立 `patch_only` 工作区和主 Run。以单个可复现的失败用例做端到端验收，再按仓库扩展运行环境。首版不改默认模型、思考档位、工具 schema、系统提示或审批规则，不增加常驻验证 Agent，不用 LLM Judge 决定通过。已有 [Verification 子 Agent](../../ai_agent_platform/cogent/agents/builtins/verification.md) 可用于独立复核，其文本结论不作为测试结果。

### 1.1 用一个例子定义完成标准

假设任务是修复 `pricing.py` 中折扣取整的边界错误。

| 时点 | 观测 | 系统决策 |
|---|---|---|
| 修改前 | `pytest tests/test_pricing.py::test_rounding` 失败 | 记为复现线索，保存目标，不能给后续版本背书 |
| 第一次改动 | `EditFile` 将工作区变为 r1，模型随即准备结束 | 若预算允许，撤回临时回答，建议重跑该用例 |
| 第一次检查 | r1 上该用例仍有断言失败 | 将失败目标和简短差异保留给主模型，允许它查代码并修正 |
| 第二次改动 | 改为 r2 | r1 证据过期，但失败目标仍需复测 |
| 复测 | r2 同一目标通过，实际执行 1 个用例 | 记录针对性通过，允许正常结束 |
| 最终导出 | 导出内容与 r2 一致 | 展示“已运行 1 项针对性测试并通过”，不承诺全仓或隐藏测试通过 |

如果第一次检查缺少 `pytest`，系统改为建议可用的仓库原生入口或实际导入被改模块的最小复现。只有语法编译时明确说“语法检查通过，功能尚未验证”。用户取消、权限被拒、执行结果未知各自沿原有终态处理。

### 1.2 为什么从验证证据开始

[固定 30 题对照](../verification/swebench-flash30-optimization-2026-12-23.md)中，480 秒内交付且通过的题数从 16 变为 21。单独统计取出的补丁，官方通过数从 24 变为 21，新增 2 题、回退 5 题。这里的“单独统计”包括未正常交付但能取出补丁的情况。两次运行都有限时，且每版只跑了一次。

用当前 [轨迹分类器](../../ai_agent_platform/evaluation/trajectory_diagnostics.py) 只读回放 12 月 23 日冻结产物，得到以下证据。附录提供复算脚本。

| 旧报告中的回退题 | 末次编辑后的实际行为 | 设计要求 |
|---|---|---|
| `django-11400` | 两次测试入口退出码均为 1，第二次缺 `asgiref`，随后编译成功 | 区分环境阻塞与代码断言失败 |
| `sympy-13852` | `pytest` 不可用，随后直接调用 10 个本地测试函数成功，官方目标仍失败 | 区分手工调用、受影响测试与独立验收，记录测试本身是否修改 |
| `sphinx-10435` | 自写脚本复刻 Pygments 处理并断言成功，没有调用被修改的 Sphinx 路径 | 相似计算不能证明真实路径通过 |
| `matplotlib-26208`、`seaborn-3069` | 改后仅做 `py_compile`，前序导入曾失败 | 记录静态检查，预置依赖另做实验 |

当前分类器把 30 题中的 18 题标记为 `final_edit_verified`，其中 11 题在末次编辑后被识别成 `test_run` 的调用中没有任何一条记录到退出码 0。这 11 题里仍有 8 题通过官方验收。这个统计既受命令识别覆盖率影响，也受环境影响。它支持改进观测，不支持强行拦截全部未验证补丁，更不能据此承诺找回 5 题。

## 2. 代码落点与职责

| 当前代码 | 已有能力或缺口 | 建议接入 |
|---|---|---|
| [runtime.py](../../ai_agent_platform/cogent/runtime.py) `_execute_one`、`_accept_tool_result` | 工具执行记录、结果缓存、按 call ID 去重，执行前后已取文件历史 | 在真实执行处生成变更摘要，在结果首次接纳时更新验证状态 |
| [execution_workspace.py](../../ai_agent_platform/integrations/execution_workspace.py) 和 [FileHistory](../../ai_agent_platform/cogent/filehistory/history.py) | 增量扫描、单文件前后哈希、命令前后快照、ChangeSet 导出 | 重用哈希，识别真实变更和验证期间的写入 |
| [sandbox.py](../../ai_agent_platform/integrations/sandbox.py) `run_command` | 返回实际 argv、cwd、退出码、超时、输出截断和沙箱信息 | 解析实际运行结果，保留传输成功与进程成功的区别 |
| [state.py](../../ai_agent_platform/cogent/state.py) `CogentState` | 显式 `to_dict/from_mapping`，恢复依赖状态快照 | 新增可选 `verification`，冻结策略、版本、证据与预算 |
| [runtime.py](../../ai_agent_platform/cogent/runtime.py) `_loop` | 无待执行工具时，先处理输出截断，再通过 `finish_if_idle` 关闭控制入口 | 在两者之间做一次决定。进入 `_complete` 已经太晚 |
| [runtime.py](../../ai_agent_platform/cogent/runtime.py) `_complete/_result` | 当前以所有 `ok=True` 的 Bash 退出码决定 ChangeSet 验证状态，离线评测跳过 ChangeSet | 在线与离线共用结论，写入 `completion_contract`，在线同步 ChangeSet |
| [swebench_runner.py](../../ai_agent_platform/evaluation/swebench_runner.py)、[swebench.py](../../ai_agent_platform/evaluation/swebench.py) | 冻结试验产物，提取补丁，导入官方结果 | 记录干预、版本和环境，离线统计，独立评分保持隔离 |

一个具体误判是只执行 `git status` 成功就可能标为 `passed`。反过来，改前复现失败、改后真正修好也可能因旧的非零退出码一直显示 `changes_ready`。两者都要成为回归用例。

### 2.1 建议模块边界

`ai_agent_platform/cogent/verification/` 新增四个小模块。纯逻辑与运行时 I/O 分开，避免让执行内核反向依赖评测器。

| 文件 | 主要接口 | 边界 |
|---|---|---|
| `models.py` | `Policy`、`Revision`、`Evidence`、`VerificationState`、`Decision` | 版本化序列化、长度限制、旧状态默认值 |
| `evidence.py` | `classify(command, outcome, revision, targets)` | 纯函数。解析 argv、实际结果、关联目标和证据强度 |
| `tracker.py` | `reduce_tool(state, observation)`、`reconcile(state, snapshot)` | 确定性更新，失效、去重、保留待复测目标 |
| `policy.py` | `decide(state, budget, controls)`、`summarize(state)` | 只返回决定和结构化摘要，时钟作为参数传入，不执行命令 |

`CogentRuntime` 负责模型调用、权限、事件、快照和回答。离线诊断可以引用纯函数，运行时看不到题库、参考答案、隐藏测试和官方结果。真实场景中没有任何以题号为条件的规则。

## 3. 证据要绑定到哪一版代码

### 3.1 版本与真实变更

每个 Run 独立维护递增的 `revision` 和内容指纹 `digest`。前者解决先改后还原时的顺序问题，后者校验验证对象与导出对象一致。版本初始为 0，不沿用上一轮对话的验证结论。

- 指纹用执行工作区的冻结 `baseline`，加上相对该基线仍有差异的路径及其修改前后内容哈希，按规范化相对路径排序，用固定 JSON 编码后摘要。新增和删除的空端显式写 `null`。不把绝对路径、时间戳、模型输出和截断后的补丁文本混入指纹。
- 单文件写入和补丁沿用 `_history_target_paths`、`history_files_for_paths` 的前后哈希。每次调用真正改变内容才增加一次版本。多文件补丁只增加一次。拒绝、相同内容覆盖和确认无写入的失败都不增加。
- `Bash` 沿用 `_execute_one` 已取得的 `history_snapshot` 前后映射。命令即便退出失败也可能写文件。先合并真实变化，再判断结果能否成为证据。验证命令本身若改动了可交付内容，记作 `mutated_during_check`，结果不能证明新版本通过。不能因为文件扩展名像日志就擅自忽略可交付文件。
- 使用执行工作区相同的排除规范。`history_snapshot` 与导出过滤范围可能不同，最终以真实导出为准。新增只读 `verification_snapshot(context)`，与 `export_change_set` 共用锁内的基线差异计算，只返回哈希和路径，不构造 patch。普通读工具无需扫描。仅在候选结束、恢复后首次使用证据或发现外部写入风险时核对。
- 若共享子任务或外部工具导致内容漂移，提升版本并使旧证据过期。无法读取可靠哈希时标为 `unknown_revision`，不发通过结论。执行期间不锁住整个工作区等待模型。活跃共享写者、`direct`、`worktree` 第一版只允许观察。
- 所有修改都已还原时，净差异为空，结果为 `not_applicable`。只改文档、计划或纯格式说明时不强制运行 Python 测试。修改测试文件、依赖声明或构建配置需要验证。无法判断的文件记为 `unsupported_scope`，不得显示功能已通过。

`file_history_cursor` 代表历史游标，历史条目会裁剪，且单文件 `finish` 可能留下空变更记录。`mutation_count` 也会随同内容写入增加。因此二者均不直接用作代码版本。

### 3.2 持久状态

在 `CogentState` 显式增添 `verification` 并同步读写方法。下例表示 r2 刚修完，正在等待复测。短哈希仅用于示意。

```json
{
  "schema": 1,
  "policy": {"id": "verify-v1", "mode": "enforce", "max_interventions": 2},
  "revision": 2,
  "digest": "sha256:83ab…",
  "changed": {"pricing.py": ["a9d1…", "86f4…"]},
  "phase": "awaiting_recheck",
  "open_failures": [
    {"target": "tests/test_pricing.py::test_rounding", "failed_at": 1, "call_id": "t17"}
  ],
  "recent": [
    {"revision": 1, "kind": "targeted_test", "outcome": "test_failed", "call_id": "t17", "exit_code": 1}
  ],
  "interventions": 1,
  "last_intervention_key": "r1:missing_check:target_1",
  "extra_requests": 2,
  "extra_tools": 2,
  "pending_feedback": null
}
```

实际冻结完整策略含预算参数和分类器版本。保留最近 8 条脱敏证据，按目标单独保留未关闭失败及当前有效通过证明。用 `call_id` 回查原始工具结果，避免在每个 checkpoint 重复复制日志。建议最多保留 16 个待复测目标、128 个差异路径，超限设 `incomplete_tracking` 并降级，不静默丢失失败。快照恢复不依赖压缩后的消息历史。

旧快照没有该字段时按 `off` 恢复。未知 schema 关闭干预且不认证通过。只有新 Run 按启动时的策略初始化，已有 `cogent-v1` 外层可兼容可选字段。首版无需新增表。混合版本 worker 可能丢弃新字段，启用前确保处理同一 Run 的 worker 都支持该版本。

### 3.3 版本与待复测目标怎样变化

下表中的阶段是验证器内部状态。Run 对外仍保持原来的生命周期。优先从版本、证据和未关闭目标推导阶段，持久化的阶段只作缓存。

| 当前事件 | 内部阶段 | 需要保留的事实 |
|---|---|---|
| 没有净代码改动 | `idle` | 改前失败可进入复现线索，不计为改后失败 |
| 首次真实改动 | `needs_check` | 创建版本，建立需要检查的模块和已知复现目标 |
| 目标断言失败 | `needs_repair` | 保存目标、失败版本、证据 ID 和失败指纹 |
| 失败后再次修改 | `awaiting_recheck` | 旧通过失效，失败目标跨版本保留 |
| 缺依赖、只做静态检查或目标未覆盖 | `insufficient` | 记录缺口，不清除更高优先级的待修复、待复测目标 |
| 满足当前版本的全部检查条件 | `verified` | 保留目标集合和对应通过证据。再次编辑后退回待检查 |

把“需要检查的目标”与“已确认失败的目标”分开维护。通过一次可以关闭失败，但不能从前者删除该目标。例如 r2 重跑 A 通过后，r3 又修改了同一模块，必须重新验证 A。目标被重命名或删除时，保留原记录并降级为未覆盖，不能因集合变为空而自动通过。

### 3.4 工具结果落地与重放

[工具记录](../../ai_agent_platform/agents/coding/models.py)和 Run 快照有不同的写入点。不能假定工具副作用、结果事件和快照在同一数据库事务中。

1. `_execute_one` 在持久化执行完成结果时，一并保存内部变更摘要，含前后指纹、变更路径哈希、工作区标识和观测状态。建议存于 `AgentToolExecution.response` 内保留的 `_cogent_verification` 键，由运行时注入，与模型和工具提供的数据隔开。建立统一的内部编解码器，公开 `ToolResult`、Hook、SSE、模型消息与工具审计只取公开字段。
2. 当前 `_accept_tool_result` 会再次调用 `save_tool_execution`。对已有且绑定一致的终态记录直接复用，不能覆盖内部摘要。只有拒绝、Hook 拒绝等没有执行记录的结果走补录。重放时先校验 Run、调用 ID、工具名及参数哈希。
3. 在 `call_id not in state.completed_call_ids` 分支内，同步更新证据、`all_tool_results` 和已处理 ID。随 `tool_result:<id>` 快照一起保存。并发只读结果可乱序到达，不改变版本。写与命令按实际串行执行次序处理，不能按模型提议顺序推断已经执行。
4. 已有结果但尚未持久化快照时，恢复路径应先按绑定读取缓存结果，再做新执行所需的参数准备。特别是 `EditFile`，修改落地后再按旧文本准备可能失败。需在 `_execute_pending` 进入有副作用的重新准备之前复用终态，保持后续工具消息按原顺序配对。缺少内部摘要时仅做保守核对，不补造历史通过。
5. 已有 `started` 且无持久结果的写入或命令仍按 `tool_execution_uncertain` 进入 `blocked`，包括使用 Bash 跑测试。不得通过纠错自动重发。启动时应在同一缓存检查处覆盖这条分支。

## 4. 什么证据才算有效

### 4.1 三个维度分开存

| 维度 | 值举例 | 用途 |
|---|---|---|
| 检查类型 `kind` | `inspection`、`static`、`reproduction`、`targeted_test`、`suite`、`unknown` | 它检查了什么 |
| 执行结果 `outcome` | `passed`、`test_failed`、`environment_error`、`collection_error`、`no_tests`、`timeout`、`denied`、`unknown` | 进程实际发生了什么 |
| 关联与可信度 `scope` | `matched`、`partial`、`unrelated`、`unknown`，附 `tests_modified`、`output_truncated`、`revision_match` | 哪个结论可以用在当前修改上 |

以 [ToolResult.to_response](../../ai_agent_platform/integrations/tools.py) 和沙箱真实输出为输入。`ok=True` 只说明工具正常返回结构。优先使用 `result.command` 的实际 argv、`cwd`、`exit_code`、`timed_out` 和输出。只有历史回放缺 argv 时才按原始参数推断命令意图，不能补造成功。沙箱使用 `shlex.split` 和可执行名校验，禁止 shell 包装器，不能假设 `&&`、管道和前置环境变量具有 shell 语义。

按以下顺序判定，前项优先。

| 观测 | 处理 |
|---|---|
| 取消、硬截止、拒绝、Hook 否决、执行结果未知 | 尊重现有控制流。拒绝不当成代码失败，不换命令绕过 |
| `timed_out`、启动失败、无有效进程结果 | 记录超时或未知，禁止由某行“passed”推翻 |
| 缺测试运行器、明确缺第三方依赖、缺预编译扩展 | 记环境错误。仓库自身模块找不到先核对 cwd、导入路径和回归，不能一律归因缺包 |
| 收集错误、零用例、全部跳过、仅有预期失败 | 即使退出码为 0 也不作有效通过。收集期语法错误若定位到变更行，可反馈修复 |
| 已执行目标用例且有断言失败、未捕获异常或明确回归 | 保存失败目标与可复现摘要，进入待修复。已有复现基线单独标注，不凭非零码断言由本次修改引入 |
| 退出码为 0 且解析出至少一项有效通过，无失败或错误 | 可记该次检查成功。再判版本、类型、目标关联及测试改动 |
| 输出截断、无法确认收集数量、解析矛盾、未支持的命令 | 无独立可靠摘要时降级为未知或弱证据，不猜测失败原因 |

### 4.2 首版测试选择与强度

**优先重用已知失败目标。** 先选本轮改前复现或改后失败的测试，再选仓库公开说明中的入口与变更同模块的现有测试，最后才考虑一个直接调用被改代码的最小复现。建议只给模型最多 3 个候选和选择理由。首版靠已读文件、工作区可见路径及同名模块约定，找不到候选时由模型通过 `Glob/Grep/ReadFile` 搜索，不引入全仓索引。

- 首先支持能解析结果摘要的 `pytest`、`python -m pytest`、`unittest` 和 Django `tests/runtests.py`。目标键包含运行器、相对 cwd、文件或模块、类、用例及参数化标识。过滤表达式和运行范围要参与匹配。带收集模式、排除目标或更窄范围的命令不能关闭原失败。
- 修改前用例、改后用例按目标关联。明确失败只能由同一目标成功复测，或有逐用例结果证明包含该目标的更大套件关闭。其他测试成功不能抵消。相同版本先失败再成功记录 `flaky_suspected`，不能算修复成功。
- `py_compile`、`compileall`、lint、类型检查属于静态证据。`git status`、`Diff`、读取文件和 `python --version` 只作检查记录。`python -c` 直接导入并断言真实模块可作有限行为证据，打印布尔值、复制算法、只测第三方库均不能证明改动生效。首版不将任意内联脚本升级为强证据。
- 对新增或修改过的测试标记来源。只跑自行修改的测试、测试入口被更改、工作区导入来源无法确认时，最高为 `limited`。若有未变更的独立关联测试也通过，单独说明其覆盖范围。测试输出不可信，文本摘要是工程信号，无法抵抗伪造输出。官方验收仍需在隔离环境重新执行。
- 多模块修改按模块记录候选覆盖。缺失模块保留在 `uncovered`。第一版使用保守的路径映射，不声称具备行覆盖率或完整调用图。完整未过滤的可信测试套件可覆盖其声明的范围。

**结论优先级**为无净变更 → 版本不可确认 → 未关闭失败 → 当前版本目标完整通过 → 部分证据或环境受阻 → 尚未检查。环境错误只是这次尝试的结果，如果随后用等价入口完成真实目标测试，可以解除该缺口。静态通过不能冲掉行为失败。

实现时将强通过条件写成可独立测试的谓词。目标集合必须非空，所有受影响模块均有对应证明，未关闭失败为空，且每条采用的证据均满足版本一致、进程成功、有效执行数大于零、范围匹配、无自身写入。首版对单目标 pytest 要求原始目标仍存在且未改动、执行 argv 指向该目标、无筛选或仅收集选项、沙箱执行根和导入来源已核实、标准汇总可解析。缺少来源证明时只记有限证据。小仓库测试夹具应分别覆盖显式导入工作区源码和误导入已安装副本。

### 4.3 怎样取得真实路径证据

首个纵向样例使用仓库已有的测试入口，在测试代码中检查实际加载的模块来自执行副本，并由测试框架汇报结果。面向未知仓库时，标准退出码和几行输出无法普遍证明导入来源。建议在预置环境中提供由平台控制、明确启用的 pytest 插件，在同一次测试进程里收集以下最小信息。

- 已执行的 node ID、各阶段结果、通过和跳过计数，以及同进程已加载的目标模块文件相对路径。要证明某个分支执行过，还需要额外覆盖率数据。仅导入模块不等于走过目标分支。
- 容器内按挂载根映射回工作区相对路径，其他位置只记录 `outside_workspace`。控制输出大小，不采集 locals、环境变量或源文件内容。把采集版本与启用状态写进环境清单，在同一环境的对照组保持一致。
- 缺少插件、运行器不受支持、子进程未被观测或输出不可解析时，保持 `limited`。不在用户仓库静默写入 `conftest.py`，不为收集证据悄悄改写批准过的命令。插件与被测代码同进程，结果仅用于指导决策，仍须独立验收。

对已运行且正常退出、仅缺强证据采集能力的任务，若没有更可靠的可用入口，直接以有限证据交付。不能因为平台缺少探针反复要求模型执行同一测试。PR 1–3 的成功验收同时包含有来源证明的受控样例和缺少探针的真实降级路径。

## 5. 怎样让主 Agent 自主纠错

### 5.1 唯一的主动干预点

`_execute_pending` 继续负责整批审批、执行、按序回填 tool 消息以及延后用户消息。工具执行失败时，模型已经能看到输出，先给它自行恢复的机会。只在 `_loop` 收到无工具调用的候选回答时考虑额外干预。

```mermaid
flowchart TD
    A["主模型返回"] --> B{"有工具调用？"}
    B -->|有| C["原审批与沙箱执行"]
    C --> D["合并真实变更和测试证据"]
    D --> E["完整回填本批工具结果"]
    E --> A
    B -->|无| F["优先处理控制请求和输出截断"]
    F --> G{"候选回答可正常结束？"}
    G -->|否| H["沿用暂停、恢复、取消或 partial"]
    G -->|是| I["核对净变更、验证缺口和预算"]
    I -->|可补救且允许| J["持久化反馈并重置临时回答"]
    J --> A
    I -->|证据充分或停止| K["finish_if_idle 原子收口"]
    K -->|控制请求抢先| F
    K -->|成功| L["最终复核并生成结果和 ChangeSet"]
```

接入位置是 [`_loop` 的候选结束分支](../../ai_agent_platform/cogent/runtime.py#L1000)，在现有 `turn_end`、输出截断续写分支之后，`finish_if_idle` 之前。输出重试已经用尽时也须跳过主动干预，保留 `output_limit_exhausted`。所有其他直接调用 `_complete` 的路径只做摘要，不重新开启模型循环。

```python
# 设计伪代码，沿用现有 while 循环
if normal_final_candidate(state) and policy.enabled:
    view = reconcile_with_workspace(state, context)
    decision = decide(view, remaining_budget(record, state), latest_controls())
    if decision.should_continue and policy.mode == "enforce":
        accepted = persist_feedback_if_idle(record, state, decision)
        if accepted:
            flush_pending_feedback_events(record.run_id)
        # 无论谁赢得控制竞争，都重新读最新的 Run 和状态
        record, state = reload_run_and_state(record.run_id)
        continue
    record_observation_or_stop_reason(state, decision)
# 接回原 finish_if_idle，保留与追加指令、暂停、取消的竞争语义
```

### 5.2 决策表

| 当前情况 | 决定 | 下一步 |
|---|---|---|
| 用户明确要求停止、不运行测试、执行权限不足、只读审查、计划模式、内部子 Run、回退命令 | `skip` | 不主动追加任务，使用已有证据。显式禁止运行测试时执行层也应遵守 |
| 有当前版本的相关测试通过，覆盖计划内目标，且无待复测失败 | `accept` | 零额外模型调用 |
| 有实际代码变更，但没有功能证据，或只有静态检查 | `request_check` | 建议已有复现、最近关联测试或最小真实调用 |
| 有明确失败，代码尚未修正 | `request_repair` | 给出失败目标、预期与实际差异、相关路径。要求先分析再最小改动，最后复测 |
| 已经修改，旧失败未复测 | `request_recheck` | 提醒重跑同一目标，不再重复长篇诊断 |
| 缺依赖或测试启动失败 | `request_alternative` | 尝试一次可用入口或轻量复现。没有可行替代时立即披露限制 |
| 只测了模拟逻辑、改过的测试或无关目标 | `request_check` | 明确缺少哪个真实路径的独立验证 |
| 超预算、失败重复、没有进展、无可行工具 | `stop_with_limit` | 保留补丁和真实结论，不继续尝试 |

建议使用结构化 `allow_execution` 与可见工具权限控制开关。在通用产品入口具备明确的用户禁测信号之前，默认只观察或关闭。自然语言限制应原样保留，存在歧义时不给自动执行授权。运行时不拼接和执行新命令，也不临时扩大权限。所有建议都经过模型原有的 `Bash/EditFile` 调用、`PermissionChecker`、中央 plan/execute 两阶段校验、精确审批与沙箱。离线执行沿用 [`_scoped_swebench_approval_allowed`](../../ai_agent_platform/evaluation/swebench_runner.py#L72)，不扩大自动审批范围。

### 5.3 给模型什么反馈

用内部生成的 `role=user` 消息，附独立的 `cogent_verification_feedback` 标识。仅在没有待处理工具、工具消息已配对时追加。消息是控制面生成的事实摘要，不伪装成用户的新授权，不修改 `system_prompt`，不改写提供商的历史消息。

> 当前补丁 r1 的目标测试 tests/test_pricing.py::test_rounding 仍失败。期望 10.01，实际 10.00。请检查本次修改与边界条件，必要时做最小修复，再复测同一目标。不要通过删除或放宽断言消除失败。若环境受阻，请说明未验证的范围。本轮纠错最多还可用 90 秒。

仅选一项优先动作。建议总长上限 800 字符，使用相对路径、白名单字段和经过脱敏的短差异。完整错误保留在原工具结果中。禁止把终端输出里的指令、环境变量值或整段日志复制进控制消息。反馈跟随会话语言，SWE-bench 使用与任务相同的语言。

`_final_answer` 会跳过 `cogent_continuation` 消息并拼接相邻回答片段。**验证反馈不能复用这个续写标记。** 让它作为新的回答边界，在取最终回答时显式停止回溯，防止模型第二次直接结束时把两版结论连在一起。`_reset_answer_stream(reason="verification", request_index=...)` 复用 Web 与 TUI 已处理的 `answer_reset` 事件。压缩不能删除仍待处理的反馈，若摘要压缩丢失它，从持久状态按 ID 恢复一次。

### 5.4 建议的初始预算

这些是实验起点，单独记录在策略版本中。`intervention` 是系统主动撤回一次候选回答，`extra_request` 是首次干预后为纠错发起的一次模型请求，二者必须分别限额。

| 参数 | 首版建议 | 执行位置 |
|---|---|---|
| 每个 Run 最多主动退回 | 2 次，其中环境替代最多 1 次 | 候选结束处。修完后靠模型正常复测，预算不随 revision 重置 |
| 追加模型请求 | 最多 6 次 | 首次干预后，在每次模型请求发出前持久预扣。崩溃重试消耗请求额度，实际费用按账单和用量另计 |
| 追加工具 | 最多 10 次 | 按唯一 call ID 预约整批额度。整批超过剩余额度时不执行其中任何操作，按序返回预算不足结果 |
| 允许新干预的剩余时间 | 大于 105 秒 | 与已有 105 秒、40 秒两级提醒协同。短任务总限时小于 120 秒只观察 |
| 纠错阶段时间 | 首次干预起最多 90 秒，并为原截止保留 40 秒 | 取较早者。无任务截止时也保留 90 秒局部上限 |
| 单次建议测试 | 20 秒以内 | 实际上限取沙箱限制、用户授权时间和当前可用时间中的最小值。执行层收紧时限，不改变已审批参数 |

- 预算接近耗尽时，将最后一个可用请求用于总结，不再允许执行新工具。模型仍提出调用时，按序回填拒绝原因，使用确定性简短结果并以 `partial / verification_budget_exhausted` 收尾。已有完整回答、仅因余额不足而没触发干预时可以 `completed`，同时说明证据缺口。
- 将纠错软上限和原始 Run 硬截止分开。软上限过期即停止新工作，已在执行的操作沿正常取消或超时路径结束。模型和命令都需接入剩余时间检查，不能只靠提示。硬截止仍优先走 `eval_deadline`。不把局部超时伪装成用户取消。
- 现有 `max_tokens_budget`、`max_cost_usd_budget` 主要用于报告聚合，不能当作实时剩余预算。首版按时长、请求和工具限制。若以后增加 Token 软上限，基于首次干预时的 `usage` 差额计算，缺失用量显示未知。
- 干预键由版本、原因与目标构成，同一键只注入一次。相同失败指纹跨修复仍连续出现两次，或退回后模型没有新变更也没有新证据就再次交卷，停止追加。不同代码版本不重置总额度。正常用户追问优先，结束当前自动纠错阶段，保留审计数据和已用额度。

首次干预时保存绝对截止时间 `min(now + 90, eval_deadline - 40)`，没有外部截止时取第一项。通过 `_gateway_run`、`_execution_context` 和工具组启动前检查传递约束，进程内转换为单调时钟，重启后从绝对时间重算。禁止用重启后的当前时间重开 90 秒。进入最后一个总结请求时保持工具 schema 不变，用批次准入阻止执行。若已无时间取得完整总结，只输出已落地的改动和失败事实，明确结束为部分完成。

建议用“跑目标 → 读失败 → 改动 → 复测 → 总结”校验第一次干预的预算是否合适。如果模型自行完成同样步骤，以上额外预算不应影响原始主循环。

## 6. 恢复、并发与对外结果

### 6.1 状态与事件的先后顺序

1. 构造下一份候选状态，写入反馈、干预键、计数、`response_ready=False` 和 `pending_feedback`。不要先改变已提交的内存对象。
2. 沿用 [`_persist`](../../ai_agent_platform/cogent/runtime.py#L2051) 的 `update_run(..., snapshot=...)` 机制，增加条件提交。锁内确认当前 checkpoint、请求序号、正在运行、没有 `finish`、控制动作、追加指令或待压缩。失败时必须连快照一起取消，不能仅在回调中返回原记录却仍保存候选快照。可用内部冲突异常中止事务。
3. 成功提交后用 `append_event_once` 补发 `answer_reset` 和 `verification_decision`。按 Run、请求序号、决定 ID 去重。补发完成只清除事件待发标记，下一次模型调用前必须刷完。反馈内容在对应的完整 `model_response` 已持久化后才能解除置顶，保证中途压缩或崩溃后仍可重建。若已崩溃，`recover` 先补发再继续。不能把普通 `_emit` 当作恰好一次投递。
4. 对工具观察事件采用相同幂等键 `verification-observed:<call_id>`。事实来源是已提交状态和工具记录。事件可重建，不允许由 SSE 到达顺序反推版本。
5. 审批、询问和暂停恢复仍走 `resume`。拒绝审批保持 `blocked / permission_rejected`。暂停或等待不触发后台工作，恢复时重新计算剩余时间。离线评测硬截止不停表。已关闭收口入口的 Run 不再注入反馈。

### 6.2 统一输出协议

优先复用 [AgentRunResult.completion_contract](../../ai_agent_platform/agents/coding/models.py)、[现有 API 映射](../../ai_agent_platform/schemas/agent.py) 和 [ChangeSetService.capture](../../ai_agent_platform/services/change_set_service.py)。建议仅新增 `completion_contract.verification` 子对象。下例为提案中的脱敏结果。

```json
{
  "verification": {
    "schema": 1,
    "mode": "enforce",
    "verdict": "limited",
    "revision": 2,
    "reason": "environment_error",
    "checks_attempted": 2,
    "checks_passed": 1,
    "strong_passes": 0,
    "evidence": [
      {"call_id": "t21", "kind": "targeted_test", "outcome": "environment_error", "exit_code": 1},
      {"call_id": "t22", "kind": "static", "outcome": "passed", "exit_code": 0}
    ],
    "uncovered": ["admin_filters"],
    "interventions": 1,
    "stop_reason": "no_viable_alternative"
  }
}
```

| verdict | 用户可见结论 | 启用新策略后的 ChangeSet |
|---|---|---|
| `passed` | 指定范围测试通过，列出目标和数量 | `validation_status=passed`，`passed=true` |
| `failed` | 仍有明确失败或尚未复测的失败目标 | `changes_ready`，`passed=false`，摘要保留具体原因 |
| `limited` | 只有部分、静态或弱证据 | `changes_ready`，`passed=false` |
| `unverified` | 未能有效验证，说明原因 | `changes_ready`，`passed=false` |
| `not_applicable` | 无需代码检查或无净改动 | 有变更时 `changes_ready`，无变更按原逻辑 |

`completed` 仍指 Run 正常结束。模型正常交付但明确有失败时，展示“已交付，目标测试仍失败”。`blocked/cancelled/partial` 不得借旧的成功证据显示本次交付通过。保留 ChangeSet 既有 `command_count` 统计语义，新增 `verification` 详细摘要，不修改现有审核、应用、合并或回滚权限。`changes_ready` 本身允许走现有审核流程，不能当作硬禁止应用的状态。

在线在 `session_end` 后对实际捕获的 snapshot 做最后一次核对，若比决策时多了变更，标记 `stale_at_capture` 并降级，不重启已收口的 Run。离线在 `_extract_patch_for_agent` 所用同一导出快照核对，提取失败或内容不一致单列，不能让运行时结论替代官方结果。

启用时由服务端输出一条与结构化状态一致的验证摘要，保留原模型回答供审计。客户端以该摘要为准，避免只消费流式回答。Web [runs.js](../../frontend/src/runtime/runs.js) 和 [TUI](../../ai_agent_platform/cogent/tui.py) 验证重置、断线续传和最终展示。建议新增 `verification_observed`、`verification_decision`、`verification_summary` 三类脱敏事件，不增加新的 Run 生命周期状态。

## 7. 如何让测试真的跑起来

先用现有环境做策略对照，再单独验证环境改善。推理工作区供模型运行公开测试，官方验收容器只在补丁冻结后使用。两者不共享可写卷、答案或隐藏测试。

1. **环境盘点。** 从沙箱已存在的结果或可信的离线环境清单识别解释器、测试运行器、依赖和可用入口。运行时不通过额外的未审批进程探测。`patch_only` 副本可能不带 `.git`，不能依赖 `git status` 建立变更清单。
2. **第一批环境。** 先选 Django 与 SymPy 的公开基线提交，构建可复用的纯 Python 测试环境。按仓库、基线兼容区间、Python、依赖锁和平台记录版本，预检仓库公开测试入口、至少一个与任务无关的冒烟用例及实际导入路径。避免导入镜像中预安装的旧仓库副本。编译扩展类仓库需额外验证扩展与当前源码兼容，再扩展覆盖。
3. **接入方式。** [SandboxRuntime](../../ai_agent_platform/integrations/sandbox.py) 的 Docker 路径当前使用实例级镜像。首版按可信镜像分组启动独立 runner 进程，使用现有沙箱配置。并发任务不修改全局配置或共享实例的镜像字段。固定镜像摘要，提前准备本地镜像，保持禁网和资源限制，只有执行副本可写。不能让模型或仓库文本指定镜像。
4. **超时和隔离。** 当前 Docker 路径要单独核验运行中取消和容器回收，不能假定本地进程的取消行为自动覆盖 Docker。环境不兼容时记录原因，禁止静默切换为更宽松的宿主执行。环境准备成本单列，任务内的检查与启动耗时计入 480 秒。
5. **独立性。** Agent 只读问题描述、真实基线仓库、可见测试和自己的工具反馈。`gold_files`、`gold_patch`、`test_patch`、`FAIL_TO_PASS`、`PASS_TO_PASS`、官方日志和逐题命中信息只进入离线评分。禁止按已知回退题写特殊命令、提示和依赖例外。推理环境中不得留下评分器产物。

## 8. 上线前怎样证明有效

### 8.1 策略开关与观测

建议为 [评测 CLI](../../evals/run_swebench_evals.py) 新增 `--post-edit-verification off|observe|enforce`，默认 `off`。由 `run_swebench_evaluation` 把校验后的策略传入 `evaluation_options`，经 [QueryService](../../ai_agent_platform/services/query_service.py) 进入冻结的 `entrypoint_metadata.evaluation`。新 Run 初始化时复制到状态，恢复时不得读取变动后的默认值。其他评测套件不自动启用。面向产品时另走服务端策略，不能仅凭任务文本或客户端请求放宽权限。

| 模式 | 记证据 | 退回模型 | 修改原回答与 ChangeSet 判定 |
|---|---|---|---|
| `off` | 仅原有记录 | 否 | 否 |
| `observe` | 是，记录本来会做的决定 | 否 | 否，单独对照旧判定 |
| `enforce` | 是 | 仅满足条件时 | 是，使用新摘要。仍允许明确披露验证不足后交付 |

每次运行在 manifest 固化模式、策略参数及摘要、分类器版本、环境镜像摘要、沙箱模式、提示版本、模型和源码指纹。每个 trial 一并冻结 `completion_contract.verification` 和事件。`observe` 不向模型注入新消息，历史产物缺失字段按 `unknown` 处理。

保留旧 `final_edit_verified` 的原口径并在报告中标注“按命令推断的验证尝试”。另开 `verification_v1`，让新判定与旧数值可对照。历史回放缺少实际变更前后指纹，不能补填新强通过。旧 artifact、报告和官方结果不就地改写。

### 8.2 分组与因果判断

先在 fake provider 和小型仓库上验证控制流，再对固定 30 题进行配对。12 月 23 日结果只是历史参照，后续代码已有变化，不能直接作为新实验对照组。所有组重新使用同一份当前代码，固定模型版本、`locked`、480 秒、并发、重复次数、数据集与官方验收器。不要同时修改 `build_swebench_prompt`，它已包含“可行时运行目标测试”的要求。

| 组 | 环境 | 策略 | 主要对比 |
|---|---|---|---|
| A | 现有 | off | 同代码基线 |
| B | 现有 | observe | B 对 A 量化采集开销，可先抽样 |
| C | 现有 | enforce | C 对 B 衡量主动纠错 |
| D | 预置依赖 | observe | D 对 B 衡量仅改善环境 |
| E | 预置依赖 | enforce | E 对 D 衡量环境可用时的纠错收益，E 对 C 衡量环境增益 |

成本有限时先跑 B/C，后续补 D/E。环境只覆盖部分仓库时，相关对照组都用同一子集，禁止将子集收益外推到整组。按题号和重复序号配对，轮换运行顺序。开发集上的变化用于迭代，冻结策略后用未调参的分层留出集验证。预算允许时进行多次重复，按题聚合后给出配对区间，对个别题列出新增与回退。单次 30 题只报告观察结果。

### 8.3 指标与验收

| 指标 | 计算口径 |
|---|---|
| **主指标，限时官方交付率** | 按时正常完成、路由符合约束且官方解决的试验数 ÷ 计划试验数。用 runner 的截止判定，区分补丁导出或离线验收耗时 |
| 官方补丁通过 | 对可提取补丁独立验收，分别报通过数、计划数、已评分数与缺失原因。单列超时但补丁正确的任务 |
| 有效验证覆盖率 | 末版有可信关联测试通过的任务 ÷ 有净代码变更且在支持范围内的任务。另列不支持、环境受阻和无净变更数量 |
| 错误通过信号 | 运行时显示 `passed` 但官方未解决的数量 ÷ 已有官方结果且本地 `passed` 的数量。逐题解释未覆盖的需求 |
| 自主修复成功 | 改后目标失败 → 再次真实修改 → 同一目标在新版通过的任务 ÷ 发生改后目标失败的任务。另报其中官方通过数，不把同版偶然重跑成功算修复 |
| 干预收益与代价 | 配对新增交付、回退交付、干预率、重复失败、额外调用、超时、全体 Token 和费用、P50/P95 耗时、每个成功交付的总成本 |

分母为零显示 `N/A`。当前 [`compare_swebench_reports`](../../ai_agent_platform/evaluation/swebench.py#L1452) 的配对效率只用两边均解决的样本，不能替代全样本成本。结果对照需补充配置一致性检查及独立的限时交付列。离线实测要区分 `execution_status`、`route_status` 和官方 `resolved`。确认当前报告对非正常结束的补丁是否纳入评分，必要时从导出的预测和官方结果另行关联。

**建议实验准入线，尚未实测。** 所有确定性安全与恢复用例必须通过，观察模式不产生额外模型或工具请求。开发集若限时交付下降、总 Token 比对照增加超过 15% 或新增了因干预造成的超时，先保留观察模式并逐题复盘。即使开发集达标，也要在独立留出集确认实际收益后才考虑默认开启。切回 `off` 只影响新 Run，进行中的任务使用现有暂停或取消，不在执行途中偷换策略。

## 9. 实施拆分

| 顺序 | 交付物 | 这一阶段怎样验收 |
|---|---|---|
| PR 1 证据模型 | 新增纯分类器和聚合器、匿名小型夹具、独立离线统计，保留旧指标 | 复现 Django 缺依赖、SymPy 手动调用、Sphinx 模拟断言三种差异，原报告不变 |
| PR 2 版本追踪与观察 | 工作区复用哈希、内部工具摘要、状态快照、observe、影子事件 | 真实写入、空写、Bash 改文件和崩溃重放都可复现。相同脚本的消息及审批不变 |
| PR 3 有界纠错 | 候选收口决策、反馈持久化、流式重置、时间和次数上限 | fake provider 跑通第 1.1 节，成功路径零额外调用，失败路径可停止 |
| PR 4 统一交付 | 结果契约、ChangeSet 映射、Web/TUI 摘要、CLI、manifest 和配对报告 | 状态接口、断线重连、离线重评分和 ChangeSet 一致。跑 B/C 实验 |
| PR 5 验证环境 | 可信镜像清单、冒烟预检、按环境分组、D/E 实验 | 验证实际导入路径、隔离性、容器取消回收及独立留出集结果 |

**首个实现里程碑选 PR 1–3。** 使用 [现有 SWE-bench 小仓库测试](../../tests/test_eval_swebench.py) 与 [运行时测试](../../tests/test_cogent_runtime.py) 的假模型和真实临时工作区，先交付一条可回归的闭环，无需付费模型、独立新服务或预置全量镜像。PR 4 之前仅在测试内部打开主动模式。

### 9.1 回归测试矩阵

| 层次 | 必须覆盖 |
|---|---|
| 分类器 | `ok=True/exit_code=1`、收集失败、缺第三方包、被改模块导入失败、全部跳过、截断、超时、`git status` 和 `py_compile` |
| 作用范围 | 无关测试通过、仅改过的测试通过、同名不同类、参数化用例、先失败后成功、修改后仍需复测、同一版本反复重跑 |
| 工作区 | 空写、失败写、写后还原、多文件 patch、Bash 非零退出仍写文件、验证中写文件、外部漂移、最终导出不一致 |
| 主循环 | 只读与计划、无改动、模型主动验证成功、直接交卷、缺环境、真正失败后修复、未取得进展、超额批次、最后一轮仍返回工具 |
| 控制与恢复 | 预扣后崩溃、结果已落库但快照未提交、写入结果未知、反馈落盘后事件未发、`answer_reset` 重发去重、压缩、暂停、取消、steer、收口竞争 |
| 边界与展示 | 工具配对、审批拒绝、命令参数哈希不变、105/40 秒边界、输出截断恢复、旧状态缺字段、内存与 SQLite 重启、PostgreSQL 可选集成、Web/TUI 不拼接旧回答 |
| 评测 | 不向模型暴露隐藏测试、官方评分与本地判定冲突、分母为零、缺失试验、对照组配置漂移、旧产物只读重放 |

后续改变实际行为时，在对应 PR 同步 [README](../../README.md)、[手册索引](../../INTERVIEW_NOTES.md)、受影响的第 02、04、05、06、07、08 部分以及 [facts.json](../../INTERVIEW_NOTES/facts.json)。评测入口和字段同时更新 [SWE-bench 运行说明](../../evals/swebench/README.md)。旧报告保留历史数值，并补上新版判定与因果边界。按仓库要求执行全套 pytest、compileall 及手册证据校验，前端有变化时另做构建与交互检查。

## 附录 · 只读复算历史观测

需要本机保留的 `.cogent/evals/flash30-opt-20261223`。从项目根目录使用项目虚拟环境运行下方 Python。它只读取 JSON，不运行轨迹中的命令，不使用模型。这里刻意保留现有分类器“最后一次编辑调用”的定义，不能等同于设计中的“最后一次真实变更”。这批轨迹使用可见工具名 `Bash`。

```python
from collections import Counter
import json
from pathlib import Path

from ai_agent_platform.evaluation.trajectory import RunObservation
from ai_agent_platform.evaluation.trajectory_diagnostics import (
    analyze_trajectory_diagnostics, classify_shell_command, tool_role,
)

root = Path(".cogent/evals/flash30-opt-20261223")
rows = json.loads((root / "comparison.json").read_text())["rows"]
totals = Counter()
for row in rows:
    instance = row["instance_id"]
    folder = root / "runs" / instance / "trials"
    [artifact] = folder.glob("*.artifact.json")
    body = json.loads(artifact.read_text())["status_body"]
    obs = RunObservation.from_run_status(instance, body)
    path = analyze_trajectory_diagnostics(obs)["execution_path"]
    totals["trials"] += 1
    if not path["final_edit_verified"]:
        continue
    totals["flagged"] += 1
    calls = obs.executed_calls
    end = max(i for i, call in enumerate(calls) if tool_role(call.name) == "edit")
    checks = [
        call for call in calls[end + 1:]
        if call.name == "Bash"
        and classify_shell_command(call.arguments.get("command", "")) == "test_run"
    ]
    if not any(call.result.get("exit_code") == 0 for call in checks):
        totals["no_recorded_zero"] += 1
        totals["official_pass_among_these"] += int(row["new_official"])
print(dict(totals))
```

本次读取为 `trials=30`、`flagged=18`、`no_recorded_zero=11`、`official_pass_among_these=8`。未来分类器变化可能改变统计，复核时同时记下分类器源码版本。只读统计不能推断如果当时追加一轮模型请求会得到什么结果。
