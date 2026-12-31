# SWE-bench 3D Evaluation Guide

本目录包含 Cogent 的 SWE-bench 评测配置、离线回归样板集与使用说明。完整架构和指标口径见 [SWE-bench 三维度评测设计方案](../../docs/plans/swebench-evaluation-design-2026-12-07.md)。

## 三个评测维度

1. **结果评测（Outcome）**：7 级结果漏斗（执行完成 → 非空补丁 → 干净应用 → 测试防篡改与收集 → `FAIL_TO_PASS` → `PASS_TO_PASS` → `resolved`）、失败归因分桶、计划分母交付率（`delivery_resolved_rate`）、评分覆盖率、`pass@k` / `pass^k` 与 Gold Patch 文件定位对齐诊断。
2. **轨迹评测（Trajectory）**：
   - **工具选择**：语义角色分布（`locate` / `read` / `edit` / `verify`）、执行成功率、有效工具占比、反模式计数（Shell 绕过专用工具、盲改、越权调用）。
   - **参数评测**：Schema 合法率、路径安全率、`EditFile` 匹配成功率、目标未找到/Shell 语法错误统计、相对 Gold Patch 文件的读取/编辑定位 Recall & Precision。
   - **执行路径**包括 SWE 阶段序列、先读后改率、改前复现、末次编辑后验证尝试、无效动作和循环。旧 `final_edit_verified` 按命令推断尝试，无法证明测试通过或覆盖最终版本。
3. **性能评测（Performance）**：
   - **Token**：全 attempt（含失败重试）分项统计（Input / Cached Input / Output / Thoughts / Total）、Prompt Cache 命中率、失败重试 Token 占比、单轮峰值输入 Token、`tokens_per_resolved_task`。
   - **Latency**：E2E 挂钟耗时、LLM 调用分布、流式 TTFT、工具按角色分段耗时、平台编排开销、独立 Verifier 耗时（严格分离）及带 `sample_count` 的 p50/p90/p95。
   - **Cost**：基于显式版本化价表（[price_table.json](../../ai_agent_platform/evaluation/price_table.json)，可通过 `GET /api/v1/evals/pricing` 查询）估算分项 USD，支持外部真实账单覆盖（`billing_actual`）；未命中价表或缺失分项 Token 时严格输出 `null`，不填零；单列 `cost_per_resolved_task_usd`。

## 常用命令

### 1. 校验离线样板集 Oracle

确认基线代码在 `FAIL_TO_PASS` 上全失败、`PASS_TO_PASS` 上全通过，而参考 Gold Patch 全部解决：

```bash
.venv/bin/python evals/run_swebench_evals.py verify-oracles
```

### 2. 离线端到端流程验证（Fake Provider + 本地隔离 Git/pytest Verifier）

```bash
.venv/bin/python evals/run_swebench_evals.py run \
  --dataset evals/swebench/sample_instances.json \
  --output /tmp/cogent-swebench-smoke \
  --provider fake \
  --model demo-stream-model \
  --verifier local_pytest
```

> 说明：内置 `sample_instances.json` 的 fake 运行只用于验证评测引擎、Git 隔离、补丁提取、防作弊 Verifier 与三维度报告流水线，**不代表**官方 SWE-bench 榜单成绩或真实模型能力。

### 3. 对接官方 SWE-bench Docker Harness（两阶段）

阶段一：在真实数据集（如 SWE-bench Lite / Verified 导出的 `.jsonl`）与本地仓库镜像上运行推理并导出标准 `predictions.jsonl`：

```bash
.venv/bin/python evals/run_swebench_evals.py run \
  --dataset /path/to/swebench_verified_subset.jsonl \
  --repo-mirrors-root /path/to/git-mirrors \
  --output /path/to/run_out \
  --provider <provider> \
  --model <model> \
  --verifier official_swebench
```

脚本会生成 `predictions.jsonl` 以及可直接执行的 `official_harness_command.json`（调用 `python -m swebench.harness.run_evaluation`）。

阶段二：在官方 Docker harness 执行完毕后，离线导入官方评估报告并追加版本化评分（不重跑模型）：

```bash
.venv/bin/python evals/run_swebench_evals.py verify \
  --run-dir /path/to/run_out \
  --dataset /path/to/swebench_verified_subset.jsonl \
  --verifier official_swebench --verifier-timeout 900 \
  --official-report /path/to/swebench_eval_report.json
```

