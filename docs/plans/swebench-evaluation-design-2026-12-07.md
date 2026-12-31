# Cogent SWE-bench 三维度评测体系设计方案

日期：2026-12-07（Asia/Hong_Kong）

定位：在 Cogent 既有 P0–P4 评测体系（`ExperimentManifest → TrialArtifact → GradeReport → ComparisonReport`）基础上，新增面向真实仓库代码修复的 **SWE-bench 评测子系统**，并系统完善 **结果评测、轨迹评测、性能评测** 三大维度的指标口径、数据采集、验收机制与实验对比规范。

关联文档：
- [Agent 评测设计入口](../../evals/DESIGN.md)
- [P0–P4 分步优化方案](agent-evaluation-optimization-2026-11-10.md)
- [GitHub Agent 评测调研](../research/agent-evaluation-github-2026-11-10.md)
- [SWE-bench 运行与验收指南](../../evals/swebench/README.md)

---

## 1. 背景与目标

Cogent 现有评测体系已具备以下基础：
- **L0 / L1（`cogent_trajectory_v4`）**：确定性行为与证据回归，检查工具生命周期、审批暂停、引用证据和故障注入进展；不提供完整代码任务正确性 oracle。
- **P3（`cogent_tasks_v1`）**：30 条人工构造任务（20 dev / 10 holdout），代码题采用受限纯函数 AST 解释器，**不能**替代真实 Git 仓库、多文件依赖和完整 `pytest` 套件的工程验收。
- **P4（`paired_tasks_v1`）**：任务重复统计（`pass@k` / `pass^k`）、配对任务聚类 bootstrap 区间、单变量实验控制门禁。

但在引入 **SWE-bench** 真实软件工程基准时，存在三处关键能力缺口：

| 维度 | 现状缺口 | 本次完善目标 |
| --- | --- | --- |
| **结果评测** | 无真实 Git 仓库补丁提取、无 SWE-bench 实例协议与 `predictions.jsonl`、无双模式独立测试验收（官方 Docker harness + 本地隔离 `Git+pytest`） | 建立两阶段解耦架构、7 级结果漏斗、标准化失败分桶、防作弊测试收集/ID/状态校验、Patch 范围与定位诊断 |
| **轨迹评测** | 仅有工具生命周期计数、简单约束与 `invalid_action_rate`；缺少工具角色选择、参数合法性与定位准确度、SWE 阶段路径分析 | 建立 **工具选择 + 参数有效性/定位 + 执行路径状态机** 三层确定性诊断体系，复用于 SWE-bench 与应用内 Eval |
| **性能评测** | `model_attempts` 丢失分项 Token 与 TTFT/单次延迟；无工具分段耗时；真实模型无版本化价表导致 Cost 全为 `null` | 补齐分项 Token（含 Cache 命中与推理 Token）、分段 Latency（E2E/TTFT/LLM/Tool/Overhead/Verifier）、版本化价表 + 账单覆盖的诚实 Cost 口径 |

---

## 2. 总体架构与数据流

遵循项目调研确立的两阶段解耦原则（R02 `mini-swe-agent` / R03 `OpenHands` / R04 `SWE-bench` / R05 `Harbor`）：**推理执行与独立验收严格分离，原始执行产物不可变，评分器可离线追加重评。**

```mermaid
flowchart LR
    DS[SWE-bench Dataset<br/>JSON / JSONL / Offline Samples] --> M[ExperimentManifest<br/>dataset_hash / model / budget / price_table]
    M --> W1[隔离 Trial Git Repo<br/>checkout base_commit]
    W1 --> QS[QueryService / CogentRuntime<br/>真实工具循环 + Attempt/Tool 埋点]
    QS --> P[git diff 提取 model_patch<br/>导出 predictions.jsonl]
    QS --> TA[TrialArtifact<br/>不可变 · 脱敏 · 内容寻址]
    P --> V1[Mode A: 官方 swebench Docker Harness<br/>导出预测 & 导入官方报告]
    P --> V2[Mode B: 本地隔离 Git+pytest Verifier<br/>独立 checkout + test_patch + JUnit XML]
    V1 --> G[3D Grader<br/>结果 · 轨迹 · 性能]
    V2 --> G
    TA --> G
    PT[版本化价表 / 账单覆盖<br/>price_table.json] --> G
    G --> GR[GradeReport & SWEBenchReport<br/>JSON + Markdown]
    GR --> CMP[Paired Comparison<br/>任务级配对 + 仅成功对效率对比]
```

