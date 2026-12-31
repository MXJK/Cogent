# SWE-bench Verified 30 题平台优化前后同条件实测报告（2026-12-23）

日期：2026-12-23（Asia/Hong_Kong）

定位：针对 2026-12-12 固定 30 题 `SWE-bench_Verified` 基线（`deepseek/deepseek-flash`、`480s` 限时、官方 `swebench==5.0.2` Docker 容器验收）暴露出的 4 类平台级瓶颈完成通用优化后，在**同一批 30 题、同一模型、同一时限与同一官方验收器**下执行的单变量对照实测；另附 12-07 3 题 `deepseek/deepseek-v4-pro` 复跑对照。

> **结论边界**：本报告基于从 500 题 `SWE-bench_Verified` 中按仓库与难度分层固定抽取的 **30 题子集**（单次运行，无重复次方差估计），**不代表** 500 题全量榜单成绩；5 题回退与 2 题新增均保留。2026-12-30 回放发现原分类器漏识别验证行为，见第 3 节修订。

---

## 1. 基线问题定位与实施的 4 项通用优化

对 2026-12-12 基线（官方通过 `24/30`、480s 限时交付 `16/30`；`19` 完成 / `7` 超时 / `2` 中断 / `2` 权限拦截）的原始事件日志拆解发现四个通用平台根因，并落地对应修复（均已补充回归单测）：

1. **大仓库执行工作区增量扫描与增量 Journal**（`ai_agent_platform/integrations/execution_workspace.py`）：
   - **根因**：`prepare_command` / `complete_command` 每次执行 `Bash` 均对全仓库无剪枝 `rglob("*")` 读盘算 SHA-256，并将全仓数千个文件 Base64 编码写入 ~55 MB JSON Journal 并 `fsync`，导致 Django 6 题单题编排开销高达 `105.9s–149.5s`。
   - **优化**：改为 `os.scandir` 目录剪枝 + Git racy-clean（50ms 窗口）增量 stat 缓存；`patch_only` 模式只对真实变更文件增量写日志（只读命令零落盘），`direct` 模式完成后自动剪除未变更临时条目；消除 `diff()` 双次扫描。在真实 Django 6,469 文件仓库上，单次命令前后开销压降至约 `168.6ms`。
2. **并发审批批处理仅校验待审批调用**（`ai_agent_platform/evaluation/swebench_runner.py`）：
   - **根因**：同批中已被 `PermissionChecker` 判 `deny` 的越界兄弟调用（如 `Glob(path="/")`、`Bash(cwd="/tmp")`）本不会执行，但审批器误遍历了全部 `tool_calls` 导致整批拒审并杀死 Run 为 `blocked`（造成 `matplotlib-24177` 空补丁、`scikit-learn-14710` 补丁已写对却未交付）。
   - **优化**：`_scoped_swebench_approval_allowed` 仅校验 `approval_required_tools` 中的实际待审批调用，越界兄弟调用继续由内核安全返回 `permission_denied` 工具错误供模型纠偏。
3. **流式模型与长耗时子进程取消传播**（`ai_agent_platform/integrations/permissions.py`、`sandbox.py`、`cogent/runtime.py`）：
   - **根因**：`Bash` 子进程未监听 Run 取消或 `eval_deadline`，导致到时阻塞超过 5 秒宽限期而记为 `interrupted`（2 题）。
   - **优化**：将 `cancel_check` 与 `deadline_monotonic` 透传至 `SandboxRuntime` 进程组和 `GatewayRun`，触发取消/到期后 100ms 内 `SIGKILL` 回收整个进程组。
4. **软截止时间收口提醒与通用 SWE 执行规范**（`ai_agent_platform/cogent/runtime.py`、`evaluation/swebench.py`）：
   - **根因**：隔离最小容器缺少重型三方依赖时，模型在计时内长时间 `pip install` / 编 wheel 耗尽 300s+，或临近超时时保留临时对比改法未恢复（`django-13925`）。
   - **优化**：在总时长 ≥120s 的限时任务中，剩余 ≤105s / ≤40s 时于消息尾部追加一次性提醒（不修改 `system_prompt` 以保护 Prompt Cache）；在通用 `build_swebench_prompt` 中明确不要耗时在线安装重型依赖、禁止遗留临时破坏或临时脚本并及时用 `Diff` 核对收口。

---

## 2. 30 题同条件对照总表（`deepseek/deepseek-flash`，480s 限时）

- **数据集**：固定 30 题（`dataset.jsonl` SHA-256 `6632666f8515814f5a78c03250a19c063ede9c5becac897deb5136aec3894a7c`），覆盖 12 个仓库、4 档人工难度
- **模型与配置**：`deepseek/deepseek-flash`、`profile=locked`、`repetitions=1`、`case_timeout=480s`、6 并发、官方 `swebench==5.0.2` Docker 验收
- **代码指纹**：优化前 `09a6619d8a03`（2026-12-12） → 优化后 `a933da6ce7c7`（2026-12-23）

