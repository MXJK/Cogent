# Cogent 原生租户系统与内部 Go MaaS 推理数据面

在仓库根目录使用 Docker Compose 2.24.4 或更新版本启动独立演示项目。演示环境仅向宿主机 `18000` 端口暴露 Cogent API 与 Web 工作台，以及用于观测验证的三个可控协议夹具管理端口（`18081`、`18083`、`18084`）。两个 Go 推理网关副本（`maas-gateway` 与 `maas-gateway-2`）和共享的 `maas-redis`（Redis 7）**仅在 Compose 内部网络可达**，不向外部客户端直接提供 OpenAI SDK 接口；所有用户与租户统一通过 Cogent 工作台、CLI 或 `/api/v1` 访问。首次启动会自动执行 Alembic 迁移至最新 head `20261203_0032`。

```bash
docker compose -p cogent-maas-demo -f docker-compose.yml -f examples/maas/compose.demo.yml --profile maas up -d --wait
.venv/bin/python examples/maas/tenant_demo.py
.venv/bin/python examples/maas/workbench_demo.py
.venv/bin/python examples/maas/admission_demo.py --compose-project cogent-maas-demo
.venv/bin/python examples/maas/live_demo.py
```

- `tenant_demo.py` 通过管理员 Token 创建模型发布与工作区，入驻两个隔离租户并签发 `cgt_...` 凭证，验证租户级 `/auth/me`、模型与工作区可见性隔离、流式 `Glob` 工具调用、跨租户访问拒绝（403）及吊销凭证即时失效（401）。
- `workbench_demo.py` 验证普通租户在已授权 MaaS 模型上的正常 `Glob` 工具回传、工具参数中途断流（`unknown` 用量保留、0 次工具执行）、主动取消传播客户端 EOF，以及会话 `/token-usage` 与租户账本的单次关联计量。
- `admission_demo.py` 验证 Cogent 轮询双 Go 副本时共享 Redis 的 RPM 限流、预估 TPM 按实结算与断流 `unknown` 预留、跨副本并发上限、强杀单个 Go 副本后的故障切换与并发租约 TTL 回收，以及停止 Redis 时推理请求 fail-closed 返回 `503`（目录查询保持 `200`）。
- `live_demo.py` 串联配额耗尽、租户隔离、流截断保护与通过 Cogent 控制面读取网关健康及 Prometheus 指标。

用完清理容器与独立数据卷：

```bash
docker compose -p cogent-maas-demo -f docker-compose.yml -f examples/maas/compose.demo.yml --profile maas down -v
```

## 身份认证与隔离边界

演示栈默认启用 `AUTH_MODE=tenant_token`：

- **平台管理员（Platform Admin）**：请求头携带 `Authorization: Bearer <COGENT_ADMIN_TOKEN>`（`compose.demo.yml` 默认 `cogent-demo-admin-token-2026`），映射为内置 `owner` 管理员租户，可管理全局 Provider/模型目录、宿主机工作区登记、MaaS 模型发布池、租户生命周期、Token 签发/吊销与全平台网关/用量审计。
- **普通租户（Cogent Tenant）**：请求头携带 `Authorization: Bearer cgt_<token>`（数据库 `tenant_tokens` 仅保存 SHA-256 哈希与前缀）。普通租户只能看到并调用已授权的 MaaS 模型和已授权的工作区（`viewer` / `editor` / `admin`），其 `Session`、`AgentRun`（含 SSE、Trace、ChangeSet）、用户级文件记忆（`~/.cogent/tenants/<tenant_id>/memory`）与 Token 用量均按租户严格隔离；未授权的已发布模型严禁回退至平台直连 Provider 密钥（返回 `maas_model_not_granted`）。
- **Web 工作台与 CLI 接入**：
  - Web 工作台：点击顶栏右侧身份胶囊打开凭证切换弹窗，粘贴管理员 Token 或 `cgt_...` 租户凭证即可登录/切换；管理员可在左侧导航进入「租户与 MaaS」三栏管理视图（租户与授权、MaaS 模型池、用量与网关监控）。
  - CLI 终端：`uv run cogent --api-url http://127.0.0.1:18000/api/v1 --api-key cgt_...`（或设置环境变量 `COGENT_API_KEY`）。

## 租户与 MaaS 管理接口

基址为 `http://127.0.0.1:8000/api/v1`（独立演示环境为 `http://127.0.0.1:18000/api/v1`）。

