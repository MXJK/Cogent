# SWE-bench 三维度评测真实模型试跑验收记录（2026-12-07）

日期：2026-12-07（Asia/Hong_Kong）

定位：基于官方 `SWE-bench/SWE-bench_Verified`（3 题轻量子集）+ 真实模型 `deepseek/deepseek-v4-pro` + 官方 `swebench==5.0.2` Docker 容器的端到端三维度实测记录。

> **结论边界**：本记录为 **3 题受控小子集试跑（pilot）**，用于验证真实开源仓库推理、官方 Docker 验收与三维度指标采集闭环，**不代表** 500 题全量 `SWE-bench_Verified` 榜单成绩。

---

## 1. 实验条件（Experiment Manifest）

- **Run ID**: `swebench_6c8c99e5f2e4`（Report Hash: `7c7f170082f905dc`）
- **Provider / Model**: `deepseek` / `deepseek-v4-pro`（通过运行中 Compose 栈的 PostgreSQL Model Registry 与加密 Secret Store 调用，`profile=locked`，3 题实际路由均为 `matched`）
- **数据集子集**: 官方 `SWE-bench_Verified` `test` split 中选取 3 个不同轻量仓库的首条实例：
  1. `psf__requests-1142` (`psf/requests` @ `22623bd8c2`)
  2. `pallets__flask-5014` (`pallets/flask` @ `7ee9ceb71e`)
  3. `pytest-dev__pytest-10051` (`pytest-dev/pytest` @ `aa55975c7d`)
- **超时与预算配置**: `case_timeout=480s`、`repetitions=1`、`max_cost_usd_budget=3.0`
- **验收环境**: 官方 `swebench==5.0.2`（`swebench.harness.run_evaluation`，`SWE-bench/SWE-bench_Verified`，`--platform linux/amd64` Docker 容器，验收完成后已清理 3 个临时镜像）
- **价表版本**: `price_table_version=2026-12-07.v1`（按 DeepSeek 高峰时段单价保守估算：input \$1.32/1M、cached input \$0.044/1M、output/thoughts \$3.96/1M；非高峰时段实际账单为半价）

---

## 2. 三维度实测结果

### 2.1 结果评测（Outcome Evaluation）

- **官方 Docker Harness 补丁解决数**：**3 / 3（100%）**
  - `psf__requests-1142`: `patch_applied=True`、`FAIL_TO_PASS` 1/1、`PASS_TO_PASS` 5/5 → **resolved**
  - `pallets__flask-5014`: `patch_applied=True`、`FAIL_TO_PASS` 1/1、`PASS_TO_PASS` 59/59 → **resolved**
  - `pytest-dev__pytest-10051`: 官方 Docker 对超时前落盘补丁的独立验收为 `patch_applied=True`、`FAIL_TO_PASS` 1/1、`PASS_TO_PASS` 15/15（补丁语义正确）
- **平台严格交付口径（含超时约束）**：
  - **Delivery Resolved Rate / Budgeted Resolved Rate**: **2 / 3（66.7%）**（`scoring_coverage=100%`）
  - **Failure Buckets**: `{"resolved": 2, "agent_timeout": 1}`
  - 说明：`pytest-dev__pytest-10051` 在 480s 截止时仍处于第 45 轮调用，严格按 `agent_timeout` 记为未按时交付；把“补丁在官方容器能否通过测试”与“是否在时间预算内完成交付”分开呈现，避免超时问题被掩盖。
- **Gold Patch 文件定位对齐**：平均 Recall **100.0%**，平均 Precision **58.3%**（`psf__requests-1142` 精确命中单文件 `requests/models.py`；`pallets__flask-5014` 额外补充了合理单测 `tests/test_blueprints.py`；`pytest-dev__pytest-10051` 额外遗留了临时复现脚本 `repro_caplog.py` 与 changelog）。

### 2.2 轨迹评测（Trajectory Evaluation）

