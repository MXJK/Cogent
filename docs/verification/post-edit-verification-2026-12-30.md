# 改后验证与自主纠错 · PR 1–3 本地验收

2026-12-30 · [设计](../plans/post-edit-verification-and-repair-2026-12-30.md) · [实现](../../ai_agent_platform/cogent/verification/) · [端到端测试](../../tests/test_cogent_verification_loop.py)

## 复跑方式

在仓库根目录使用项目虚拟环境。测试只在 pytest 临时目录创建仓库、执行副本和 SQLite 状态。无需外部模型、网络下载或官方镜像。真实进程用例需要系统允许启动本机沙箱，macOS 上嵌套的 sandbox-exec 可能被外层沙箱禁止。启动失败不能计为目标测试失败或修复成功。

```sh
.venv/bin/python -m pytest -q tests/test_verification_evidence.py tests/test_cogent_verification_recovery.py tests/test_cogent_verification_loop.py
```

本次运行新增的 41 个测试均通过。全套 pytest 通过 1,098 项、跳过 12 项，另有 117 个子测试通过。Starlette 测试客户端报告一条 AnyIO 弃用警告。完整运行在外层沙箱之外进行，保留项目自身的命令审批和沙箱。编译检查通过。手册校验覆盖 24 份 Markdown 和 55 项能力，提示部分映射的证据文件相对指定提交已变更，未重置证据基准。

## 实测路径

用项目的 SWE-bench 离线样例 mini-calc 初始化临时 Git 仓库，基线增加一条可见的 unittest。它检查实际导入的 pricing 模块就在当前副本里，并断言 10 元商品打 150% 折后价格最低为 0。测试宿主固定该入口的 argv、测试文件哈希和源路径。Fake LLM 仅决定工具调用和回答。真实 QueryService、审批、EditFile、沙箱、Python 解释器、补丁导出与隔离的 local_pytest 评分器均参加运行。

第一次补丁只处理负数输入，遗漏折扣上限。模型先回答已经完成。主动模式撤回临时回答并要求相关检查。第一轮测试进程在 r1 返回 1，观察到 `-5.0 != 0`。脚本只在收到真实断言失败后才提出第二次编辑，在 r2 重跑同一测试，退出码为 0。最终补丁只涉及 pricing.py，独立评分检查新增目标与既有行为。

| 场景 | 主模型请求 | 主动退回 | 运行时证据 | 独立本地验收 |
|---|---:|---:|---|---|
| off，提前交卷 | 3 | 0 | 无新事件 | 未解决 |
| observe，同样的模型决策 | 3 | 0 | 记录建议检查 | 未解决 |
| enforce，看到断言后自行修复 | 7 | 1 | r1 失败，r2 通过 | 解决 |
| enforce，模型在断言失败后又准备交卷 | 8 | 2 | 第二次要求修复并复测 | 解决 |
| enforce，首次修改即正确且主动测试 | 4 | 0 | 来源和测试均匹配 | 解决 |
| 同样的正确补丁，宿主未提供来源证明 | 4 | 0 | limited | 解决 |

每一行都是同一个受控任务的脚本路径。它们证明状态机能处理不同决策，不提供真实模型提升幅度，也不能合并成六道 SWE-bench 成绩。实验没有调用付费模型、没有重跑 30 题推理或官方 Docker 验收。

## 恢复与保护边界

- [SQLite 恢复测试](../../tests/test_cogent_verification_recovery.py)重新打开 Run 数据库并复用测试中的执行工作区，覆盖工具结果先落库、反馈快照提交和临时回答重置后三个故障点。断言写文件只执行一次、消息配对、只出现一次验证重置、沿用初始预算。已发起且无持久结果的写入必须 blocked。
- [证据测试](../../tests/test_verification_evidence.py)覆盖环境问题、收集失败、静态检查、命令写文件、同版偶然通过、修改测试、无关复测、预算与证据缺失。无可信来源时不授予强通过。
- 以下为 PR 1–3 的历史边界。后续交付与评测接入见 [PR4](post-edit-verification-pr4-2026-12-30.md)。首版只给宿主注入的策略和测试使用。运行时默认 off。没有改动普通产品的 ChangeSet 判定、completion_contract、前端和评测 CLI。强证据只覆盖显式固定的测试入口，不代表支持任意仓库的自动来源探测。

## 只读回放旧轨迹

本机 12 月 23 日的 30 份 Flash 产物全部包含成功的显式编辑。按最后一次成功编辑后的实际命令统计，分类器识别到 16 次直接测试入口调用，其中 8 次环境错误、5 次收集错误、2 次未知、1 次命令通过。还记录了 11 次静态检查通过。次数按命令计，单题可能多次调用。内联脚本单列，历史日志无法补齐工作区版本和导入证明。这里不重写原有指标或产物。

```python
from pathlib import Path
from collections import Counter
import json
from ai_agent_platform.evaluation.trajectory import RunObservation
from ai_agent_platform.evaluation.verification_replay import replay_verification
r = Path(".cogent/evals/flash30-opt-20261223")
reports = Counter()
for p in sorted(r.glob("runs/*/trials/*.artifact.json")):
    data = json.loads(p.read_text())
    obs = RunObservation.from_run_status(data["instance_id"], data["status_body"])
    checks = replay_verification(obs)
    reports["trials"] += 1
    reports["edited"] += checks["edited"]
    reports["without_attempt"] += not checks["attempts"]
    reports.update(checks["attempts"])
print(dict(reports))
```