### 2.1 两阶段与双模式验收设计

1. **Stage 1 — 推理与证据冻结（Inference）**：
   - 每个实例（及每次 repetition）创建独立的 Git 检出目录并切换到 `base_commit`，避免跨题污染。
   - 仅向 Agent 暴露仓库工作区与 `problem_statement`（可选 `hints_text`），**严禁**将 `patch`（gold patch）、`test_patch`、`FAIL_TO_PASS` 或 `PASS_TO_PASS` 注入工作区或 Prompt。
   - 经过现有 `QueryService` / `CogentRuntime` 路径执行，确保测的是生产真实 Agent 内核而不是旁路脚本。
   - 执行结束后，基于 `base_commit` 提取标准 unified diff 作为 `model_patch`（自动纳入新建源码文件，排除 `.cogent/` 等运行时目录），生成标准 SWE-bench `predictions.jsonl`（每行 `{"instance_id", "model_name_or_path", "model_patch"}`）并冻结 `TrialArtifact`。

2. **Stage 2 — 独立验收（Verification — 双模式）**：
   - **Mode A：`official_swebench`（官方 Docker Harness 桥接）**
     - 导出标准 `predictions.jsonl` 并输出可直接执行的官方 `python -m swebench.harness.run_evaluation` 命令契约（记录 `dataset_name`、`split`、`run_id`、`max_workers`）。
     - 支持通过 `--official-report` 导入官方 harness 生成的汇总报告或逐实例 `report.json`（兼容 SWE-bench v2/v3 报告格式），与冻结的 `TrialArtifact` 关联计算完整的三维度指标。
   - **Mode B：`local_pytest`（内置本地隔离 Git + pytest Verifier）**
     - 在**全新独立临时目录**重新检出 `base_commit`，绝不复用 Agent 的运行目录。
     - 按序执行：检查补丁非空 → `git apply --check` / `git apply` 应用 `model_patch` → 检测 Agent 是否篡改了 `test_patch` 覆盖的测试文件（记录 `test_files_modified` / `test_tampered` 并在验证前重置这些测试路径） → 应用可信 `test_patch` → 运行隔离 `pytest -vv --tb=short --junitxml=<report.xml>`。
     - 解析 JUnit XML 与 pytest 输出，逐一核验每个 `FAIL_TO_PASS` 与 `PASS_TO_PASS` 测试 ID 的收集状态与执行结论，**严禁**仅凭进程 exit code 判定成功。

---

## 3. 维度一：结果评测（Outcome Evaluation）

回答核心问题：**任务是否完成？生成的代码补丁是否正确且无回归？如果失败，卡在哪个环节？**

### 3.1 7 级结果漏斗（Resolution Funnel）

不把复杂失败压成一个黑盒布尔值，逐级记录状态：

| 层级 | 字段 | 含义 | 失败归因桶 |
| --- | --- | --- | --- |
| L1 | `execution_completed` | Agent 是否正常结束且路由匹配（非超时/取消/异常/route_mismatch） | `agent_timeout` / `agent_runtime_error` / `route_mismatch` |
| L2 | `patch_non_empty` | `model_patch` 是否包含实质代码改动 | `empty_patch` |
| L3 | `patch_applied` | `model_patch` 能否在干净 `base_commit` 上无冲突 `git apply` | `patch_apply_failed` |
| L4 | `test_patch_applied` | 可信 `test_patch` 能否干净应用（并检查 `test_tampered`） | `verifier_infra_error` |
| L5 | `tests_collected` | 必需的 `FAIL_TO_PASS` 与 `PASS_TO_PASS` 测试 ID 是否全部被真实收集与执行 | `test_collection_incomplete` / `syntax_or_import_error` |
| L6 | `fail_to_pass.all_passed` | 目标缺陷测试是否全部 `passed`（非 failed/error/skipped/missing） | `fail_to_pass_failed` |
| L7 | `pass_to_pass.all_passed` | 既有回归测试是否全部 `passed`（零回归） | `pass_to_pass_regression` |

