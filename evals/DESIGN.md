# Agent 评测设计入口

2026-12-28：P0–P2 已实现；P3 首版代码已实现，人工审阅/校准门禁待完成；P4 本地统计与报告已实现；**SWE-bench 三维度评测子系统**（结果评测、轨迹评测、性能评测与版本化价表）已实现离线闭环，并完成 3 题官方 `SWE-bench_Verified` 试跑（[试跑记录](../docs/verification/swebench-pilot-2026-12-07.md)）与固定 30 题 `deepseek/deepseek-flash` 优化前后单变量对照实测（[优化对照报告](../docs/verification/swebench-flash30-optimization-2026-12-23.md)），尚未执行 500 题全量榜单评测。
旧设计中的 planner 路径、混合套件计数、fake 行为和历史数值已移除，历史内容可查 Git。

当前设计分为四个入口：

- [运行说明](README.md)：当前可执行命令、指标实现与已知限制。
- [SWE-bench 三维度评测设计](../docs/plans/swebench-evaluation-design-2026-12-07.md) 与 [运行指南](swebench/README.md)：结果漏斗、工具/参数/路径轨迹诊断、Token/Latency/Cost 性能评测与双模式验收。
- [P0 验收契约](p0/CONTRACT.md)：现有套件范围、指标分母、问题分类和 P1 反例矩阵。
- [分步优化计划](../docs/plans/agent-evaluation-optimization-2026-11-10.md)：P0–P3 代码交付、人工验收边界与 P4 本地交付。

## 当前数据流

L0/L1 的显式 offline model fixture 经 QueryService/Cogent 与真实工具路径执行。
L0 检查路由、工具、关键词与审批暂停；L1 将 proposal 与 matching ToolResult 区分，
检查轨迹约束及成功读取证据。应用内 L1 默认锁定注册模型，并核验实际路由。
RAG 检索和答案 pilot 各有独立 runner，不合并进 Agent 回归通过率。

`manifest → 独立 fixture → QueryService/Cogent → TrialArtifact → GradeReport → ComparisonReport`

L0 是 4 题；L1 是 `cogent_trajectory_v4` 的 8 题，当前 evaluator 为 `3.1`。
两者均不提供完整任务正确性 oracle。暂停等待审批不等于功能已经实现，读取文件
不等于解释正确，失败后工具成功不等于原任务恢复，自动压缩不等于预算耗尽。

## 分阶段边界

| 阶段 | 交付 | 当前状态 |
| --- | --- | --- |
| P0 | 范围、逐题 coverage、指标解释、E01–E15 分类、P1 新旧预期 | 已冻结契约；不改变评分行为 |
| P1 | 评分器语义与未测量状态修正 | evaluator 3.0；见 [验证记录](../docs/verification/evaluation-p1-2026-11-13.md) |
| P2 | 不可变产物、路由身份、基线比较、取消与隔离 | [验证与迁移](../docs/verification/evaluation-p2-2026-11-13.md) |
| P3 | 任务 oracle、独立修改验收、多轮与诊断 Judge | 30 题首版代码完成；[契约/限制](p3/README.md)，人工审阅与 Judge 校准待完成 |
| P4 | 配对重复实验、覆盖率、成本和可选外部 adapter | [本地统计/报告已实现](P4.md)；后续由 SWE-bench 子系统承接外部仓库验收 |
| SWE-bench 3D | 真实 Git 仓库两阶段评测：结果漏斗、工具/参数/路径轨迹诊断、Token/Latency/版本化 Cost | [设计方案](../docs/plans/swebench-evaluation-design-2026-12-07.md)与[离线样板/双模式 Harness](swebench/README.md)已实现；已完成 3 题与固定 30 题 `SWE-bench_Verified` 受控子集实测，未执行 500 题官方完整榜单 |

P0 的 coverage 是说明性元数据，不参与评分、模型动作选择或 API 响应契约。
P1 保留原题、fixture 和通用步数上限；显式 profile 对各 Provider 一致。
步数比及工具进展改为诊断，L1 任务恢复率未评分；新任务集只有指定故障触发且任务验收有效才计算恢复率。
后续不得靠放宽 Provider 上限、删除失败样本或迁就已有分数完成门禁。

P2 的 ExperimentManifest、TrialArtifact、GradeReport 和 ComparisonReport 服务于现有行为回归。
可重评范围由 artifact 的证据完整性决定；历史 EvalCaseRecord 仍只读。P3 已新增 30 条 TaskSpec、受限纯函数验收、脚本交互及冻结最终文件，
原 L1 无 oracle 的行为定位保留。真实模型执行与数据库迁移独立授权。