每次推理使用新目录。`verify` 校验冻结的 manifest 与 trial 哈希，在 `trials/*.grades.jsonl` 追加评分，将报告写入 `regrades/<report_hash>/report.json` 和同目录的 `report.md`，保留初始报告。官方报告按题号关联，导入前须核对提交的补丁和题目基线。多次重复时按 `rep-1/`、`rep-2/` 等分目录导出独立预测和命令。依次使用 `--official-report rep-1/official.json --official-report rep-2/official.json` 导入，每轮对应一份文件。导入时填写实际使用的验收时限，它与推理时限分开统计。

### 4. 改后验证 B/C 配对

在同一份推理代码、镜像与公开输入上，分别用 `observe`（B）和 `enforce`（C）执行阶段一。下面以单个 worker 为例。模型凭据沿用进程配置。只将题面和公开基线交给推理容器，可信测试与参考补丁留给独立验收。

```bash
for mode in observe enforce
do
  .venv/bin/python evals/run_swebench_evals.py run \
    --dataset "$PUBLIC_INPUT" --repo-mirrors-root "$MIRRORS" \
    --output "$OUTPUT/$mode" --provider deepseek --model deepseek-flash \
    --profile locked --case-timeout 480 --repetitions 1 \
    --post-edit-verification "$mode" --batch-concurrency 1 \
    --runtime-image-digest "$IMAGE_DIGEST" \
    --verifier official_swebench --verifier-timeout 900
done
```

默认 `off`，独立于在线服务开关。`observe` 仅记录证据与模拟决策。`enforce` 允许在既有执行权限和预算内请求复查。未选预置镜像的 CLI 不自动采集源码来源，单凭退出码 0 不能给出强通过。`--no-shell-approvals` 同时关闭主动复查权限。`--batch-concurrency` 与 `--runtime-image-digest` 记录外部调度和镜像信息，实际并发、镜像固定和隔离由启动器负责。多 worker 实验按题号交替先跑 B 或 C。

两组分别完成阶段二后，用 `verify` 返回的报告路径比较。差值方向为 C 减 B。

```bash
.venv/bin/python evals/run_swebench_evals.py compare \
  --current "$ENFORCE_REPORT" --reference "$OBSERVE_REPORT" \
  --json-output "$OUTPUT/comparison.json"
```

对比检查数据集、题号、重复次数、模型与路由、时限、并发、权限、价表、策略参数、分类器、提示版本、源码、已记录的镜像和评分环境。除策略模式外，配置漂移、缺题或交付评分不完整会令比较返回 `incomparable`。效率对比沿用双方均解决的子集。

`verification_v1` 按题号与重复序号列出新增交付、回退和新增超时，另计全体试验的 Token、费用、延时与每次成功交付成本，并在 `verification-v2` 下单独统计可追踪干预任务数、干预后源码变更率与干预后同目标修复率（旧产物保持未知，不混算自发修复）。正常限时完成、满足路由约束且独立验收通过才计入交付。异常结束仍可独立评分补丁，`patch_scoring_complete` 标记补丁评分是否齐全。检查 `patch_missing`、`unknown` 和 `capture` 后再解释结果。旧产物缺失的本地证据保持未知，分母为零或用量缺失时对应比率或总额保留 `null`，报告显示 N/A。见 [PR4 实验记录](../../docs/verification/post-edit-verification-pr4-2026-12-30.md)。

### 5. 预置环境 D/E 配对

适用范围见 [baselines.json](environments/baselines.json)。每个仓库只用一条公开冒烟命令，清单按完整 Git 提交区分 `dev` 与 `holdout`。新增基线需先复核版本和依赖兼容性。不要从题面、待测仓库或模型输出加载镜像清单。

#### 准备镜像

在可信宿主上准备 Docker 和 Python 3.11。下面的下载步骤需要联网。构建只把锁定的 wheel、Dockerfile、锁文件与采集脚本送给本机 Docker。镜像使用 Python 3.9 兼容这些历史版本，不用作应用服务。两份依赖锁都带文件哈希。

```bash
ROOT="$PWD/.cogent/evals/pr5-local"
ENV_DIR=evals/swebench/environments
mkdir -p "$ROOT/wheels"
docker pull python:3.9-slim@sha256:2d97f6910b16bd338d3060f261f53f144965f755599aab1acda1e13cf1731b1b
.venv/bin/python -m pip download --only-binary=:all: --no-deps --require-hashes \
  --dest "$ROOT/wheels" -r "$ENV_DIR/django.lock" -r "$ENV_DIR/sympy.lock"
.venv/bin/python "$ENV_DIR/build.py" --wheels "$ROOT/wheels" --output "$ROOT/images.json"
```