**最终判定口径**：
- `resolved`（对应平台 `task_success`）：**当且仅当** L1–L7 全部通过，且验证状态为 `measured` 时为 `True`；任一代码/测试阶段失败为 `False`；若尚未验证（`verifier=none`）或验收基础设施故障（如容器/环境不可用）则为 `None`（`measurement_status="unscored"` 或 `"error"`），绝不伪造 `True` 或静默丢弃。
- **防作弊不变量**：
  - 0 测试收集、全 skip、部分测试缺失均判失败。
  - Agent 在自身工作区运行的测试结果仅作为轨迹证据，**永不**作为最终 `resolved` 依据。
  - 若 `model_patch` 修改了 `test_patch` 涉及的测试文件，验收时先将该文件重置回 `base_commit` 再应用可信 `test_patch`，并在报告中标记 `test_tampered=True`。

### 3.2 补丁质量与代码定位诊断

- **补丁统计（`patch_stats`）**：`files_changed`、`lines_added`、`lines_deleted`、`hunks`、`touched_files`、`test_files_modified`。
- **Gold Patch 文件对齐诊断**（仅作定位诊断，不强制与 gold patch 文本一致）：
  - `edit_file_localization_recall` = `|touched_files ∩ gold_files| / |gold_files|`
  - `edit_file_localization_precision` = `|touched_files ∩ gold_files| / |touched_files|`
  - `edit_file_localization_f1`、`exact_file_match`

### 3.3 套件级结果指标与分母纪律

延续 P4 严苛分母纪律，能力率、保守交付率与覆盖率永远并列呈现：
- `resolved_rate` = `resolved_trials / scored_trials`（SWE-bench 标准解决率）
- `delivery_resolved_rate` = `resolved_trials / planned_trials`（保守端到端交付率，含超时/未验证/错误）
- `scoring_coverage` = `scored_trials / planned_trials`
- `patch_generation_rate`、`patch_apply_rate`、`fail_to_pass_rate`、`pass_to_pass_preservation_rate`、`regression_rate`、`empty_patch_rate`
- `failure_buckets`：各失败原因计数与占比分布
- 多重复统计：按 `instance_id` 聚合 `mean_instance_resolved_rate`、`pass@k`、`pass^k` 与 `k_eligible_instances`。

---

## 4. 维度二：轨迹评测（Trajectory Evaluation）

回答核心问题：**Agent 是否选对了工具？传对了参数？走了合理高效的排障修复路径？**

保留既有 P1 工具生命周期账本（`proposed` / `accepted` / `executed` / `succeeded` / `failed` / `suppressed` / `denied` / `pending_approval`），在其上新增三层确定性诊断模块（`ai_agent_platform/evaluation/trajectory_diagnostics.py`）：

### 4.1 工具选择评测（Tool Selection）

1. **工具语义角色分类**：
   - `locate`：`Glob` / `Grep` / `repo.find_files` / `repo.search_code`
   - `read`：`ReadFile` / `repo.read_file`
   - `edit`：`EditFile` / `WriteFile` / `sandbox.apply_patch` / `sandbox.write_file`
   - `verify`：`Bash` / `sandbox.run_command`（进一步细分命令意图：`test_run`、`git_inspect`、`shell_file_bypass`、`shell_other`）
   - `other`：其他工具（如 `AskUserQuestion`、MCP 工具）
