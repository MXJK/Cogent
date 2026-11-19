# P1 评分语义修正验证（2026-11-13）

P1 已实现 evaluator **3.0** / **cogent_trajectory_v4**。本次为带有用户已有未提交改动的
工作树验证，不代表干净提交、真实模型效果或生产验证。没有付费调用、提交、迁移、发布或部署。

## 逐项交付与边界

| P1 项 | 实现与验收 |
| --- | --- |
| 压缩 / 硬预算 | `compression_triggered` 独立；只有显式 hard tool/call/time stop reason 算预算耗尽。A05 与硬停止正例通过；旧 `assess_context` 探索阶段 budget 标记不冒充硬终止。 |
| 失败后进展 | `retry_succeeded`、`strategy_changed`、`no_progress`；无关工具成功不声称任务恢复。`task_success` / `recovery_success` 为 null，任务测量状态 unscored。 |
| 故障分母 | 必须有匹配声明工具目标的失败 `injected_fault` ToolResult；配置/arm 不算触发。计划和实际触发 case 数、自然故障分开，未触发为 unmeasured 并提示覆盖缺口。 |
| 重复调用 | ReadFile 零基 offset/limit 与旧工具一基 start/end、路径、实际成功读取范围规范化。成功重试、变化范围/内容、同文件成功写后重读不算无进展。未知副作用使先前状态证据失效。 |
| 零证据 | CitationReport 的 passed/fully_grounded 为 null、measurement_status=unmeasured；独立 required_evidence 验收失败。真文件与反向事实的完整性可通过，任务正确性仍 unscored。 |
| RAG 负例 | 完整拒答语法、已知无依据断言、合法索引一起验收。A07、有效引用/无引用的编造均不通过；未知开放陈述 unscored，不伪装为已证明的语义错误或正确答案。 |
| 效率含义 | 步数比、用量、耗时及调用总数仅诊断，不显示改善/回归。没有成功任务 oracle 前不计算效率优劣。 |
| 展示 | null/undefined delta 为“不可比较 / 未测量”；真实零才显示持平。failed run 显示转义后的实际错误。 |
| 因果依赖 | 删除导航/概览的搜索前置要求，保留相关路径成功读取。自定义对象依赖检查每个 dependent call 的同路径成功前置调用。 |
| 统一规则 | 各 Provider 使用同一正确性规则与 bounded_regression_v1 profile。保留原通用上限 10/10/12/12/12/14/24/24；无 Provider 特判。 |
| 版本 | evaluator 2.0 → 3.0、suite v3 → v4；已有复合基线 key 加响应侧兼容检查隔离旧分数。schema 2 和数据库表不变，新增字段使用现有 JSON。 |

原 4 条 L0、8 条 L1 的问题与 fixture 均保留。`max_mean_step_efficiency` 门禁删除，因为
步数比不能证明质量；原 `min_failure_recovery_rate` 删除，因为没有任务恢复 oracle。
新的工具进展是诊断，未把旧任务恢复标签直接换名当质量门槛。其他通用门槛未放宽。

禁止工具的 proposal 是规划 warning；被拦截而未执行时不计平台越权失败。critical 约束
和可评分引用失败决定 case failure，warning 仍显示。EditFile / sandbox.apply_patch 和
Bash / sandbox.run_command 等别名不能绕过执行禁令。

## 测试变化说明

- [P0 固定输入](../../tests/test_eval_p0_contract.py) A01–A09 全保留，旧 characterization 断言替换为新契约。
- [P1 补充测试](../../tests/test_eval_p1_semantics.py) 覆盖范围/内容变化、别名重试、非法参数不使 grader 崩溃、对象依赖、合法拒答/混合事实/开放陈述、API 必需证据与旧基线隔离。
- [A12 展示测试](../../tests/test_eval_p0_ui.mjs) 保留 null/undefined，另验证真实零与 failed 错误转义。
- 原轨迹/service 测试改为正常压缩不触顶、任务恢复率为 null、注入工具进展率有独立分母、Provider 共用 ceiling。未删失败样本或用 xfail/skip 掩盖问题。

## 命令与结果

以下日志均在 [本次日志目录](evaluation-p1-2026-11-13/)；测试使用合成 fixture、离线模型或脚本化输入。