| 接口 | 权限 | 说明 |
| --- | --- | --- |
| `GET /auth/me` | 已认证租户 / 管理员 | 返回当前 `tenant_id`、`display_name`、`is_admin`、`auth_mode`、已授权 `models`、已授权 `workspaces` 与 `limits` 配额。 |
| `GET /tenants/me/usage` | 已认证租户 / 管理员 | 查看当前租户自身的 MaaS 请求统计、已知/未知 Token 用量与最近请求明细（支持 `limit`、`run_id`、`session_id`、`usage_status` 过滤）。 |
| `GET /tenants` | 管理员 | 列出全部 Cogent 租户、状态、已授权模型/工作区、配额与有效凭证数量。 |
| `PUT /tenants/{id}` | 管理员 | 幂等创建或更新租户显示名、`status`（`active`/`disabled`）、`models`（已发布别名列表）、`workspaces`（`[{"workspace_id": "...", "role": "viewer\|editor\|admin"}]`）及 `rpm_limit` / `tpm_limit` / `concurrency_limit`。 |
| `DELETE /tenants/{id}` | 管理员 | 删除非内置管理员租户，自动清理工作区授权并吊销其名下 Token。 |
| `POST /tenants/{id}/tokens` | 管理员 | 为租户签发新的 `cgt_...` Bearer 凭证（明文 `api_key` 仅在此响应返回一次）。 |
| `GET /tenants/{id}/tokens` | 管理员 | 查看该租户的凭证前缀、创建时间、最近使用时间与吊销时间。 |
| `DELETE /tenants/{id}/tokens/{token_id}` | 管理员 | 立即吊销指定租户凭证，后续携带该凭证的请求返回 `401`。 |
| `GET /maas/models` | 管理员 | 列出已发布的 MaaS 模型别名、绑定逻辑模型 ID、版本号 `revision` 与实例池。 |
| `PUT /maas/models/{alias}` | 管理员 | 将模型目录中的 `model_id` 发布为 MaaS 别名并配置上游 Chat Completions `instances`（`base_url` 与可选只读 `credential_file`），递增 `revision`。 |
| `DELETE /maas/models/{alias}` | 管理员 | 下线指定 MaaS 模型发布。 |
| `GET /maas/gateways` | 管理员 | 由 Cogent 探测各内部 Go 网关副本的 `/healthz` 与 `/metrics`，返回健康状态、`lb_policy`、准入计数及各上游实例状态/在途数。 |
| `GET /maas/metrics` | 管理员 | 聚合导出全部内部 Go 网关副本的原始 Prometheus 0.0.4 文本指标。 |
| `GET /maas/tenants/{id}/usage` | 管理员 | 查询指定租户的请求与 Token 落账汇总及 `unknown_usage_requests` 异常对账列表。 |
| `GET /maas/usage` | 管理员 | 跨租户全局 MaaS 用量汇总与各租户分布。 |
| `GET /maas/requests/{request_id}` | 管理员 | 查询单笔网关请求及其每次上游实例 `attempts` 的状态、耗时与错误码。 |

## 内部 Go 推理数据面（`maas-gateway`）

Cogent Python 进程通过 `MAAS_GATEWAY_URL`（支持逗号分隔多副本 URL，轮询并在建连失败/超时时自动切往存活副本）调用 Go 网关内部接口 `POST /internal/v1/chat/completions`，请求头携带共享密钥 `X-Maas-Internal-Secret`（Go 端使用常量时间比对校验）、`X-Cogent-Tenant-ID`、`X-Maas-Revision` 及 `X-Cogent-Run-ID` / `X-Cogent-Session-ID` / `X-Cogent-Workspace-ID`。

| 环境变量 | 默认值 | 含义 |
| --- | --- | --- |
| `MAAS_INTERNAL_SECRET` | 必填（至少 16 字符） | Cogent 与内部 Go 网关副本之间的共享鉴权密钥。 |
| `MAAS_LB_POLICY` | `p2c`（可选 `round_robin`） | 实例选择策略：`p2c` 从健康实例随机抽两个并发给在途请求较少者；`round_robin` 按发布列表顺序轮询。 |
| `MAAS_LEASE_TTL` | `15s`（演示栈 `5s`） | Redis 并发槽租约 TTL；网关进程异常退出后到期自动释放。 |
| `MAAS_EJECT_CONSECUTIVE_FAILURES` | `3` | 同一上游实例连续发生连接失败、`5xx` 或流截断达到该次数后自动摘除。 |
| `MAAS_EJECT_DURATION` | `10s`（演示栈 `5s`） | 实例被摘除后的冷却时长；期满转入 `half_open` 仅放行单条探测请求。 |
| `MAAS_HALF_OPEN_SUCCESSES` | `1` | `half_open` 探测连续成功达到该次数后恢复 `healthy`；客户端取消与 `4xx` 不会误摘除健康实例。 |

### 调度对照压测与故障恢复复现

运行 `benchmark_experiment.py` 可通过 Cogent 租户 API 对内部双副本网关执行 `round_robin` 与 `p2c` 在均匀负载、长短混合负载、单慢实例退化下的对照压测，并自动验证首帧前 `503` 重试/摘除/半开恢复、工具参数断流与 Run 取消传播：

```bash
.venv/bin/python examples/maas/benchmark_experiment.py \
  --compose-project cogent-maas-demo \
  --rounds 3 \
  --output-dir docs/verification/maas-gateway-2026-12-02
```

> 说明：演示与压测使用本机可控协议夹具 `examples/maas/fixture.py` 验证跨副本准入、调度算法与流式状态机，不代表 GPU vLLM 生产集群吞吐量。
