# PR5 预置测试环境与 Flash 配对验收

2026-12-31 · [原始设计](../plans/post-edit-verification-and-repair-2026-12-30.md) · [PR4 历史实验](post-edit-verification-pr4-2026-12-30.md) · [镜像构建和评测命令](../../evals/swebench/README.md)

## 结论

保留默认 `off`。预置镜像让两组各有 3 次任务取得末版可信通过，这 6 份补丁也都通过了官方验收。主动组在开发集少交付 1 题，留出集两组相同。主动干预的 3 题均未出现干预后的代码版本变化。唯一满足“改后测试失败、修改源码、同目标新版通过”的真实轨迹发生在模型自行测试时。现有样本支持来源采集可用，尚无证据说明主动干预提高交付率。

## 开发集结果

| 指标 | D · observe | E · enforce |
| --- | ---: | ---: |
| 正常完成、路由匹配、补丁核对一致 | 10/10 | 10/10 |
| 限时交付且官方通过 | 8/10 | 7/10 |
| 末版可信通过 / 有限 / 仍有失败 | 2 / 6 / 2 | 2 / 7 / 1 |
| 有改后环境错误记录的任务 | 1 | 2 |
| 可信通过但官方未解决 | 0/2 | 0/2 |
| 触发主动干预 / 干预后出现新版本 | 0 / 不适用 | 3 / 0 |
| 改后目标失败并在新版本通过同目标复测 | 0/2 | 0/1 |
| 实际模型请求 | 127 | 106 |
| Token | 2,639,441 | 2,128,294 |
| 端到端 P50 / P95（秒） | 41.16 / 124.55 | 34.19 / 96.58 |
| 按项目价表估算（美元） | 0.21195 | 0.16808 |

E 减 D 的限时交付率差为 −10 个百分点，按题配对的 bootstrap 95% 区间为 −30 至 0 个百分点。E 总 Token 少 19.4%。一次采样无法证明策略能稳定节省用量或提升交付。

| 题号 | D 本地 | D 官方 | E 本地 | E 官方 | E 干预 |
| --- | --- | --- | --- | --- | ---: |
| `django__django-11400` | limited | 通过 | limited | 未通过 | 0 |
| `django__django-13670` | passed | 通过 | limited | 通过 | 0 |
| `django__django-13925` | passed | 通过 | limited | 通过 | 0 |
| `django__django-14238` | limited | 通过 | limited | 通过 | 1 |
| `django__django-14404` | failed | 通过 | passed | 通过 | 0 |
| `django__django-14559` | limited | 通过 | limited | 通过 | 0 |
| `sympy__sympy-11618` | limited | 未通过 | limited | 未通过 | 1 |
| `sympy__sympy-13852` | failed | 未通过 | failed | 未通过 | 1 |
| `sympy__sympy-15809` | limited | 通过 | limited | 通过 | 0 |
| `sympy__sympy-16886` | limited | 通过 | passed | 通过 | 0 |

- 唯一回退为 `django-11400`。E 的补丁缺少 D 针对反向关联字段的修改，官方的默认排序相关两项测试失败。E 没有触发纠错，不能把差异归因于干预。D 的一次公开测试命中了两个模块，最终版本仍缺少第三个模块的证明，显示 `limited`。
- `django-14404` 两组均通过官方验收。D 临时添加的测试先失败，随后通过并被移除。改过的测试无法作为独立复测证明，严谨的本地判定保留失败。E 在未变更的 admin_views 公开用例中调用了 `django/contrib/admin/sites.py`，终态为 `passed`。
- E 在 `django-14238`、`sympy-11618` 上请求检查，在 `sympy-13852` 上请求修复，合计预扣 10 次模型请求与 9 个工具调用。三题从首次干预到终态的版本分别保持在 1、1、5。D 与 E 均未通过两道 SymPy 题。前者的 pytest 收集错误伴随输出截断，按未知处理。后者的公开 `test_polylog_expansion` 失败，官方未通过的目标为 `test_polylog_values`。D 后来跑通另一目标，不能关闭原失败。
- `sympy-16886` 的 E 组通过了带 `-k morse` 的 pytest 选择，采集到公开测试实际调用修改模块。该结果只支持被选择的范围，其他筛选条件下的失败目标不会因此被关闭。