2. **核心指标**：
   - `tool_counts` & `role_distribution`：各工具与各语义角色的执行次数及占比
   - `execution_success_rate` = `succeeded_calls / executed_calls`
   - `effective_tool_ratio` = `(succeeded_calls - redundant_reads) / executed_calls`
   - `role_coverage`：是否覆盖 `locate/read`、`edit`、`verify` 关键 SWE 环节
   - **反模式计数**：
     - `shell_file_bypass_count`：通过 Bash 执行 `cat`/`head`/`tail`/`sed -n`/`grep`/`find` 等绕过专用文件工具的次数
     - `blind_edit_count`：未先成功读取该文件即直接写入/编辑的次数
     - `forbidden_tool_proposals` / `forbidden_tool_executions`

### 4.2 参数评测（Parameter Evaluation）

对每次提议与执行的工具调用做程序化参数审计：
1. **Schema 合法性（`schema_valid_rate`）**：
   - `ReadFile`：`file_path` 非空合法相对路径；`offset >= 0`（若给出）、`limit > 0`（若给出）
   - `EditFile`：`file_path` 非空；`old_string` 与 `new_string` 均为字符串且不相同（避免空操作）
   - `WriteFile`：`file_path` 非空；`content` 为字符串
   - `Grep`：`pattern` 非空且为有效正则（或文本模式）
   - `Glob`：`pattern` 非空
   - `Bash`：`command` 非空字符串
2. **路径与目标有效性**：
   - `path_validity_rate`：文件类参数无绝对路径越界/`..` 逃逸且路径规范的比例
   - `target_not_found_count`：读取/编辑不存在文件导致的失败次数
   - `edit_match_success_rate`：`EditFile` 成功匹配替换的比例（单列 `edit_mismatch_count`）
   - `command_syntax_error_count`：Shell 命令返回 126/127/2 或解析错误次数（与合理的测试失败 exit code 1 区分开！）
3. **文件定位参数命中度（当提供 Gold Patch 文件列表时）**：
   - `read_localization_recall` = `|read_files ∩ gold_files| / |gold_files|`（Agent 是否成功定位并读到了真正需要改的文件）
   - `read_localization_precision` = `|read_files ∩ gold_files| / |read_files|`（探索聚焦度）
   - `parameter_error_breakdown`：按错误类型分桶计数。

### 4.3 执行路径评测（Execution Path Evaluation）

将执行序列映射为 SWE 软件工程阶段状态机：`LOCATE → READ → REPRODUCE → EDIT → VERIFY`：

| 指标 | 定义 | 意义 |
| --- | --- | --- |
| `phase_sequence` / `compressed_phases` | 每步阶段标签与合并相邻重复后的阶段压缩序列 | 直观可视化 Agent 求解路径 |
| `read_before_edit_rate` | 修改既有文件前已成功 `ReadFile` 同一路径的比例 | 衡量是否“盲改”代码 |
| `reproduced_before_edit` | 首次 `EDIT` 之前是否运行过测试复现（`test_run`） | 衡量是否测试驱动定位 |
| `verify_after_edit` / `final_edit_verified` | 编辑后（以及最后一次编辑后）是否运行了测试验证 | 衡量交付前自检纪律 |
| `invalid_action_rate` | `(no_progress_repeats + suppressed) / (executed + suppressed)` | 复用 P1 严格口径，区分合理重试与无效重复 |
| `edit_oscillation_count` | 同一文件反复 `EDIT → VERIFY(fail) → EDIT` 震荡次数 | 捕捉陷入试错死循环 |
| `max_consecutive_failures` | 连续工具失败最大长度 | 捕捉错误雪崩 |
| `wasted_step_ratio` | `(failed_non_repro_calls + no_progress_repeats + suppressed) / (executed + suppressed)` | 衡量轨迹冗余度 |
| `first_gold_read_step` / `first_edit_step` | 首次读到目标文件 / 首次编辑的步数位置 | 衡量定位速度 |
| `path_adherence_score` | 基于 5 项工程检查点（读到目标/先读后改/改后验证/低无效动作/无震荡）的 `[0, 1]` 诊断分 | **仅作过程诊断**，绝不替代 `resolved` |

---

## 5. 维度三：性能评测（Performance Evaluation）

回答核心问题：**完成（或尝试）这些任务花了多少 Token、多少时间、多少钱？在同等解决质量下谁更高效？**

### 5.1 Token 评测