| 子维度 | 指标 | 实测值 |
| --- | --- | --- |
| **工具选择** | 平均执行步数 / 执行成功率 | 38.0 步 / 94.7% |
| **工具选择** | Effective Tool Ratio | 93.3% |
| **工具选择** | Shell 绕过文件工具 / 盲改 / 越权执行 | 0 / 0 / 0 |
| **参数评测** | Schema Valid Rate / Path Validity Rate | 97.4% / 91.4% |
| **参数评测** | `EditFile` 匹配成功率 | 100.0% |
| **参数评测** | Read 文件定位 Recall / Precision | 100.0% / 18.1% |
| **执行路径** | Read-Before-Edit Rate | 100.0% |
| **执行路径** | Invalid Action Rate / Wasted Step Ratio | 0.0% / 6.7% |
| **执行路径** | Path Adherence Score（非门禁诊断） | 80.0% |

### 2.3 性能评测（Performance Evaluation）

| 实例 | 状态 | 步数 | Known Total Tokens | Cache 命中率 | E2E 耗时 | LLM / Tool / Overhead 占比 | TTFT p50 | 估算 Agent USD（高峰价表） |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `psf__requests-1142` | `resolved` | 26 | 384,495（含 4,390 thoughts） | 82.9% | 157.4 s | 89.5% / 0.7% / 9.8% | 3.56 s | \$0.1431 |
| `pallets__flask-5014` | `resolved` | 40 | 1,215,438（含 4,888 thoughts） | 87.6% | 243.8 s | 75.5% / 6.8% / 17.7% | 4.07 s | \$0.2947 |
| `pytest-dev__pytest-10051` | `agent_timeout`（官方补丁通过） | 48 | 2,229,042（+1 中断 attempt） | 91.3% | 481.2 s | 82.4% / 2.1% / 15.5% | N/A | 已知部分 \$0.4747（精确值 `null`） |
| **汇总** | **官方 3/3；严口径交付 2/3** | 均值 38.0 | **3,828,975**（known） | **89.3%** | p50 243.8 s | — | 均值 3.81 s | 已知合计约 **\$0.9126**（`partial_estimate`） |

---

## 3. 真实试跑暴露并已修复的工程问题

首轮试跑直接暴露了 3 个仅在真实开源仓库与并行批处理场景下才会触发的 Harness 缺陷，均已修复并补齐回归单测（`tests/test_eval_swebench.py::test_real_run_regressions_cogent_exclusion_batch_approval_and_grep_dot`）：

1. **`.cogent/file-history/` 泄漏进 `git diff`**：`_is_ignored_untracked` 原使用 `.lstrip("./")` 误剥离了 `.cogent/` 的前导点，导致文件历史二进制快照被 `git add -N` 纳入补丁，引发 `UnicodeDecodeError` 与 1.4MB 补丁膨胀。已改为严格去除 `./` 前缀，并在 `git diff` 增加 `:(exclude).cogent` 双重防线与 `errors="replace"` 容错解码。
2. **并行工具批处理审批误拒只读工具**：模型单轮并发调用 `['Bash', 'Glob', 'Glob']` 时整批送审，自动审批器原未放行同批只读工具导致 `blocked`。已放行同批安全路径的只读工具（`ReadFile`/`Grep`/`Glob`/`Diff`）。
3. **`Grep(path=".")` 与 `Diff` 工具诊断校准**：放行 `path="."` 仓库根目录搜索，并将 `Diff` 归入 `verify` 角色。
4. **平台可优化项（供后续迭代）**：
   - `orchestration_overhead_ms` 占端到端耗时 9.8%–17.7%（主要来自轮询审批检查点与事件持久化开销），后续可通过事件推送/免轮询审批通道压缩。
   - `pytest-dev__pytest-10051` 在最终补丁中遗留了临时复现文件 `repro_caplog.py`，后续可在 Prompt 或交付前钩子中提示清理未追踪临时脚本。