## 留出集结果

Django 与 SymPy 各 1 题，均未参与依赖选择和策略调试。两组均为 2/2 限时交付且官方通过。4 次任务均正常完成、路由匹配、导出核对一致，主动干预次数为零。

- `django-12039` 两组官方通过。公开测试没有为最终改动的 `django/db/backends/ddl_references.py` 提供足够的调用证明，本地都为 `limited`。
- `sympy-17655` 两组都有可信来源证据。D 在第 5 版取得 2 个目标证明。E 在第 3 版运行 `python -m pytest sympy/geometry/tests/test_point.py -q`，1 项失败、11 项通过。模型自行修改 `sympy/geometry/point.py` 的反向减法处理，第 4 版同一命令 12 项通过。最终有 5 个目标证明，官方独立验收也通过。该修复由模型主动完成。D 与 E 分别有 2 和 7 次单条命令超时，不能宣称整个 geometry 套件通过。
- D 使用 29 次模型请求、814,629 Token。E 使用 49 次、1,861,624 Token，多 128.5%。其中 SymPy 的耗时分别约 191 和 425 秒。这一差距发生在没有追加干预的情况下，不能推断来自主动纠错开销。

## 费用与复核

共 24 个正常任务、311 次模型请求，未出现 HTTP 402。运行前后余额从 ¥19.78 到 ¥17.09，账户净减少 ¥2.69。没有逐次账单，无法按组分摊。按项目冻结价表估算模型费用合计 0.53936 美元，与人民币余额变化分开记录。两组 24 次任务前的导入与冒烟预检耗时合计 176.88 秒，各任务有并发，合计值不等同于墙钟时间。未对本机镜像下载、构建和独立评分折算费用。

本机可从 `.cogent/evals/pr5-20261231/` 下的 `dev/comparison.json` 与 `holdout/comparison.json` 检查配对。每个划分下都有 `observe` 和 `enforce` 目录，其中 `runs/<题号>/preflight.json` 记录环境和准备时间，`report.json` 为汇总，`details.json` 逐题列出来源、干预和修复，`official/<题号>/result.json` 记录补丁摘要和官方评分镜像 ID。可以直接用 [compare 命令](../../evals/swebench/README.md) 对比两组的汇总报告，无需再次请求模型。

## 实验设计

从 PR4 固定的 30 题中选取清单支持的全部 Django 6 题与 SymPy 4 题作为开发集。留出集在运行前确定。排除原 30 题后，在本机缓存的 SWE-bench Verified 中按仓库分层，取 `SHA256("cogent-pr5-holdout-v1:" + instance_id)` 字典序最小的一题，得到 `django__django-12039` 与 `sympy__sympy-17655`。只用公开列抽样，按提交固定基线。开发集和留出集共用同一冻结版本，未根据留出集结果修改提示、预算或依赖。样本量只支持逐题观察，也不能排除模型预训练时见过公开题目的可能。