在 `attempts.py` 与 `llm.py` 中补齐完整 attempt 级用量埋点（保留所有失败/重试 attempt）：
- **分项统计**：
  - `input_tokens`、`cached_input_tokens`、`uncached_input_tokens`、`output_tokens`、`thoughts_tokens`、`total_tokens`
  - `known_total_tokens`、`unknown_usage_attempts`（只要任一 attempt 缺失用量，精确 `total_tokens` 保持 `None`，`known_total_tokens` 给出已知下界）
- **效率与上下文压力指标**：
  - `prompt_cache_hit_rate` = `cached_input_tokens / input_tokens`（可观测时计算，否则 `None`）
  - `output_to_input_ratio` = `output_tokens / input_tokens`
  - `failed_attempt_tokens` & `failed_attempt_token_ratio`（失败/重试消耗的 Token 占比）
  - `peak_attempt_input_tokens` & `mean_attempt_input_tokens`（单轮上下文膨胀峰值）
  - `tokens_per_resolved_task` = `suite_known_total_tokens / resolved_count`（按真正解决的题数摊销，0 解决为 `None`）

### 5.2 Latency 评测

- **单 Trial 分段耗时（ms）**：
  - `end_to_end_ms`：整题挂钟总耗时（不含独立 Verifier 耗时）
  - `llm_total_ms`、`llm_mean_ms`、`llm_p50_ms`、`llm_p95_ms`：基于每个 attempt 的精确计时
  - `ttft_mean_ms`、`ttft_p50_ms`、`ttft_p95_ms`：流式首 Token 延迟（来自 `llm.py` 已有 `first_delta_at - attempt_started` 测量，非流式或未观测时为 `None`）
  - `tool_total_ms`、`tool_mean_ms`、`tool_p95_ms` 及 `tool_ms_by_role`（基于 `ToolResult.duration_ms`）
  - `orchestration_overhead_ms` = `max(0, end_to_end_ms - llm_total_ms - tool_total_ms)`
  - `time_breakdown_ratio`：`{llm, tool, overhead}` 三段占比
  - `verifier_elapsed_ms`：独立验收测试耗时（单独呈现，不混入 Agent 响应延迟）
- **套件级分位数分布**：
  - 输出 `mean` / `p50` / `p90` / `p95` / `min` / `max` 及 `sample_count`（明确小样本提示，不夸大分位数置信度）。

### 5.3 Cost 评测（版本化价表 + 账单覆盖）

遵循“可追溯估算、诚实未知、绝不把 Token 凭空填零”的设计原则：

1. **版本化价表（`ai_agent_platform/evaluation/price_table.json`）**：
   - 每个版本带 `price_table_version`（例如 `"2026-12-07.v1"`）、`currency: "USD"`、`effective_date` 与按 `(provider, model)` 索引的单价条目：
     - `input_per_million_usd`
     - `cached_input_per_million_usd`（可选；有缓存命中 token 时按缓存价计算，未缓存输入按 `input_per_million_usd` 计算）
     - `output_per_million_usd`
     - `thoughts_per_million_usd`（可选；省略时与 `output_per_million_usd` 一致并记录规则）
   - 支持命令行或服务参数传入自定义价表文件，或传入真实账单覆盖文件（按 `trial_id`/`instance_id` 或 `attempt_id` 绑定实际账单 USD）。
2. **显式 Cost Basis（成本来源状态）**：
   - `fake_provider_no_charge`：fake provider 明确记 `0.0`
   - `billing_actual`：来自显式导入的真实账单
   - `estimated_from_price_table`：来自版本化价表与完整分项 Token 的估算
   - `partial_estimate` / `unmeasured`：存在未命中价表的模型或缺失分项 Token 的 attempt 时，**精确 `agent_usd` 保持 `None`**，同时暴露 `known_estimated_agent_usd`、`unpriced_attempts`、`unknown_usage_attempts` 和原因码，绝不填零误导！
