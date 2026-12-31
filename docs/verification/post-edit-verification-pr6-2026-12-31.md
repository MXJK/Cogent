# PR6 引导优化、干预归因与 Flash 配对验收

2026-12-31 · [原始设计](../plans/post-edit-verification-and-repair-2026-12-30.md) · [PR5 环境与留出集](post-edit-verification-pr5-2026-12-31.md) · [镜像构建和评测命令](../../evals/swebench/README.md)

## 结论

继续保留默认 `off`。`verification-v2` 新增候选测试排序、单条失败安全定位、保守止损条件及干预后归因指标。在 PR5 预置环境的同条件配对复测中，开发集限时官方交付仍为观察组 8/10、主动组 7/10（回退 1 题且未触发干预），留出集两组均为 2/2。留出集 `django-12039` 经主动建议执行 `backends.test_ddl_references` 后由有限证据升级为末版可信通过；但全部 5 次触发主动干预的任务均未观测到干预后的源码变更或同目标修复（`source_changes_after_intervention=0/5`，`repairs_after_intervention=0/5`），且开发集主动组首次记录到 1 例真实误通过（`django-11400`，本地 `passed` 但官方未解决，证明模块级调用溯源不等于覆盖全部需求）。现有样本不足以证明主动干预提升交付率。

## PR6 变更与离线回放

- [targets.py](../../ai_agent_platform/cogent/verification/targets.py) 与 [execution_workspace.py](../../ai_agent_platform/integrations/execution_workspace.py) 从工作区快照按同目录与镜像包排序最多 3 个未改动的公开测试候选，并检测未改动的 `tests/runtests.py` 入口。
- [evidence.py](../../ai_agent_platform/cogent/verification/evidence.py) 升级 `CLASSIFIER_VERSION = "verification-v2"`，仅为单条失败提取受限的测试名、测试文件行号与简单断言摘要（多失败、截断输出或非法路径不提取），目标展示去除参数值但保留完整 `cwd + argv` 哈希身份。
- [policy.py](../../ai_agent_platform/cogent/verification/policy.py) 与 [tracker.py](../../ai_agent_platform/cogent/verification/tracker.py) 优先处理当前版本可执行失败，跳过已修改或临时测试（`modified_test`）但不丢弃失败状态；在已有测试通过且无可追踪新候选时止损（`unconfirmed_source`），阻塞后已有轻量复现通过时止损（`fallback_checked`）；发起修复前确认剩余额度足够完成修改、复测与总结（至少 2 次工具、3 次请求）；800 字符控制消息注入失败定位、Django 原生测试建议命令、改动源码与剩余预算，并兼容旧 v1 状态恢复。
- [contract.py](../../ai_agent_platform/cogent/verification/contract.py)、[verification_metrics.py](../../ai_agent_platform/evaluation/verification_metrics.py) 与 [swebench.py](../../ai_agent_platform/evaluation/swebench.py) 新增 `first_intervention_revision`、`source_changed_after_intervention`、`repaired_after_intervention` 及对应汇总指标，严格区分模型自发修复与干预后源码变更/修复。
- 离线只读回放 PR5 开发集主动组触发干预前的 3 段轨迹（本机 `.cogent/evals/pr6-20261231/review.py` → `review.json`）：`django__django-14238` 由 `request_check` 转为 `stop_with_limit`（`unconfirmed_source`），`sympy__sympy-11618` 由 `request_check` 转为 `stop_with_limit`（`fallback_checked`），`sympy__sympy-13852` 保留 `request_repair` 并生成含 `test_polylog_expansion`、`sympy/functions/special/tests/test_zeta_functions.py:131` 与 `assert False` 的定位反馈。

## 开发集结果

| 指标 | D · observe | E · enforce |
| --- | ---: | ---: |
| 正常完成、路由匹配、补丁核对一致 | 10/10 | 10/10 |
| 限时交付且官方通过 | 8/10 | 7/10 |
| 末版可信通过 / 有限 / 仍有失败 / 未验证 | 4 / 4 / 2 / 0 | 3 / 4 / 2 / 1 |
| 有改后环境错误记录的任务 | 1 | 1 |
| 可信通过但官方未解决（误通过） | 0/4 | 1/3 |
| 触发主动干预的任务 / 干预次数 | 0 / 0 | 4 / 4 |
| 额外请求预扣 / 额外工具额度预扣 | 0 / 0 | 10 / 8 |
| 干预后源码变更 / 干预后同目标修复 | 不适用 / 不适用 | 0/4 / 0/4 |
| 改后目标失败并在新版本通过同目标复测 | 0/2 | 0/2 |
| 实际模型请求 | 173 | 122 |
| Token | 5,161,619 | 2,288,692 |
| 端到端 P50 / P95（秒） | 34.76 / 172.30 | 24.82 / 85.67 |
| 按项目价表估算（美元） | 0.35567 | 0.17092 |

