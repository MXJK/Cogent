# 评测优化 P0 验证记录

日期：2026-11-10（Asia/Hong_Kong）。范围：[P0 验收契约](../../evals/p0/CONTRACT.md)。
工作树以 `a3e330f9771af40798054da0535aafa460a3df0e` 为 HEAD，并含既有未提交修改；
本记录不是该提交的干净检出结果，也不是 P1 评分器修复验收。

## 交付与完成门禁

- L0 4 题和 L1 v3 8 题都有五维 coverage；完整结果 oracle 均未实现，L0 三题仅关键词 smoke。
- 主要 Agent/RAG 指标列出当前分母、未测量行为、能证明和不能证明的结论。
- E01–E15 分类为 bug、能力缺口、运行风险，并对应产品验收与负责阶段。
- P1 的 A01–A09/A12 新旧预期已冻结；A01/A02/A04 的完整任务判定留待 P3。
- 开关启用、故障 arm、实际 injected_fault ToolResult 分开；压缩范围标注不冒充实际事件触发。
- JSON 去除新增 evaluation_contract / coverage 后，与 HEAD 的原 suite 内容逐项相等：
  原题、fixture、数量、顺序、阈值、Provider 上限均未改变。评分器及 evaluator 2.0 未改变。
- README、evals README/DESIGN、主计划、INTERVIEW_NOTES 根、Part 03/08、facts 已同步。
  手册在本仓库已有本地忽略规则下，文件已写入，不改跟踪策略。

## 实际执行结果

| 命令 | 结果 | 边界 |
| --- | --- | --- |
| `.venv/bin/python -m pytest -q tests/test_eval_p0_contract.py` | 11 passed | 2 项范围检查 + A01–A09 旧评分行为探针；不调用模型 |
| `node tests/test_eval_p0_ui.mjs` | 通过，复现 A12 的 null/undefined → 持平 | 当前误判 characterization；Node 提示 stripTypeScriptTypes 为实验 API |
| `.venv/bin/python evals/run_evals.py` | 4/4 | fake 行为与证据 smoke，[日志](evaluation-p0-2026-11-10/l0.log) |
| `.venv/bin/python evals/run_trajectory_evals.py` | 8/8 | fake 行为与证据回归，[日志](evaluation-p0-2026-11-10/l1.log) |
| `.venv/bin/python -m pytest -q` | 892 passed、12 skipped、2 failed；108 subtests passed | [脱敏日志](evaluation-p0-2026-11-10/pytest.log)，失败见下 |
| `.venv/bin/python -m compileall ai_agent_platform tests evals` | 通过 | 语法编译 |
| `.venv/bin/python INTERVIEW_NOTES/validate.py` | 通过：24 Markdown / 48 capabilities | 手册结构与事实路径检查；相对旧提交的 evidence review warnings 仍存在 |
| `git diff --check` 与本次 Markdown 本地链接检查 | 通过；6 个任务 Markdown 的链接/锚点/标题/围栏有效 | 不等于执行正确性 |

L1 本次旧指标：invalid_action_rate=0、mean_step_efficiency=0.844、budget_cap_rate=0.125、
failure_recovery_rate=1；三项引用指标为 1。它们只描述 evaluator 2.0 的计算。
其中 oversized case 实际出现 `compact_completed`，旧规则计为 budget_capped；
repository-wide case 本次没有压缩事件，其 compression_diagnostic 只是声明范围。
无符号 case 的引用为 verified=0/0、accuracy=n/a、fully_grounded=true，反映已记录的零证据边界。
这些数字不能作为任务质量或评分器正确性的证明。

全量测试仍有计划第 2.3 节已记录的两项失败：

1. `tests/test_cogent_hooks.py::test_http_action_sends_json_and_rejects_redirect`：
   本地 ThreadingHTTPServer 在绑定 127.0.0.1 时被沙箱拒绝，PermissionError/Operation not permitted。
2. `tests/test_cogent_tool_results.py::test_result_storage_never_follows_symlinked_parent`：
   测试期望 OSError，ManagedFiles 将 ENOTDIR 转为 ValueError。没有修改生产实现、放宽断言或跳过测试。

全量结果是在原反例参数拼写下运行；随后将 ReadFile/EditFile 的构造参数对齐原生
`file_path`，重跑 P0 定向测试及 compileall，结果不变。该调整不涉及生产行为。

后续复查：上述两项失败的原因及测试校正见 [2026-11-11 记录](evaluation-failures-2026-11-11.md)。
本记录保留 P0 当时的运行结果。

## 验证限制与下一步

P0 的 characterization 测试通过意味着当前缺陷可以复现，**不是修复通过**。P1 应保留
这些输入，按契约逐项替换旧预期并提升 evaluator 版本。不得删样本、加 xfail 或放宽
Provider 上限迁就分数。当前全量测试未全绿，不能写成“所有检查通过”。

未修改用户已有聊天 UI/样式和构建资源；没有付费模型调用、RAG 答案重新生成、数据库
迁移、部署、发布、提交或外部写入。没有执行真实故障事故/取消压力测试或第三方 benchmark。