| 指标 | 优化前（2026-12-12） | 优化后（2026-12-23） | 变化 |
| --- | --- | --- | --- |
| **480s 严格限时交付率** | **`16 / 30` (53.3%)** | **`21 / 30` (70.0%)** | **+5 题 (+16.7pp)** |
| **正常结束率（0 超时/中断/拦截）** | `19 / 30` (63.3%) | **`30 / 30` (100.0%)** | **+11 题 (+36.7pp)** |
| 异常终结明细 | `7 timed_out, 2 interrupted, 2 blocked` | **`0`** | 全部清零 |
| **不限时官方补丁通过数** | **`24 / 30` (80.0%)** | `21 / 30` (70.0%) | **-3 题（详见权衡分析）** |
| **总 Known Tokens（30 题）** | `52,834,061` | **`16,035,671`** | **-69.6%** |
| **总模型尝试 / 工具调用** | `1,306` / `1,683` | **`518` / `837`** | **-60.3% / -50.3%** |
| **单题平均 E2E 耗时（30 题总和）** | `290.0s`（`8,699.1s`） | **`120.7s`**（`3,622.3s`） | **-58.4%** |
| **30 题端到端挂钟耗时（6 并发）** | ~31 分钟 | **12 分 07 秒** | **-61%** |
| **单题平均 / 最大编排开销** | `48.3s` / `149.5s` | **`21.3s` / `52.8s`** | **-55.9% / -64.7%** |
| **单题平均工具耗时** | `123.6s` | **`7.8s`** | **-93.7%** |
| **路径合法率（Path Validity）** | `99.64%` | **`100.0%`** | +0.36pp |
| **同口径空闲价折算费用** | `¥5.3224` | **`¥2.7210`** | **-48.9%** |
| **实际账户人民币扣费** | `¥5.33`（周六半价时段） | **`¥4.46`**（周三高峰原价时段） | 高峰仍更省 |

### 逐题变化亮点

- **新增 7 题按时交付**：`django__django-14404`（483.7s 超时 → 67.6s 通过）、`django__django-13925`（482.6s 临时改动未恢复失败 → 104.5s 通过）、`sphinx-doc__sphinx-11510`（481.0s 超时 → 181.7s 通过）、`matplotlib__matplotlib-24177`（175.2s 误杀 blocked 空补丁 → 173.2s 通过）、`scikit-learn__scikit-learn-14710`（43.7s 误杀 blocked → 32.4s 通过）、`pydata__xarray-3095`（482.6s 超时 → 29.7s 通过）、`pytest-dev__pytest-7205`（480.5s 超时 → 156.2s 通过）。
- **Django 6 题编排开销对比**：从 `105.9s–149.5s` 统一降至 `45.4s–52.3s`（剩余主要为初始 `patch_only` 复制 6,469 个文件与终态 diff 导出，不再随 `Bash` 次数线性暴涨）。

---

## 3. 官方补丁通过数从 24/30 变为 21/30 的逐题观察

本次新增官方通过 2 题（`django-13925`、`matplotlib-24177`），但有 **5 题**从上次官方通过变为未通过（其中 2 题为已交付回退：`sympy__sympy-13852`、`sphinx-doc__sphinx-10435`；3 题上次原本超时/中断未交付：`django__django-11400`、`matplotlib__matplotlib-26208`、`mwaskom__seaborn-3069`）。

按原报告的分类器，**全部 5 题的 `verify_after_edit` 与 `final_edit_verified` 均为 `False`**，且耗时仅 `94.9s–261.9s`（距 480s 截止仍有 218s–385s 裕量）：
- 2026-12-30 修订。Django 尝试测试时缺依赖，SymPy 手动调用了本地测试，Sphinx 运行了模拟断言。另两题改后只做了编译。旧标志不足以证明 5 题都跳过了验证，现有对照也无法隔离提示改动的因果效应。见[逐题证据与复算](../plans/post-edit-verification-and-repair-2026-12-30.md)和[新分类器回放](post-edit-verification-2026-12-30.md)。
- **下一轮改进方向**：保留本次 3 项基础设施硬优化与软截止提醒，在推理侧区分“禁止耗时编译重型依赖”与“鼓励利用已有 Python/轻量测试在改后做至少一次针对性动态验证”，或为推理容器预置目标仓库测试环境以兼顾高交付率与高补丁正确率。

---

## 4. 附：12-07 同款 3 题 `deepseek/deepseek-v4-pro` 复跑对照（验证 `6fc0c636`）

在落实上述 4 项优化前，亦在同日（2026-12-23）以代码指纹 `09a6619d8a03`（含 `6fc0c636` 工具搜索/断点续读修复）复跑了 12-07 试跑的 3 题子集（`psf__requests-1142`、`pallets__flask-5014`、`pytest-dev__pytest-10051`，`deepseek/deepseek-v4-pro`，`480s`）：
- **官方补丁通过**：`3/3 → 3/3`；**480s 限时交付**：`2/3 → 3/3`（`pytest-10051` 由 481.2s 超时变为 343.4s 正常交付，不再遗留 `repro_caplog.py`）；
- **文件与搜索工具**：`Glob` 23 次、`Grep` 16 次、`ReadFile` 31 次、`EditFile` 7 次、`Diff` 4 次全部 **0 失败**，Path Validity `91.4% → 100.0%`，Schema Valid `97.4% → 100.0%`，Wasted Step `6.7% → 3.44%`；
- **Token 与费用**：Known Tokens `3,828,975+ → 2,991,389`（`-21.9%+`），Prompt Cache `89.3% → 96.53%`，高峰价表估算 `\$0.9126+ → \$0.5210`（`-42.9%+`），实扣人民币 `¥2.21`。需注意 12-07 使用 PostgreSQL 存储而 12-23 复跑使用内存隔离存储，存储差异贡献了部分耗时缩短。

---

## 5. 原始产物位置（本地忽略目录）

- 30 题基线（2026-12-12）：`.cogent/evals/flash30-20261211/report.md`、`results.json`
- 30 题优化后（2026-12-23）：`.cogent/evals/flash30-opt-20261223/comparison.json`、`balances.jsonl`、`runs/`、`official/`
- 3 题复跑（2026-12-23）：`.cogent/evals/pilot3-retest-20261223/run_out/report.json`、`official_eval/merged_report.json`
