# Cogent

**本地优先的 Coding Agent 工作台，让代码任务的执行、审批与回溯集中在同一个地方。**

**简体中文** · [English](README.en.md)

[页面预览](#页面预览) · [核心能力](#核心能力) · [快速开始](#快速开始) · [系统架构](#系统架构) · [开发与验证](#开发与验证)

Cogent 面向受信任的代码仓库，提供从理解项目、执行工具到审阅变更的完整工作流。
Web 工作台与终端客户端连接同一个服务，Python SDK 复用 QueryService；任务以持久化 Run
记录执行状态、工具结果和审批过程。知识库 RAG 独立提供文档摄取、检索与引用。

`v0.2.0` · `Python 3.10+ / FastAPI` · `React / TypeScript / Vite` · `PostgreSQL / Qdrant`

Web 工作台默认使用简体中文。打开侧栏顶部的地球图标菜单，选择 **English** 即可切换为英文。切换会重新加载当前页面，浏览器会记住选择并恢复对话输入框草稿。

## 页面预览

**对话与执行详情** — 在同一工作台中选择模型和权限，查看任务状态、变更、Trace 与上下文。

![Cogent 深色工作台：对话、权限选择与当前 Run 的 Trace](docs/images/workbench-dark.png)

<details>
<summary><strong>查看更多页面：浅色工作台、模型管理、知识库</strong></summary>

### 浅色工作台

支持深色、浅色与跟随系统；宽屏使用分栏布局，窄屏导航与详情收进抽屉。

![Cogent 浅色工作台](docs/images/workbench-light.png)

### 模型管理

集中维护 Provider 连接与模型目录；凭据写入 Secret Store，页面不回显密钥。

![Cogent 模型管理：Provider 连接与配置入口](docs/images/models.png)

### 知识库

按知识库管理文档，查看索引状态、分块与元数据，并进入检索问答。

![Cogent 知识库：文档列表与索引状态](docs/images/knowledge-base.png)

</details>

> 截图来自实际前端的隔离本地演示环境，使用 fake provider 与本地 embedding；
> 模型回复和用量仅为演示，不代表真实模型质量或性能。采集方式见[截图说明](docs/images/README.md)。

## 核心能力

| 能力 | 提供什么 |
| --- | --- |
| **可恢复的任务执行** | 运行中按 Enter 可追加要求，多条消息按接收顺序进入当前任务的下一轮模型调用。暂停按钮独立可用，原生模型流会关闭，已开始的工具执行组结束后暂停；点击继续可恢复同一 Run。支持审批、追问、取消、上下文压缩与重启恢复。 |
| **受控的代码操作** | 工作区限定的读取、搜索、补丁、写入和命令工具；通过权限模式、审批、ChangeSet 与文件历史审阅和回退变更。 |
| **统一模型管理** | 管理 OpenAI、DeepSeek、Anthropic、Google、智谱 GLM、MiniMax、豆包连接及模型，支持自动路由与手动选择。 |
| **多 Agent 协作** | Subagent、Agent Teams、共享任务与邮箱；后台及团队任务可使用独立 Git worktree，结果回到 lead Run。 |
| **工具与扩展** | MCP 工具、项目/用户级 Skill 与 slash command 共用权限链；可配置生命周期 Hook，执行提示注入、命令、HTTP 通知或工具拒绝。 |
| **上下文与记忆** | 分层项目指令、Markdown 用户/项目记忆、会话恢复及 Token 预算；长期文件记忆与会话记录各有明确边界。 |
| **独立 RAG** | 文档摄取、混合检索、引用与评测独立于 Coding Agent 上下文，使用单独的知识库管理入口。 |
| **执行可观测性** | 当前 Run 详情、完整 Trace 审计与用量账本，支持从界面回看执行过程；评测通过后端 API 与 CLI 运行。 |
| **原生多租户与 MaaS** | 可选 `tenant_token` 认证、租户级模型/工作区/会话/Run/记忆隔离，以及基于双副本内部 Go 网关的跨副本 Redis 准入、P2C 调度、健康摘除与幂等计量。 |

在仓库子目录中，`Glob` 支持等价的相对路径，`Grep` 的 `include` 可相对搜索目录或工作区根目录匹配，`build/` 等忽略目录仍会被排除。分段读取源码时，将 `ReadFile` 返回的 `next_char_offset` 原样作为下次调用的 `char_offset`，即可从首个未读字符继续，包括被截断的行尾。读到文件末尾时该值为 `null`。

## 快速开始

需要 Docker Desktop 或兼容的 Docker Compose 环境。以下命令在仓库根目录执行。

### 1. 准备配置与工作区

```bash
cp -n .env.example .env
mkdir -p workspaces
```

将要操作的可信仓库放入 `workspaces/`，或在 `.env` 中把 `WORKSPACE_HOST_PATH` 改为已有
代码目录的绝对路径。该目录在容器中统一映射为 `/workspaces`。

### 2. 启动服务

```bash
docker compose -f docker-compose.yml up -d --build
docker compose -f docker-compose.yml ps
```

打开 [http://127.0.0.1:8000](http://127.0.0.1:8000)。首次启动会执行数据库迁移；
已有安装升级前请先阅读[备份与迁移说明](docs/reference.zh-CN.md#存储与数据库迁移)。

### 3. 发起第一个任务

1. 在侧栏 **模型** 中保存 Provider 连接，注册并启用支持工具调用的模型。
2. 点击顶部工作区入口，登记 `/workspaces` 下的项目目录。
3. 新建会话，选择工作区，保持默认的“逐次确认”权限模式。
4. 发送“阅读 README，解释项目入口与主要模块”；遇到审批时审阅具体操作后再确认。

点击输入框上方的模型名称或“运行配置”，可在同一面板内设置自动路由、手动首选模型和
“不可用时自动切换”。模型列表沿用工作台深浅色主题；窄屏面板对齐输入框，列表可滚动。

Compose 将宿主机 `~/.cogent` 挂载到容器，保留用户级记忆、Skills、Agent 定义和团队数据；
模型凭据加密存储于私有持久卷。完整配置见[技术参考](docs/reference.zh-CN.md)。

### 原生多租户与内部 Go MaaS 推理网关

启用 `AUTH_MODE=tenant_token` 与 `maas` Compose profile 后，平台管理员（`COGENT_ADMIN_TOKEN`）可在 Web 工作台「租户与 MaaS」页面或管理 API 中发布模型实例池、创建 Cogent 租户、分配可用 MaaS 模型与工作区角色、设置每租户限流配额并签发 `cgt_...` 租户凭证（数据库仅存 SHA-256 摘要，吊销即时生效）；各租户的会话、Run/Trace、文件记忆与用量严格隔离。两个 Go 网关副本仅在容器内网暴露 `POST /internal/v1/chat/completions`（通过 `X-Maas-Internal-Secret` 与 `X-Cogent-Tenant-ID` 鉴权，不向宿主机暴露推理端口），共享 Redis 原子执行每租户 RPM、预估 TPM 按实结算与带 TTL 的并发租约（Redis 不可用时推理 fail-closed 返回 `503`），支持默认 P2C（Envoy Least Request）与轮询（`round_robin`）调度、实例级连续失败摘除与单请求半开探测恢复、PostgreSQL 按请求与尝试幂等落账，并由 Cogent 控制面聚合网关健康与 Prometheus 0.0.4 指标。以下命令启动独立 2 内部网关 / 3 可控实例演示环境，运行多租户隔离、工作台计量、跨副本准入/故障回收与现场演示：

```bash
docker compose -p cogent-maas-demo -f docker-compose.yml -f examples/maas/compose.demo.yml --profile maas up -d --wait
.venv/bin/python examples/maas/tenant_demo.py
.venv/bin/python examples/maas/workbench_demo.py
.venv/bin/python examples/maas/admission_demo.py --compose-project cogent-maas-demo
.venv/bin/python examples/maas/live_demo.py
```

在本机 `18000` 端口打开工作台，点击顶栏身份胶囊输入管理员 Token（演示默认 `cogent-demo-admin-token-2026`）或签发的 `cgt_...` 租户凭证即可切换身份并查看实时配额与推理池状态。完整操作说明见[租户与 MaaS 指南](examples/maas/README.md)，本机协议夹具条件下的 RR vs P2C 对照压测、摘除恢复与原始数据见[调度与故障验收报告](docs/verification/maas-gateway-2026-12-02.md)。

## 终端使用

CLI 是同一后端的 HTTP/SSE 客户端，可使用 TUI、REPL 或单次输出模式。
先启动上述服务，再安装本地依赖：

```bash
uv sync
uv run cogent
uv run cogent --workspace-id <workspace-id> --permission-mode plan
uv run cogent --workspace-id <workspace-id> --print "解释这个项目的入口结构"
```

将 `<workspace-id>` 替换为已登记的工作区 ID。默认 API 地址为
`http://127.0.0.1:8000/api/v1`，可通过 `COGENT_API_URL` 或 `--api-url` 修改；当服务端启用 `AUTH_MODE=tenant_token` 时，可通过 `COGENT_API_KEY` 或 `--api-key` 传入租户 `cgt_...` 凭证或管理员 Token。

在 TUI 或 `uv run cogent repl` 中使用 `/models` 管理选模，使用 `/permissions` 切换下一次
Run 的权限模式；TUI 也支持 Shift+Tab。Provider API Key 统一在网页模型管理中录入。
完整命令与嵌入式 SDK 用法见[入口说明](docs/reference.zh-CN.md#clireplsdk-与进程入口)。

## 系统架构

```mermaid
flowchart LR
    Web[React 工作台] --> API[FastAPI · HTTP / SSE]
    CLI[终端 TUI / REPL] --> API
    API --> Query[QueryService]
    SDK[嵌入式 Agent SDK] --> Query
    Models -->|已发布 MaaS 模型| Go[内部 Go MaaS 数据面 · 双副本]
    Go --> Upstream[Chat Completions 实例池]
    Go --> Redis[(Redis · 租户准入 / 租约)]
    Go --> State
    Query --> Agent[CogentRuntime]
    Agent --> Tools[工作区工具 / MCP / Skills]
    Agent --> Models[模型路由 / Provider]
    Query --> State[(PostgreSQL · 租户 / Run / Session)]
    API --> RAG[独立 RAG 服务]
    RAG --> Vector[(Qdrant · 文档向量)]
```

FastAPI 同时托管静态前端与 API，生产运行不需要额外 Node 服务。官方 Compose 使用
PostgreSQL 保存结构化状态、Qdrant 保存知识库向量，后台任务使用 API 进程内有界队列。
本地开发另保留可选的单进程 SQLite profile。

| 目录 | 职责 |
| --- | --- |
| [`frontend/`](frontend/) | React 页面、组件、主题与领域控制器 |
| [`ai_agent_platform/`](ai_agent_platform/) | API、QueryService、Cogent 内核、原生多租户管理与模型/工具/RAG 集成 |
| [`maas-gateway/`](maas-gateway/) | 内部 Go MaaS 推理数据面（跨副本准入、P2C/RR 调度、健康摘除、计量与 Prometheus 指标） |
| [`tests/`](tests/) / [`evals/`](evals/) | 自动化测试与 Agent 评测 |
| [`migrations/`](migrations/) | 数据库版本与迁移 |
| [`docs/`](docs/) | 技术参考、架构、操作与验收记录 |

### 当前边界

- **默认单用户自托管，可选原生租户凭证模式。** 官方 Compose 仅发布宿主机 loopback（Go 网关仅在容器内网可达）；默认 `single_user` 面向本机单用户，启用 `AUTH_MODE=tenant_token` 后按租户 Token 隔离模型、工作区、会话、Run 与记忆，但不包含 TLS/OIDC 公网网关。
- **前端渐进迁移。** React 管理页面骨架、导航、主要列表和 Run 详情；聊天、审批、记忆与审计仍包含 JavaScript 领域控制器。
- **协作在单进程内运行。** 团队执行器不启动 tmux/iTerm2；worktree 用于子任务隔离，当前 Run 的执行根目录不在中途切换。
- **Trace 默认折叠连续的回答片段。** 右侧详情先折叠再取最近 100 条，完整审计先折叠再分页。
  审计可切换「原始事件」，按序查看持久化记录。首次打开仍获取完整历史，同一 Run 后续使用
  `after` 游标增量刷新。
- **验证结论按范围使用。** 离线与 fake-provider 验证不代表真实模型质量、生产容量或多实例容灾验收。

更多运行语义见[工作台与执行边界](docs/workbench.md)。

## 开发与验证

### 改后验证与自主纠错

服务器用 `COGENT_POST_EDIT_VERIFICATION` 设置新 Run 的策略。SWE-bench 单独用 `run --post-edit-verification off|observe|enforce`。两者默认 `off`。观察模式保留原回答和 ChangeSet 判定。启用 `enforce` 后，独立 `patch_only` 主任务可在结束前获得有限次测试或修复建议，所有实际调用仍走原审批与沙箱。

状态接口的 `result.completion_contract.verification` 保存当前版本、检查结果、未覆盖范围和干预次数。Web 和 TUI 在纠错模式展示终态摘要。此模式下只有当前改动被可信测试覆盖且导出内容一致，ChangeSet 才能标为 `passed`。其他有改动的结果为 `changes_ready`，仍可审核。独立评分单列补丁是否正确、是否按时交付。

SWE-bench 的 `--verification-images` 可选用本机预置的 Django、SymPy 测试镜像，范围限于[清单中的基线](evals/swebench/environments/baselines.json)。`--preflight-only` 在调用模型前单独检查导入位置、依赖锁、禁网和公开测试。正式评测在原有审批通过后，核对实际执行的源码与公开测试哈希。未取得来源证据时，命令成功也只能说明有限范围内的检查结果。`verification-v2` 在工作区快照中排序未改动公开测试候选、为单条失败提取受限定位与止损条件，并在评测报告中区分干预后源码变更与同目标修复；普通产品仍沿用宿主固定测试入口的机制。

[设计](docs/plans/post-edit-verification-and-repair-2026-12-30.md) · [确定性复跑](docs/verification/post-edit-verification-2026-12-30.md) · [PR4 对照与边界](docs/verification/post-edit-verification-pr4-2026-12-30.md) · [PR5 环境与留出集](docs/verification/post-edit-verification-pr5-2026-12-31.md) · [PR6 引导与归因](docs/verification/post-edit-verification-pr6-2026-12-31.md) · [评测命令](evals/swebench/README.md)

### 本地开发与回归检查

后端需要 Python 3.10+，前端构建需要 Node 22.18+。

```bash
uv sync
npm --prefix frontend ci
npm --prefix frontend run dev
# 后端需另行启动于 127.0.0.1:8000
# 前端开发地址：http://127.0.0.1:5173/static/
```

Vite 将 `/api` 代理至后端。构建写入 `ai_agent_platform/static/`，静态产物与源码一起维护；
后端本地配置见[技术参考](docs/reference.zh-CN.md#分层运行时配置)，组件与控制器边界见[前端说明](frontend/README.md)。
工具页的 Skill / MCP 列表通过文字状态标签显示状态，移除了会遮挡行首文字的旧卡片竖线。

```bash
(cd maas-gateway && go test -race ./...)
.venv/bin/python -m pytest -q
.venv/bin/python -m compileall ai_agent_platform tests evals
npm --prefix frontend run build
npm --prefix frontend test
node --test tests/test_chat_message_ui.mjs tests/test_model_config_dismiss.mjs tests/test_trace_audit_ui.mjs
docker compose --env-file .env.example config --quiet
git diff --check
```

本地维护面试手册时，另运行 `.venv/bin/python INTERVIEW_NOTES/validate.py`；
该手册由仓库忽略规则排除，不是公开 checkout 的必需文件。
前端等检查见[验证记录](docs/verification/readme-2026-11-07.md)。Python 两项历史失败的
复查见[2026-11-11 记录](docs/verification/evaluation-failures-2026-11-11.md)：HTTP Hook 集成测试
需要允许本机回环端口监听；符号链接测试已对齐读取层的异常契约并加强无副作用检查。

## 文档导航

| 文档 | 内容 |
| --- | --- |
| [完整技术参考](docs/reference.zh-CN.md) / [English reference](docs/reference.en.md) | 配置、API、权限、存储、迁移与运维 |
| [工作台与执行边界](docs/workbench.md) | 前端交互、Trace、Subagent 与 worktree 的详细语义 |
| [前端开发](frontend/README.md) | 构建、组件组织、DOM 所有权与测试 |
| [生命周期 Hook](docs/hooks.md) | 条件、动作、执行账本与恢复策略 |
| [推荐 MCP 配置](docs/reference.zh-CN.md#可选推荐-mcp-profile) | 可选调试工具、安装步骤与权限边界 |
| [Agent 评测](evals/README.md) | 评测运行与指标解释 |
| [P0 评测契约](evals/p0/CONTRACT.md) | L0 4 题/L1 8 题的行为与证据回归定位、逐题覆盖、指标边界及 P1 反例；不代表任务成功率 |
| [GitHub 评测方案调研](docs/research/agent-evaluation-github-2026-11-10.md) | 9 个仓库的评测实践、固定版本源码与适用边界 |
| [评测分步优化方案](docs/plans/agent-evaluation-optimization-2026-11-10.md) | P0–P2 已实现；P3 首版代码完成、人工审阅待完成；P4 本地配对统计/报告已实现 |
| [SWE-bench 三维度评测设计](docs/plans/swebench-evaluation-design-2026-12-07.md) / [运行指南](evals/swebench/README.md) | 真实仓库两阶段 SWE-bench 评测：结果漏斗、工具/参数/路径轨迹诊断、Token/Latency/版本化 Cost 与双模式验收 |
| [SWE-bench 30 题优化对照报告](docs/verification/swebench-flash30-optimization-2026-12-23.md) | 固定 30 题 `deepseek-flash` 优化前后同条件对比（限时交付 16/30→21/30、Token -69.6%、含 5 题验证深度权衡分析） |
| [查询完整链路](docs/architecture/query-full-chain.html) / [RAG 架构](docs/architecture/rag-architecture.html) | 可在浏览器打开的架构图 |
| [前端改版验收](docs/verification/frontend-redesign-2026-11-06.md) | 自动化结果、浏览器验证与已知限制 |
| [MaaS 网关调度与故障验收](docs/verification/maas-gateway-2026-12-02.md) | 本机协议夹具条件下的 RR vs P2C 压测、实例摘除恢复、断流/取消与原始数据 |

评测当前使用 evaluator 3.1 / `cogent_trajectory_v4`：区分压缩与硬预算终止、成功重试与
无进展重复；实际触发的注入故障才进入工具进展分母。零证据为未测量，必需证据独立验收，
RAG 负例检查完整拒答与合法引用，未知开放陈述未评分。各模型共用显式预算 profile；
步数、Token 和耗时仅作诊断，旧版本基线不与新分数混比。见 [P1 验证记录](docs/verification/evaluation-p1-2026-11-13.md)。
应用内报告 schema 3 冻结逐题答案、工具结果、路由、attempt 用量和历史基线，可离线追加重评分。
默认锁定请求模型，逐题隔离 fixture，API 支持取消并返回未确认停止的中断状态。
已部署 PostgreSQL Eval store 需先应用 0029；旧报告保留为 legacy。P3 增加独立 `cogent_tasks_v1`（20 dev / 10 holdout）、结构化事实/拒答、受限纯函数修复验收、
确定性交互、最终文件快照和任务/恢复指标。RAG 消费实际 chunk 与生产 Prompt 截断，保留 oracle 模式。
新增 [P3 契约与运行说明](evals/p3/README.md)；30 题参考解/反例可离线验证，但
[人工审阅](evals/p3/REVIEW.md)、Judge 人工校准和真实模型预算执行仍未完成；不能称生产质量验证。见 [API 与运行边界](evals/README.md#in-app-eval) 和
[P2 验证与迁移回滚](docs/verification/evaluation-p2-2026-11-13.md)。


P4 已增加[重复实验与报告](evals/P4.md)：任务均值、pass^k/pass@k、任务级配对区间、
覆盖率与单变量可比性检查；评测仅通过后端接口与 CLI 运行，报告优先呈现质量、安全、错误，并提供冻结答案/diff/验收证据查询。
API `GET /api/v1/evals/runs/{id}/report?k=3` 读取报告，`POST .../{id}/compare` 可声明唯一变化变量。
全部失败 attempt 仍计用量；未知 USD 不填零，较少 Token 不等于综合改善。
本地两组 20 dev × 3 次 fake 流程试验已运行，评分覆盖不足时拒绝质量比较；
见 [P4 验证](docs/verification/evaluation-p4-2026-11-14.md)。

SWE-bench 三维度评测子系统已补齐（[设计方案](docs/plans/swebench-evaluation-design-2026-12-07.md) / [运行指南](evals/swebench/README.md) / [3 题实测试跑记录](docs/verification/swebench-pilot-2026-12-07.md) / [30 题优化对照报告](docs/verification/swebench-flash30-optimization-2026-12-23.md)）：
复用 `QueryService`/`CogentRuntime` 与不可变产物链，支持**结果评测**（7 级补丁与测试漏斗、防测试篡改、双模式 `local_pytest` 隔离验收及官方 `swebench` Docker harness 导出/报告导入）、**轨迹评测**（工具选择角色与反模式、参数合法性与文件定位 Recall/Precision、SWE 阶段执行路径）及**性能评测**（attempt 级分项 Token / Cache 命中率 / 分段 Latency 与 TTFT / 版本化价表 `GET /api/v1/evals/pricing` 与外部账单覆盖）。基于 30 题 `SWE-bench_Verified` 实测暴露的瓶颈，已完成 4 项通用平台优化：大仓库 `ExecutionWorkspaceRuntime` 剪枝与增量 stat 缓存/增量 Journal、并发批处理审批仅审 `approval_required_tools`、流式 LLM 与 `Bash` 进程组取消/截止传播、以及不改写 `system_prompt` 的软截止收口提醒。在同 30 题 `deepseek/deepseek-flash`（480s、官方 Docker 验收）单变量对照中，正常完成率由 19/30 升至 30/30、限时交付率由 16/30 升至 21/30、总 Token 下降 69.6%、均值 E2E 下降 58.4%、同价表费用下降 48.9%；同时如实记录不限时官方通过数由 24/30 变为 21/30（新增 2 题、回退 5 题，旧分类器曾漏识别部分验证尝试，回退原因未由单变量实验确认）。2026-12-28 进一步修复 30 题日志暴露的 4 项缺陷：无 OS 沙箱环境下只读白名单 `Bash` 未走精确审批的误报错、`FileHistory` 全仓落盘开销、轨迹诊断漏检 `python tests/runtests.py`/内联断言验证与单测 `$HOME` 隔离。以上受控子集结果不代表 500 题全量榜单成绩，P3 人工审阅与 Judge 校准仍待完成。