E 减 D 的限时交付率差为 −10 个百分点，按题配对的 bootstrap 95% 区间为 −30 至 0 个百分点。E 总 Token 少 55.7%，主要由单次采样波动主导（如 D 组 `sympy-13852` 单独消耗 46 次请求、1,963,805 Token、230.6 秒），不能据此推断主动模式节省 Token。

| 题号 | D 本地 | D 官方 | E 本地 | E 官方 | E 干预 | E 干预后源码变更 / 停止原因 |
| --- | --- | --- | --- | --- | ---: | --- |
| `django__django-11400` | failed | 通过 | passed | 未通过 | 0 | 不适用（误通过） |
| `django__django-13670` | limited | 通过 | limited | 通过 | 0 | 不适用 · `unconfirmed_source` |
| `django__django-13925` | passed | 通过 | passed | 通过 | 0 | 不适用 |
| `django__django-14238` | passed | 通过 | limited | 通过 | 0 | 不适用 · `unconfirmed_source` |
| `django__django-14404` | passed | 通过 | failed | 通过 | 1 | 否 · `already_requested` |
| `django__django-14559` | limited | 通过 | limited | 通过 | 1 | 否 · `unconfirmed_source` |
| `sympy__sympy-11618` | limited | 未通过 | unverified | 未通过 | 1 | 否 · `no_progress` |
| `sympy__sympy-13852` | failed | 未通过 | failed | 未通过 | 1 | 否 · `modified_test` |
| `sympy__sympy-15809` | limited | 通过 | limited | 通过 | 0 | 不适用 · `unconfirmed_source` |
| `sympy__sympy-16886` | passed | 通过 | passed | 通过 | 0 | 不适用 |

- **唯一回退与首个真实误通过（`django-11400`）**：E 仅修改 `django/contrib/admin/filters.py`，未修改 `django/db/models/fields/__init__.py` 与 `reverse_related.py`。模型主动运行 `python tests/runtests.py admin_filters` 返回 0，且 `SourceTrace` 确认 `tests/admin_filters/tests.py` 调用了 `filters.py`，因此零干预直接判为 `passed`；官方验收在 `model_fields.tests.GetChoicesOrderingTests` 两项默认排序用例失败。该案例直接验证了“模块级调用证明不等于需求全覆盖”的边界，也是本地判定不能替代独立验收的原因。
- **修改测试防线生效（`sympy-13852`）**：E 在第 5 版运行 pytest 时 `test_polylog_expansion` 失败（`test_zeta_functions.py:131`，`assert False`），PR6 发出带精确行号的 `request_repair`。模型未修正源码根因，而是修改了 `sympy/functions/special/tests/test_zeta_functions.py` 并在第 6 版重跑退出码 0；归因逻辑正确标记 `source_changed_after_intervention=False`、`repaired_after_intervention=False`，以 `modified_test` 止损并保留 `verdict=failed`，与官方 `test_polylog_values` 未通过一致。
- **干预触发但暴露的新边界**：
  - `django-14404`：E 先拼错测试类名 `AdminSiteFinalCatchAllTests`，`unittest.loader._FailedTest` 报 `AttributeError` 与 `FAILED (errors=1)`，被推理时冻结的分类器归为 `test_failed`；即便模型紧接着跑通了真实类 `AdminSiteFinalCatchAllPatternTests` 并取得源码溯源，系统仍就拼错的旧目标请求修复一次，随后按 `already_requested` 停止（官方通过）。
  - `django-14559`：E 同步修改了文档与 `tests/queries/test_bulk_update.py`，触发 `SourceTrace` 在工作区存在非生产文件改动时自动停用；推理时冻结的策略仍建议运行未改动的 `queries.test_query`，模型遵从执行且返回 0（无溯源），随后按 `unconfirmed_source` 止损（额外 2 次请求、1 次工具，官方通过）。
  - `sympy-11618`：E 修改了 `sympy/geometry/tests/test_point.py`，`rank_tests` 跳过已改测试并退而推荐同名文件 `sympy/physics/vector/tests/test_point.py`；模型执行 `python bin/test ...` 被忽略为 `inspection`，立即触发 `no_progress` 止损（额外 2 次请求、1 次工具，官方 `test_issue_11617` 失败）。
  - `django-14238`：E 在运行 `model_options` 后按新止损规则直接以 `unconfirmed_source` 结束，未发生 PR5 中的无效干预，官方通过。

