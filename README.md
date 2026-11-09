# Cogent

**本地优先的 Coding Agent 工作台，让代码任务的执行、审批与回溯集中在同一个地方。**

**简体中文** · [English](README.en.md)

[页面预览](#页面预览) · [核心能力](#核心能力) · [快速开始](#快速开始) · [系统架构](#系统架构) · [开发与验证](#开发与验证)

Cogent 面向受信任的代码仓库，提供从理解项目、执行工具到审阅变更的完整工作流。
Web 工作台与终端客户端连接同一个服务，Python SDK 复用 QueryService；任务以持久化 Run
记录执行状态、工具结果和审批过程。知识库 RAG 独立提供文档摄取、检索与引用。

`v0.2.0` · `Python 3.10+ / FastAPI` · `React / TypeScript / Vite` · `PostgreSQL / Qdrant`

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
| **可恢复的任务执行** | 流式事件、审批、追问、暂停/恢复、取消、上下文压缩与重启恢复，执行过程保存在 Run/Event 中。 |
| **受控的代码操作** | 工作区限定的读取、搜索、补丁、写入和命令工具；通过权限模式、审批、ChangeSet 与文件历史审阅和回退变更。 |
| **统一模型管理** | 管理 OpenAI、DeepSeek、Anthropic、Google、智谱 GLM、MiniMax、豆包连接及模型，支持自动路由与手动选择。 |
| **多 Agent 协作** | Subagent、Agent Teams、共享任务与邮箱；后台及团队任务可使用独立 Git worktree，结果回到 lead Run。 |
| **工具与扩展** | MCP 工具、项目/用户级 Skill 与 slash command 共用权限链；可配置生命周期 Hook，执行提示注入、命令、HTTP 通知或工具拒绝。 |
| **上下文与记忆** | 分层项目指令、Markdown 用户/项目记忆、会话恢复及 Token 预算；长期文件记忆与会话记录各有明确边界。 |
| **独立 RAG** | 文档摄取、混合检索、引用与评测独立于 Coding Agent 上下文，使用单独的知识库管理入口。 |
| **执行可观测性** | 当前 Run 详情、完整 Trace 审计、用量账本与评测入口，支持从界面回看执行过程。 |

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

Compose 将宿主机 `~/.cogent` 挂载到容器，保留用户级记忆、Skills、Agent 定义和团队数据；
模型凭据加密存储于私有持久卷。完整配置见[技术参考](docs/reference.zh-CN.md)。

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
`http://127.0.0.1:8000/api/v1`，可通过 `COGENT_API_URL` 或 `--api-url` 修改。

在 TUI 或 `uv run cogent repl` 中使用 `/models` 管理选模，使用 `/permissions` 切换下一次
Run 的权限模式；TUI 也支持 Shift+Tab。Provider API Key 统一在网页模型管理中录入。
完整命令与嵌入式 SDK 用法见[入口说明](docs/reference.zh-CN.md#clireplsdk-与进程入口)。

## 系统架构

```mermaid
flowchart LR
    Web[React 工作台] --> API[FastAPI · HTTP / SSE]
    CLI[终端 TUI / REPL] --> API
    API --> Query[QueryService]
    SDK[Python SDK] --> Query
    Query --> Agent[CogentRuntime]
    Agent --> Tools[工作区工具 / MCP / Skills]
    Agent --> Models[模型路由 / Provider]
    Query --> State[(PostgreSQL · Run / Event / Session)]
    API --> RAG[独立 RAG 服务]
    RAG --> Vector[(Qdrant · 文档向量)]
```

FastAPI 同时托管静态前端与 API，生产运行不需要额外 Node 服务。官方 Compose 使用
PostgreSQL 保存结构化状态、Qdrant 保存知识库向量，后台任务使用 API 进程内有界队列。
本地开发另保留可选的单进程 SQLite profile。

| 目录 | 职责 |
| --- | --- |
| [`frontend/`](frontend/) | React 页面、组件、主题与领域控制器 |
| [`ai_agent_platform/`](ai_agent_platform/) | API、QueryService、Cogent 内核、模型/工具/RAG 集成 |
| [`tests/`](tests/) / [`evals/`](evals/) | 自动化测试与 Agent 评测 |
| [`migrations/`](migrations/) | 数据库版本与迁移 |
| [`docs/`](docs/) | 技术参考、架构、操作与验收记录 |

### 当前边界

- **单用户、单实例自托管。** 官方 Compose 仅发布宿主机 loopback；`single_user` 不提供公网认证，代码工具用于用户信任的仓库。
- **前端渐进迁移。** React 管理页面骨架、导航、主要列表和 Run 详情；聊天、审批、记忆、评测与审计仍包含 JavaScript 领域控制器。
- **协作在单进程内运行。** 团队执行器不启动 tmux/iTerm2；worktree 用于子任务隔离，当前 Run 的执行根目录不在中途切换。
- **Trace 的 100 条限制属于展示层。** 首次打开仍获取完整历史，同一 Run 后续使用 `after` 游标增量刷新。
- **验证结论按范围使用。** 离线与 fake-provider 验证不代表真实模型质量、生产容量或多实例容灾验收。

更多运行语义见[工作台与执行边界](docs/workbench.md)。

## 开发与验证

后端需要 Python 3.10+；前端构建需要 Node 22.18+。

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
测试结果与已知失败见[验证记录](docs/verification/readme-2026-11-07.md)。

## 文档导航

| 文档 | 内容 |
| --- | --- |
| [完整技术参考](docs/reference.zh-CN.md) / [English reference](docs/reference.en.md) | 配置、API、权限、存储、迁移与运维 |
| [工作台与执行边界](docs/workbench.md) | 前端交互、Trace、Subagent 与 worktree 的详细语义 |
| [前端开发](frontend/README.md) | 构建、组件组织、DOM 所有权与测试 |
| [生命周期 Hook](docs/hooks.md) | 条件、动作、执行账本与恢复策略 |
| [推荐 MCP 配置](docs/reference.zh-CN.md#可选推荐-mcp-profile) | 可选调试工具、安装步骤与权限边界 |
| [Agent 评测](evals/README.md) | 评测运行与指标解释 |
| [查询完整链路](docs/architecture/query-full-chain.html) / [RAG 架构](docs/architecture/rag-architecture.html) | 可在浏览器打开的架构图 |
| [前端改版验收](docs/verification/frontend-redesign-2026-11-06.md) | 自动化结果、浏览器验证与已知限制 |