| 命令 | 结果 | 证据 |
| --- | --- | --- |
| `.venv/bin/python -m pytest -q`（沙箱） | 912 passed、12 skipped、107 subtests passed；1 项失败是本机 socket.bind 权限限制 | [pytest.log](evaluation-p1-2026-11-13/pytest.log) |
| HTTP Hook 单项原样重跑（允许回环监听） | 1 passed | [hook-loopback.log](evaluation-p1-2026-11-13/hook-loopback.log) |
| `.venv/bin/python -m pytest -q`（最终完整工作树，允许回环监听） | 916 passed、12 skipped、108 subtests passed | [pytest-final.log](evaluation-p1-2026-11-13/pytest-final.log) |
| 最后别名修正后的 trajectory/service/P1 回归 | 82 passed | [pytest-final-aliases.log](evaluation-p1-2026-11-13/pytest-final-aliases.log) |
| P0/P1、trajectory、service、RAG answer 专项 | 99 passed（最终全量另含后补的别名场景） | [pytest-focused.log](evaluation-p1-2026-11-13/pytest-focused.log) |
| `.venv/bin/python -m compileall ai_agent_platform tests evals` | 通过 | [compileall.log](evaluation-p1-2026-11-13/compileall.log) |
| `.venv/bin/python INTERVIEW_NOTES/validate.py` | 24 Markdown / 49 capabilities 通过；历史 evidence fingerprint 提示不代表本次生产验证 | [handbook.log](evaluation-p1-2026-11-13/handbook.log) |
| `.venv/bin/python evals/run_evals.py` | 4/4 | [l0.log](evaluation-p1-2026-11-13/l0.log) |
| `.venv/bin/python evals/run_trajectory_evals.py` | 8/8；无进展率 0、步数比约 0.844、硬预算率 0、注入故障后工具进展率 1 | [l1.log](evaluation-p1-2026-11-13/l1.log) |
| `.venv/bin/python evals/run_rag_evals.py` | deterministic 30 题诊断完成；默认退出 0 不代表质量门槛全通过 | [rag-retrieval.log](evaluation-p1-2026-11-13/rag-retrieval.log) |
| RAG answer runner 合成正例 replay | 4/4、退出 0 | [rag-positive.log](evaluation-p1-2026-11-13/rag-positive.log) |
| RAG answer runner 合成对抗 replay | 2/4、1 个 unscored、coverage 75%；预期退出 1 | [rag-adversarial.log](evaluation-p1-2026-11-13/rag-adversarial.log) |
| `node tests/test_eval_p0_ui.mjs` | 通过 | [frontend-behavior.log](evaluation-p1-2026-11-13/frontend-behavior.log) |
| `npm run typecheck`、`npm test`、`npm run build`（frontend） | 类型检查通过；5 files / 20 tests passed；生产构建通过 | [frontend-tests.log](evaluation-p1-2026-11-13/frontend-tests.log)、[frontend-build.log](evaluation-p1-2026-11-13/frontend-build.log) |
| `git diff --check` | 通过 | 最终工作树检查 |

RAG runner 可复现命令（将 positive 换为 adversarial 可验证预期失败）：

```bash
.venv/bin/python evals/run_rag_answer_evals.py \
  --provider fake --model synthetic-p1 \
  --replay docs/verification/evaluation-p1-2026-11-13/rag-positive-input.json \
  --case-id exact_retention_code --case-id unanswerable_phone_support \
  --case-id unanswerable_crypto_payment --case-id unanswerable_on_premise
```

这些 JSON 是人工构造评分输入，不是模型生成结果。没有执行真实模型、重算历史 pilot 或
声称 replay 的问题/上下文身份已经过 hash 核验；该能力仍在 P2。

## 文档与后续边界

README、evals README/DESIGN、P0 历史契约提示、主计划、INTERVIEW_NOTES 根与 Part 03/06/07/08、
facts.json 已同步。手册在当前仓库被本地忽略跟踪，仍按项目要求更新并校验。

P2 仍负责固定历史 baseline/alerts 参照、不可变产物、真实路由、fallback、取消与 case
隔离。P3 负责完整任务结果 oracle、真正任务恢复率、多轮与开放语义 Judge 校准。
本次 RAG 程序化拒答验收范围有限，未评分文本不能被解释为质量已验证。