3. **三元费用与有效成本**：
   - `agent_usd`（分列 `input_usd` / `cached_input_usd` / `output_usd` / `thoughts_usd`）
   - `judge_usd`（未启用 Judge 时明确记 `0.0`，启用但未计量时记 `None`）
   - `environment_usd`（Docker/计算环境费用，无显式环境单价时保持 `None`）
   - `cost_per_trial_usd` 与 `cost_per_resolved_task_usd`（`= total_agent_usd / resolved_count`，解决率为 0 时为 `None`）
   - **禁止黑盒综合加权分**：A/B 对比时仅在**双方均解决成功的配对试验**上比较 Token / Latency / Cost 差异（沿用 P4 `successful_pair_efficiency` 原则），避免失败的廉价运行显得“性能更优”。

---

## 6. 离线回归样板与验证策略

为确保无外网、无付费 API Key、无重型 SWE-bench 镜像的本地与 CI 环境也能 100% 回归验证整套评测引擎，项目内置 **3 条自包含离线 SWE-bench 样板实例**（`evals/swebench/sample_instances.json`）：

| `instance_id` | 模拟缺陷类型 | 覆盖验证点 |
| --- | --- | --- |
| `cogent__mini-calc-001` | 边界条件缺陷（折扣上限截断与负数校验） | 单文件定位、FAIL_TO_PASS 修复、PASS_TO_PASS 保活 |
| `cogent__mini-cache-002` | TTL 过期判断与缓存失效边界 | 回归风险检测（修错逻辑容易破坏既有 PASS_TO_PASS） |
| `cogent__mini-router-003` | 多文件调用链（URL 路径规范化与参数解析） | 多文件定位 Recall/Precision、先读后改、改后验证路径 |

离线验证边界声明：
- 这些内置样本用于验证 **SWE-bench 数据协议、隔离 Git 工作区、补丁提取、防作弊 pytest Verifier、官方报告导入器、轨迹诊断与性能/价表计算引擎** 的正确性。
- 它们**不代表**官方 SWE-bench Lite / SWE-bench Verified 榜单分数，也不代表真实商业大模型的编程能力结论。

---

## 7. 模块落点与兼容性

| 模块 | 职责 |
| --- | --- |
| `ai_agent_platform/evaluation/attempts.py` | 补齐 attempt 级分项 Token、`ttft_ms`、`latency_ms` 埋点（向后兼容） |
| `ai_agent_platform/integrations/llm.py` | 在 `decide_tools` 路径把 `LLMUsage` 分项与 `ttft_ms` 写入 `evaluation_attempt` |
| `ai_agent_platform/evaluation/pricing.py` + `price_table.json` | 版本化价表加载、分项费用估算、账单覆盖与诚实未知处理 |
| `ai_agent_platform/evaluation/trajectory_diagnostics.py` | 工具选择、参数有效性/定位、SWE 执行路径状态机诊断 |
| `ai_agent_platform/evaluation/performance.py` | Token 分项、Latency 分段/分位数、Cost 聚合与有效成本计算 |
| `ai_agent_platform/evaluation/swebench.py` | SWE-bench 实例协议、Git 仓库隔离、补丁提取、`predictions.jsonl` 导出、官方报告导入、本地隔离 `Git+pytest` Verifier、三维度汇总与配对对比 |
| `ai_agent_platform/evaluation/grader.py` & `service.py` & `api/routes/evals.py` | 将轨迹诊断与性能指标接入既有 Eval 产物评分链，暴露 `/api/v1/evals/pricing` |
| `evals/run_swebench_evals.py` & `evals/swebench/` | SWE-bench 完整 CLI（`run` / `verify` / `verify-oracles` / `compare`）与离线样板套件 |
| `tests/test_eval_swebench.py` | 覆盖结果漏斗/防作弊、轨迹三层诊断、Token/Latency/Cost 价表、端到端 QueryService 推理+验收与配对对比 |

**兼容性承诺**：
- 不引入任何数据库 schema 变更或迁移脚本。
- 不修改现有 L0（4 题）、L1（`cogent_trajectory_v4`）、P3（`cogent_tasks_v1`）、P4（`paired_tasks_v1`）已有字段语义与回归门禁。
