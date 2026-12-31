# Cogent

**A local-first coding-agent workbench for running tasks, reviewing actions, and tracing results.**

[简体中文](README.md) · **English**

[Preview](#preview) · [Capabilities](#capabilities) · [Quickstart](#quickstart) · [Architecture](#architecture) · [Development](#development-and-verification)

Cogent brings repository exploration, tool execution, and change review into one workspace.
The Web UI and terminal client connect to the same service; the Python SDK reuses QueryService.
Durable Runs record execution state, tool results, and approvals. A separate knowledge-base
RAG service handles document ingestion, retrieval, and citations.

`v0.2.0` · `Python 3.10+ / FastAPI` · `React / TypeScript / Vite` · `PostgreSQL / Qdrant`

Open the globe menu at the top of the sidebar to switch between Simplified Chinese (default) and English. Switching reloads the current view. The browser remembers the language and restores the chat draft.

## Preview

**Conversation and execution details** — Select models and permissions, follow task status,
and inspect changes, Trace events, and context alongside the conversation.

![Cogent dark workbench with conversation and Run Trace](docs/images/workbench-dark.png)

<details>
<summary><strong>More screenshots: light theme, model management, knowledge base</strong></summary>

### Light workbench

Dark, light, and system appearance share the same layout. Navigation and execution details
move into drawers on smaller screens.

![Cogent light workbench](docs/images/workbench-light.png)

### Model management

Manage provider connections and registered models centrally. Credentials go into the
Secret Store and are never echoed back by the UI.

![Cogent provider configuration](docs/images/models.png)

### Knowledge base

Organize documents by knowledge base, inspect indexing status and chunks, and open retrieval Q&A.

![Cogent document list and indexing status](docs/images/knowledge-base.png)

</details>

> Captured from the actual frontend in an isolated local demo with a fake provider and local
> embeddings. Responses and usage are illustrative, not real-model quality or performance evidence.
> See [capture notes](docs/images/README.md).

## Capabilities

| Capability | What it provides |
| --- | --- |
| **Recoverable task execution** | Send instructions during a run with Enter. The next model turn receives them in order. Pause closes an active native model stream or waits for the current tool group, then Resume continues the same run. Run/Event records support approvals, questions, cancellation, compaction and restart recovery. |
| **Controlled code operations** | Workspace-scoped reading, search, patches, writes, and commands; permission modes, approvals, ChangeSets, and file history for review and rewind. |
| **Central model management** | Connections and models for OpenAI, DeepSeek, Anthropic, Google, Zhipu GLM, MiniMax, and Doubao, with automatic routing or manual selection. |
| **Agent collaboration** | Subagents, Agent Teams, shared tasks, and mailboxes; background and team work can use isolated Git worktrees and report to the lead Run. |
| **Tools and extensions** | MCP tools, project/user Skills, and slash commands share a permission chain; lifecycle Hooks support prompt injection, commands, HTTP notifications, and tool denial. |
| **Context and memory** | Layered project instructions, Markdown user/project memory, session recovery, and Token budgets with distinct persistence boundaries. |
| **Independent RAG** | Document ingestion, hybrid retrieval, citations, and evaluation through a separate knowledge-base service. |
| **Execution visibility** | Current Run details, full Trace audit, and usage ledgers; evaluations run via backend APIs and CLI scripts. |
| **Native tenants and MaaS** | Optional `tenant_token` auth (`cgt_...`), per-tenant model/workspace/session/Run/memory isolation, and an internal dual-replica Go MaaS data plane with Redis admission, P2C scheduling, ejection, and metering. |

In a repository subdirectory, `Glob` accepts equivalent relative paths. `Grep` matches `include` against the search directory or workspace root and excludes directories such as `build/`. To continue a `ReadFile` page, pass its `next_char_offset` as `char_offset`. This resumes at the first unread Unicode character, even within a line. The cursor is `null` at EOF.

## Quickstart

Use Docker Desktop or a compatible Docker Compose environment. Run these commands from
the repository root.

### 1. Prepare configuration and a workspace

```bash
cp -n .env.example .env
mkdir -p workspaces
```

Place trusted repositories under `workspaces/`, or set `WORKSPACE_HOST_PATH` in `.env` to
an existing absolute host directory. Compose mounts it at `/workspaces`.

### 2. Start the services

```bash
docker compose -f docker-compose.yml up -d --build
docker compose -f docker-compose.yml ps
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). Initial startup runs database migrations.
For an existing installation, read [backup and migration](docs/reference.en.md#storage-and-migration)
before upgrading.

### 3. Start a task

1. Open **Models**, save a provider connection, and register an enabled model with tool support.
2. Use the workspace control in the top bar to register a project under `/workspaces`.
3. Create a session, select its workspace, and keep the default approval mode.
4. Ask “Read the README and explain the entrypoints and main modules”; review each approval before proceeding.

Compose mounts host `~/.cogent` to preserve user memory, Skills, Agent definitions, and team data.
Model credentials are encrypted in a private persistent volume. See the [technical reference](docs/reference.en.md)
for the complete configuration.

### Native multi-tenancy and internal Go MaaS data plane

Enable `AUTH_MODE=tenant_token` and the `maas` Compose profile to manage Cogent tenants (`cgt_...` SHA-256 hashed tokens, model & workspace grants, isolated sessions/Runs/memory/usage) through the **Tenants & MaaS** workbench view or admin API (`COGENT_ADMIN_TOKEN`). Two internal-only Go gateway replicas (`POST /internal/v1/chat/completions`, authenticated via `X-Maas-Internal-Secret` + `X-Cogent-Tenant-ID`, with no host ports exposed) share a Redis instance for atomic per-tenant RPM, reserved/settled TPM, and TTL concurrency leases (failing closed with `503` on inference if Redis is unavailable), P2C (Envoy Least Request, default) and round-robin scheduling, per-instance failure ejection with single-request half-open probing and recovery, idempotent PostgreSQL request/attempt metering, and Prometheus 0.0.4 `/metrics` aggregated by Cogent. [Tenants & MaaS guide](examples/maas/README.md) · [Benchmark & fault report (local fixtures)](docs/verification/maas-gateway-2026-12-02.md)

```bash
docker compose -p cogent-maas-demo -f docker-compose.yml -f examples/maas/compose.demo.yml --profile maas up -d --wait
.venv/bin/python examples/maas/tenant_demo.py
.venv/bin/python examples/maas/workbench_demo.py
.venv/bin/python examples/maas/admission_demo.py --compose-project cogent-maas-demo
.venv/bin/python examples/maas/live_demo.py
```

## Terminal client

The CLI uses the same HTTP/SSE backend through a TUI, REPL, or single-response mode.
Start the service above, then install local dependencies:

```bash
uv sync
uv run cogent
uv run cogent --workspace-id <workspace-id> --permission-mode plan
uv run cogent --workspace-id <workspace-id> --print "Explain this project's entrypoints"
```

Replace `<workspace-id>` with a registered workspace ID. The default API URL is
`http://127.0.0.1:8000/api/v1`; override it with `COGENT_API_URL` or `--api-url`. When `AUTH_MODE=tenant_token` is enabled, pass a tenant `cgt_...` token or admin token via `COGENT_API_KEY` or `--api-key`.

Use `/models` to select models and `/permissions` to set the next Run's permission mode
inside the TUI or `uv run cogent repl`. Shift+Tab also cycles TUI permission modes.
Enter Provider API keys through the Web UI. See the [technical reference](docs/reference.en.md)
for all commands and the embedded Python SDK.

## Architecture

```mermaid
flowchart LR
    Web[React workbench] --> API[FastAPI · HTTP / SSE]
    CLI[Terminal TUI / REPL] --> API
    API --> Query[QueryService]
    SDK[Python SDK] --> Query
    Models -->|published MaaS models| Go[Internal Go MaaS plane · 2 replicas]
    Go --> Upstream[Chat Completions pool]
    Go --> Redis[(Redis · tenant admission / leases)]
    Go --> State
    Query --> Agent[CogentRuntime]
    Agent --> Tools[Workspace tools / MCP / Skills]
    Agent --> Models[Model routing / Providers]
    Query --> State[(PostgreSQL · Tenants / Run / Session)]
    API --> RAG[Independent RAG service]
    RAG --> Vector[(Qdrant · Document vectors)]
```

FastAPI serves both compiled frontend assets and the API; production needs no separate Node
service. The supported Compose stack uses PostgreSQL for structured state, Qdrant for document
vectors, and a bounded in-process task queue. An optional single-process SQLite profile remains
available for local development.

| Directory | Responsibility |
| --- | --- |
| [`frontend/`](frontend/) | React pages, components, themes, and domain controllers |
| [`ai_agent_platform/`](ai_agent_platform/) | API, QueryService, Cogent runtime, native tenant management, and model/tool/RAG integrations |
| [`maas-gateway/`](maas-gateway/) | Internal Go MaaS data plane (admission, P2C/RR scheduling, health ejection, metering, Prometheus `/metrics`) |
| [`tests/`](tests/) / [`evals/`](evals/) | Automated tests and Agent evaluations |
| [`migrations/`](migrations/) | Database versions and migrations |
| [`docs/`](docs/) | Reference, architecture, operations, and verification records |

### Current boundaries

- **Single-user loopback by default, optional native tenant tokens.** Compose publishes only the Cogent app on host loopback (Go MaaS gateways stay private on the internal Compose network). `single_user` targets a single local user; `AUTH_MODE=tenant_token` isolates models, workspaces, sessions, Runs, and memory per tenant without providing public TLS/OIDC termination.
- **Incremental frontend migration.** React owns page shells, navigation, major lists, and the Run inspector. Chat, approvals, memory, and audit still include JavaScript domain controllers.
- **In-process collaboration.** Team execution does not start tmux/iTerm2 panes. Worktrees isolate child tasks; a Run's execution root never changes halfway through execution.
- **The 100-event Trace limit is a display boundary.** Initial history loading is still complete; subsequent refreshes for the same Run use the `after` cursor.
- **Verification is scoped.** Offline and fake-provider checks do not establish real-model quality, production capacity, or multi-instance failover.

See [workbench and execution details](docs/workbench.md) for additional semantics.

## Development and verification

Post-edit verification defaults to `off`. Use the server setting `COGENT_POST_EDIT_VERIFICATION` or the independent SWE-bench flag `--post-edit-verification`. With `observe`, the runtime records evidence without changing the answer or ChangeSet evaluation. With `enforce`, eligible isolated runs can request bounded follow-up work using existing approvals and sandbox checks. The Web and TUI display the terminal `result.completion_contract.verification` summary. A passing ChangeSet requires host-pinned test provenance, matching coverage and an unchanged export. The [evaluation guide](evals/swebench/README.md) and [PR4 record](docs/verification/post-edit-verification-pr4-2026-12-30.md) separate independent patch scores from timely delivery.

For the listed Django and SymPy baselines, the SWE-bench runner accepts a local `--verification-images` inventory. Add `--preflight-only` to check isolation, dependencies, workspace imports and public smoke tests without model calls. [PR5 results](docs/verification/post-edit-verification-pr5-2026-12-31.md) distinguish observed calls into edited modules, independent grading, and held-out cases. `verification-v2` adds snapshot-based public test ranking, bounded single-failure locators, conservative stop conditions, and post-intervention source-change/repair attribution; see [PR6 results](docs/verification/post-edit-verification-pr6-2026-12-31.md) (default remains `off`).

Python 3.10+ is required for the backend; Node 22.18+ is required for frontend builds.

```bash
uv sync
npm --prefix frontend ci
npm --prefix frontend run dev
# Start the backend separately at 127.0.0.1:8000.
# Frontend development URL: http://127.0.0.1:5173/static/
```

Vite proxies `/api` to the backend. Build output goes to `ai_agent_platform/static/` and is
maintained alongside source. See [runtime configuration](docs/reference.en.md) and
[frontend development](frontend/README.md) for setup and DOM ownership boundaries.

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

When maintaining a local interview handbook, also run `.venv/bin/python INTERVIEW_NOTES/validate.py`.
The handbook is gitignored and is not required in a public checkout.
See [verification results](docs/verification/readme-2026-11-07.md) for the current checks and known failure.

## Documentation

| Document | Contents |
| --- | --- |
| [Technical reference](docs/reference.en.md) / [中文技术参考](docs/reference.zh-CN.md) | Configuration, API, permissions, storage, migrations, and operations |
| [Workbench and execution details](docs/workbench.md) | UI behavior, Trace, subagents, and worktree semantics |
| [Frontend development](frontend/README.md) | Builds, component organization, DOM ownership, and tests |
| [Lifecycle Hooks](docs/hooks.md) | Conditions, actions, execution ledger, and recovery |
| [Recommended MCP profile](docs/reference.en.md#optional-recommended-mcp-profile) | Optional integrations, setup, and permission boundaries |
| [Agent evaluations](evals/README.md) | Evaluation runs and metric interpretation |
| [SWE-bench 3D evaluation design](docs/plans/swebench-evaluation-design-2026-12-07.md) / [guide](evals/swebench/README.md) | Two-stage SWE-bench evaluation across Outcome, Trajectory (tool/parameter/path), and Performance (token/latency/versioned cost) |
| [SWE-bench 30-case optimization report](docs/verification/swebench-flash30-optimization-2026-12-23.md) | Controlled 30-case `deepseek-flash` before/after comparison (480s delivered 16/30→21/30, tokens -69.6%, plus post-edit verification trade-off) |
| [Query flow](docs/architecture/query-full-chain.html) / [RAG architecture](docs/architecture/rag-architecture.html) | Architecture diagrams to open in a browser |
| [Frontend acceptance record](docs/verification/frontend-redesign-2026-11-06.md) | Automated checks, browser coverage, and known limitations |
| [MaaS gateway benchmark & fault report](docs/verification/maas-gateway-2026-12-02.md) | Local-fixture RR vs P2C comparison, ejection/half-open recovery, stream drop/cancel, and raw data |
