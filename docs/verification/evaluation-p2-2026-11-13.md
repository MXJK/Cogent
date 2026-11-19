# P2 评测执行与证据验证

日期为 2026-11-13（Asia/Hong_Kong）。在已有 P1 工作树上实施。L1 保留 evaluator 3.0 和
`cogent_trajectory_v4`，应用内报告升至 schema 3。验收使用本地 fixture 和可控假 Provider。

| 场景 | 验收 |
| --- | --- |
| A10 | 锁定 profile 验证实际路由，偏离与未知分别记录；容错 profile 单独报告 |
| A11–A12 | 更换当前基线后，历史快照、差值和预警一致；主动比较从指定参照重算；空指标保持未测量 |
| A13 | 取消与到期请求穿透 Agent；持有执行 lease 时保留现场，结束后清理；孤立作业恢复为 interrupted |
| A14 | 每个 trial 重新 materialize fixture；第一题的写入不传给第二题 |
| A15 | 旧产物的当前 grader 版本重评不调用模型，原 GradeReport 与 artifact 保留 |
| A16 | 同一生成证据可更换评分标签；问题或 fixture 内容变化会拒绝 replay |
| A19–A20 | 可测失败 attempt 用量参与累计，缺用量时保留 null；legacy、缺证据及脱敏影响评分时标记原因 |

离线探针见 [P2 应用内验收](../../tests/test_eval_p2.py)、
[RAG replay 验收](../../tests/test_rag_answer_evals.py) 与 [差值探针](../../tests/test_eval_p0_ui.mjs)。

## PostgreSQL 迁移与回滚

[0029](../../migrations/versions/20261113_0029_eval_trials.py) 增加 job 检查点、取消标记、
artifact/grade 表，并使 `eval_runs.total_tokens` 支持 NULL。已有记录不回填生成证据，
旧报告仍可读取。PostgreSQL session advisory lock 负责评测作业互斥，底层 Agent Run
lease 确认是否仍有 worker 在执行。运行评测的实例需要共享相同的持久 Agent/Workspace
存储及 fixture、execution workspace 路径。默认内存 Eval store 的记录仅在当前进程保留。

升级应先备份并停写 Eval，再由人工执行 0029。降级目标为 `20260903_0028`。降级会
删除 P2 artifact、grade 与 job 检查点，并把 NULL token 列恢复为 0。降级前需完成清理
并导出须保留的 P2 产物；旧代码读取旧列。真实数据库迁移与回滚需单独授权执行。

## 范围

单 case 和整套预算为 wall-clock。单次 Provider 请求由底层连接超时约束，Eval 停止边界
阻止新工具或新模型 attempt。正在执行的同步 Provider 调用可能继续到返回或自身超时，
此时 Eval 暴露未确认终止和进行中 attempt。无确认时工作区保留，重启、下一次提交或
清理 API 会重新尝试。Provider 未返回的用量保持 unknown；金额、真实账单与跨主机调度
未纳入本次验收。

修改型任务产物可保存本地 patch 与文件 hash，缺少事件时文件状态或任务 oracle 时返回
`not_regradable`。RAG Hybrid 文件排名模式继续展开完整 fixture 文件，真实 chunk
验证和修改任务 oracle 属于 P3。没有启动付费实验。

## 命令结果

| 命令或检查 | 结果 |
| --- | --- |
| `.venv/bin/python -m pytest -q` | 929 passed、12 skipped、108 subtests passed。默认沙箱仅 HTTP Hook 绑定 `127.0.0.1` 失败，允许本机回环后全量通过 |
| `.venv/bin/python -m pytest -q tests/test_eval_p2.py tests/test_rag_answer_evals.py tests/test_eval_p1_semantics.py` | 40 passed，包含 SQLite Agent lease、运行中的 Provider 和有/无用量的失败 attempt |
| `.venv/bin/python -m compileall ai_agent_platform tests evals` | 通过 |
| `.venv/bin/python INTERVIEW_NOTES/validate.py` | 24 个 Markdown 文件、50 项能力通过结构检查；保留相对历史提交的证据变更提示 |
| `npm run build`、`npm test`（frontend） | TypeScript 与生产构建通过；20 项前端测试通过；Vite 提示入口包超过 500 kB |
| `node tests/test_eval_p0_ui.mjs` | 缺失差值、错误转义及取消/超时/中断的终止状态通过 |
| `.venv/bin/python evals/run_evals.py` | L0 4/4 |
| `.venv/bin/python evals/run_trajectory_evals.py` | L1 8/8，注入故障后工具进展率 1.0 |
| `.venv/bin/python evals/run_rag_evals.py` | deterministic 30 题诊断完成 |
| RAG 答案 CLI replay | 以本地 fake generation 报告重评 1 题，输出写入新文件 |
| Alembic `heads`、0029 升降级 `--sql` | 0029 为唯一 head，离线 SQL 生成通过；真实 PostgreSQL 执行未验证 |
| `git diff --check` | 通过 |