- D 使用 `observe`，E 使用 `enforce`。各题每组一次，按题交替提交顺序。首对完成后开发集总并发上限 4，开发集推理结束后再启动留出集。两组独立采样，任务可能重叠执行。
- 主机为 Darwin arm64，Python 3.11.15。独立进程使用同一版 Cogent、`deepseek/deepseek-flash`、low、locked、`cogent-system-v2`、每题 480 秒。供应商模型别名未锁定权重版本。每次运行单独克隆基线，测试只在相应 Docker 中执行。模型凭据只在推理服务侧使用。
- 推理源码指纹为 `8dd703b8ac33d696f721550fd26eda21575c92d364249fccb85263dc8ac0f978`。推理期间用冻结副本，后续加入分组合并、相对路径克隆修正和采集对象重用防护。实测用绝对路径和单次调用对象，未用这些后续调整再次付费推理。
- 推理只提供公开题面、匹配的提交和公开测试。冻结补丁后，评分侧按原始数据单独运行 `swebench==5.0.2` 官方 linux/amd64 逐题镜像，超时上限 900 秒。导入前核对基线、预测、实际执行的 patch 和评分记录。原始日志、命令、补丁与轨迹留在本机 `.cogent/evals/pr5-20261231/`。
- 本次仅比较 E 与 D。PR4 的 B/C 在另一版源码和推理环境运行，部分请求曾因余额不足中断。跨批次结果只能用作背景，无法据此估计单独改善依赖的因果效应。

## 环境与来源

两套镜像使用 linux/arm64、Python 3.9.25。构建上下文只含锁定依赖、[采集器](../../evals/swebench/environments/sitecustomize.py)、锁和 Dockerfile。清单按本地 ID 固定，各仓库的冒烟用例跨基线一致。独立预检不计入任务时间，推理期间容器启动与执行都计入预算。

| 仓库 | 镜像 ID | 冒烟检查调用关系 |
| --- | --- | --- |
| Django | `sha256:82c5c03c5369ea3a389bf4535cbbcc6d4d6d76293d8c7d6e85999a1693e18c46` | `tests/utils_tests/test_text.py` 的 smart_split 测试调用 `django/utils/text.py` |
| SymPy | `sha256:a33f2a365cb7734a0fd8c6d5d8b819a1feb7b35b781fdd9b03a70471a873d49a` | `sympy/core/tests/test_args.py` 的 Float 测试调用 `sympy/core/numbers.py` |

[预检](../../ai_agent_platform/evaluation/verification_environment.py)确认实际导入来自 `/workspace`、依赖锁一致、根挂载只读、没有活动的非回环接口和 IPv4 路由、未挂载 Docker socket 或仓库 .git。运行期不因镜像不可用切回宿主。Django 使用原生跑测入口，未安装 pytest。旧 SymPy 需要 `py`，其中一版的 `test_numbers.py` 在 pytest 下不能导入 `raises`，因此全组统一使用现有的 Float 构造用例。冒烟成功仅说明这条公开入口可用，不能保证任意用例、第三方依赖或外部命令可用。

[执行侧](../../ai_agent_platform/integrations/source_trace.py)只为受支持的已审批测试命令启用调用采集。在同一 Python 进程内，从公开测试函数的调用栈追到被改模块中的函数，核对文件路径、导入来源、源码与原有测试的内容哈希。宿主剥离一次性标记，再结合实际测试结果、版本变化、未关闭的失败和导出一致性形成结论。测试输出不构成注册探针的接口。不能通过这套同进程观测抵御恶意 Python 代码，也不能证明具体修改行或所有需求已覆盖。Django 多进程、临时自写测试或输出截断都可能缺少充分证明。

## 确定性验收

[集成测试](../../tests/test_verification_environment.py)用脚本模型在临时 Django 工作区故意破坏 `get_text_list`。观察模式在模型提前结束时保留未验证状态。主动模式触发一次干预，公开测试出现真实断言失败，模型修正后复测同一目标，得到与导出匹配的 `passed`。另一个反例让测试导入 `/tmp/app.py`，pytest 确认 1 项通过，采集器没有为工作区的 `app.py` 提供证明。

取消用例先等容器真实写出启动标记，再触发取消，断言返回 124、原仓库未被写入、Docker 中已找不到该容器。缓存用例覆盖同一 inode 等长覆写并还原 mtime 的场景。全套 pytest 开启真实 Docker 用例后 1,131 项通过，12 项跳过，117 个子测试通过。另有一条 Starlette 依赖弃用提醒。