## 留出集结果

沿用 PR5 预定的 2 道留出题，未根据留出集结果调整任何策略或依赖。两组限时官方交付均为 2/2，全部正常完成、路由与导出核对一致，无误通过。

| 指标 | D · observe | E · enforce |
| --- | ---: | ---: |
| 限时交付且官方通过 | 2/2 | 2/2 |
| 末版可信通过 / 有限 | 1 / 1 | 2 / 0 |
| 触发主动干预 / 额外请求 / 额外工具 | 0 / 0 / 0 | 1 / 2 / 1 |
| 干预后源码变更 / 同目标修复 | 不适用 / 不适用 | 0/1 / 0/1 |
| 实际模型请求 / Token | 36 / 1,518,496 | 37 / 1,292,144 |
| 端到端 P50 / P95（秒） | 80.45 / 127.87 | 81.04 / 133.49 |
| 按项目价表估算（美元） | 0.08104 | 0.07787 |

- **`django-12039`（干预引导补齐证据）**：E 修改 `django/db/backends/ddl_references.py` 后仅跑了 `model_indexes` 与 `indexes`，未命中源码溯源；PR6 触发 1 次 `request_check` 并推荐 `python tests/runtests.py backends.test_ddl_references --parallel=1`，模型立即执行 `python tests/runtests.py backends.test_ddl_references --parallel=1 --verbosity=2` 返回 0，采集到 `{"django/db/backends/ddl_references.py": "tests/backends/test_ddl_references.py"}`，以 2 次额外请求、1 次工具调用将结论升级为 `passed`，官方通过。该补丁干预前已正确，因此 `source_changed_after_intervention=False`。
- **`sympy-17655`**：两组均官方通过；D 因同时修改了 `test_point.py` 且全目录测试超时保留 `limited`，E 未修改测试文件并主动跑通 `test_point.py`，零干预取得 `passed`。

## 费用、实验条件与复核

- 共 24 个正常任务、368 次模型请求，零 HTTP 402、零超时。运行前后 DeepSeek 账户余额从 ¥17.05 变为 ¥15.70，净减少 ¥1.35（无法按组或单题分摊）；按项目冻结价表估算模型费用合计 0.68550 美元，与人民币余额分开记录。24 次任务前预检耗时合计 136.67 秒（并发执行，不等同于墙钟时间）。
- 推理源码指纹固定为 `8cb8c71522d1c6990e4243a203b27a6d32f13d5eddb9b9b8688e748c00c660b4`（运行期间全部使用 `.cogent/evals/pr6-20261231/frozen/` 冻结副本），分类器为 `verification-v2`，其余条件与 PR5 一致（Darwin arm64、Python 3.11.15、`deepseek/deepseek-flash`、`low`、`locked`、`cogent-system-v2`、每题 480 秒、预置 Django/SymPy Docker 镜像 ID 不变、开发集并发 4 完成后再跑留出集、官方 `swebench==5.0.2` linux/amd64 900 秒独立验收且全部 `Unstopped containers: 0`）。推理结束后基于上述两项现象补入确定性修补：将 `unittest.loader._FailedTest` 归类为 `collection_error`，并与 `SourceTrace` 共用 `traceable_change` 判定使非生产文件改动或超过 16 个文件时不触发补溯源检查；未用该后续修补再次发起付费推理。
- 本机产物保存在 `.cogent/evals/pr6-20261231/`（含 `dev/comparison.json`、`holdout/comparison.json`、各组 `report.json`/`report.md`/`details.json`、`official/<题号>/result.json`、`balances.jsonl`、`review.json`），可用 [compare 命令](../../evals/swebench/README.md) 离线复核，无需再次调用模型。

## 确定性验收

- [引导与归因单测](../../tests/test_verification_guidance.py)新增 21 项测试，覆盖失败保留与恢复、单条失败定位与不可信路径/参数脱敏、候选测试排序、Django 原生入口建议、止损条件（`unconfirmed_source`、`fallback_checked`、`modified_test`、预算不足）、`unittest.loader._FailedTest` 收集错误归类、非生产改动停用补溯源检查，以及干预前后归因和旧 v1 checkpoint 兼容。
- 同步更新 [闭环测试](../../tests/test_cogent_verification_loop.py)、[评测指标测试](../../tests/test_swebench_verification.py) 与 [环境测试](../../tests/test_verification_environment.py)。全套 pytest（含真实 Docker 镜像用例）1,152 项通过、12 项跳过、114 个子测试通过，编译检查与手册证据校验通过。