镜像 ID 由本机构建输出。保存好这份清单并限制写入权限。运行器核对本机完整 ID、构建配方标签、平台与容器内依赖锁。标签只用于发现配置漂移，信任来自操作者审核和固定的镜像 ID。评测时不自动拉取或安装依赖，预检失败后修正环境并选择新输出目录。

#### 预检与运行

`PUBLIC_INPUT` 指向公开输入 JSONL。每行提供 `instance_id`、`repo`、`base_commit`、`version` 和 `problem_statement`，用 `"FAIL_TO_PASS":["withheld_from_inference"]` 满足通用读取器的非空校验。设置本地 `repo_path` 或通过 `MIRRORS` 提供按仓库命名的 Git 镜像。单题镜像只应包含对应公开基线。不要把评分数据挂载给 Agent。

```bash
.venv/bin/python evals/run_swebench_evals.py run \
  --dataset "$PUBLIC_INPUT" --repo-mirrors-root "$MIRRORS" \
  --verification-images "$ROOT/images.json" --preflight-only --output "$ROOT/check"
```

预检不初始化模型。每个分组在 `<输出>/<划分>/<仓库>/preflight.json` 写入结果和准备耗时。导入须来自 `/workspace`，公开测试必须成功并实际调用指定模块。只挂载执行副本，禁网、根文件系统只读、无 Docker socket，限制资源。普通运行也会在推理前重新预检，测试和容器启动时间计入任务预算。

下方示例使用已配置 Flash 模型的宿主，会计费。D 为 observe，E 为 enforce。多组数据按仓库镜像与划分启动独立子进程，写入 `<输出>/<划分>/<仓库>/`。单组正式运行直接写入 `--output`。需要交替运行次序时，外部调度器按题调用同一命令，另加 `--instance-ids` 和独立目录。两组务必使用相同的并发上限与任务集。开发集和留出集应分批运行。

```bash
for mode in observe enforce
do
  .venv/bin/python evals/run_swebench_evals.py run \
    --dataset "$PUBLIC_INPUT" --repo-mirrors-root "$MIRRORS" \
    --verification-images "$ROOT/images.json" --post-edit-verification "$mode" \
    --provider deepseek --model deepseek-flash --profile locked \
    --case-timeout 480 --verifier official_swebench --verifier-timeout 900 \
    --output "$ROOT/$mode"
done
```

预置环境只允许 `observe` 或 `enforce`，禁用 hints，独立评分用 `official_swebench` 或先以 `none` 导出结果。公开源码的同进程调用记录进入 `verification_v1.evidence[].called_from`。当前覆盖 `pytest`、`python -m pytest`、`python -m unittest` 和 Django 的 `tests/runtests.py` 等入口。采集最多跟踪 16 个 Python 源文件。仅导入、子进程内调用、跳过或预期失败、输出截断、改过的测试入口以及无法核实的版本均不足以证明目标通过。过滤条件参与失败目标的身份匹配。测试跑过模块中的函数也无法证明覆盖了所有修改行。

#### 汇总与复跑

逐组按第 3 节验收冻结的预测，所有组使用同一份独立评分数据和默认价表。单组可直接执行第 4 节的 `compare`。跨组时，每种模式、每个划分分别合并，输入完整的计划题号，使用新目录。合并校验来源报告哈希、组间配置和预检基线，按 trial 重新计算指标。对比仍要求两组逐题镜像和预检证据相同。

```bash
.venv/bin/python evals/run_swebench_evals.py merge-prepared \
  --reports "$DJANGO_REPORT" "$SYMPY_REPORT" \
  --instance-ids "$DJANGO_ID" "$SYMPY_ID" --output "$ROOT/pooled-observe"
```

运行真实容器回归测试时，`COGENT_TEST_DJANGO_MIRROR` 指向包含清单第一份 Django 开发基线的本地 Git 镜像。以下测试使用脚本模型，不消耗 API 额度。

```bash
COGENT_TEST_VERIFICATION_IMAGES="$ROOT/images.json" \
COGENT_TEST_DJANGO_MIRROR="$MIRRORS/django__django" \
.venv/bin/python -m pytest -q tests/test_verification_environment.py
```

[PR5 真实模型实验和判读边界](../../docs/verification/post-edit-verification-pr5-2026-12-31.md) · [PR6 引导优化与归因复测](../../docs/verification/post-edit-verification-pr6-2026-12-31.md)
