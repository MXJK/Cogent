# 为 Cogent 增加 Go MaaS 推理网关

**方案日期** 2026-11-30 · **状态** 历史实施记录（2026-12-03 已演进为 Cogent 原生租户系统 + 内部 Go MaaS 数据面） · **预计周期** 3–4 周

> **架构演进说明（2026-12-03 / 迁移 `20261203_0032`）**：本文档保留 2026-11-30 至 2026-12-02 四周实施期的历史计划与验收记录。自 `20261203_0032` 起，已移除对外 OpenAI SDK 网关接口（`GET /v1/models`、`POST /v1/chat/completions`、`maas_keys`、宿主机 `18080`/`18082` 端口及 `sdk_demo.py`），改为 Cogent 原生租户体系（`AUTH_MODE=tenant_token`、`tenants` + `tenant_tokens` `cgt_...` 凭证、工作区/模型/会话/Run/记忆按租户隔离）与仅对容器内网开放的 Go MaaS 推理数据面（`POST /internal/v1/chat/completions`，由 `X-Maas-Internal-Secret` + `X-Cogent-Tenant-ID` 鉴权）。当前契约以 [examples/maas/README.md](../../examples/maas/README.md) 与 [Part 07](../../INTERVIEW_NOTES/07-Go网关与产品工作台.md) 为准。

目标是让外部开发者用 OpenAI SDK 调用模型，让 Cogent 工作台通过同一网关完成带工具的对话。两个租户共享一组推理实例。一个租户打满配额、一个实例变慢，或一条流在工具调用中途断开时，都能通过客户端行为、请求记录和网关指标解释系统如何处理。

立项时仓库已有模型注册、按能力和成本选模、Provider 级熔断，以及会话和 Workspace 的 Token 账本。历史 Go 网关已移除，当时的 HTTP 入口是单实例 FastAPI。本次投入集中在三项可独立验证的能力：跨网关副本的租户准入、同一模型的实例调度、流式请求的故障处理。[当前 HTTP 入口](../../INTERVIEW_NOTES/07-Go网关与产品工作台.md) · [现有模型路由与用量机制](../../INTERVIEW_NOTES/02-LLM与SSE流式对话.md)

## 一、架构与职责

| 组件 | 拟承担的职责 |
| --- | --- |
| Python 控制面 | 复用模型目录，为已注册模型配置对外别名和推理实例池。通过本机管理员 API 管理实例、租户、API Key、可用模型和限额。PostgreSQL 保存配置，Go 定期加载带版本的路由快照。 |
| Go 推理网关 | 提供 `GET /v1/models` 和 `POST /v1/chat/completions`。从 Bearer Key 识别租户，只列出和接受该租户获准使用的模型。负责准入、实例选择、流式转发、取消传播和请求计量。首版上游统一采用 Chat Completions 协议，本地接协议夹具，后续可接 vLLM。[vLLM 服务接口](https://docs.vllm.ai/en/stable/serving/online_serving/) |
| Cogent 接入 | Python 根据 Agent 调用需求选择逻辑模型。对已发布到网关的模型，通过专用传输适配器和服务端保存的租户 Key 调用 Go，由 Go 选择具体实例。工作台消费已有 Run/Event SSE，Cogent 负责工具执行、审批和恢复。 |
| 共享状态与请求追踪 | Redis 保存跨副本的准入计数和并发租约。PostgreSQL 保存请求、上游尝试和实际用量。每次模型请求由网关生成一个 `request_id`，把 Cogent Run、网关请求和具体实例上的尝试关联起来。 |

## 二、四周实施顺序

| 阶段 | 交付内容 | 完成标志 |
| --- | --- | --- |
| 第 1 周 · 跑通 SDK 调用 | 新增独立 Go 模块和可选的 `maas` Compose 配置。实现租户 Key 签发与撤销、模型授权和模型列表。聊天接口覆盖普通响应、流式响应、文本和函数工具调用。管理员配置实例地址和上游凭据。 | 两个租户使用官方 Python SDK 看到各自的模型列表，均可完成普通和流式调用。租户请求未获授权的模型会被拒绝，撤销 Key 后的新请求也会被拒绝。 |
| 第 2 周 · 接入 Cogent | 把网关传输接入 `RegistryClient → LLMClient`，覆盖分片工具参数、`tool_call_id`、工具结果回传和最终回答。网关处理同模型实例间重试，Python 对该传输关闭嵌套重试。 | 从工作台触发一次工具调用，观察两轮模型请求、一次工具执行和最终回复。两轮请求均可从同一 Run 追踪到具体实例；中途取消 Run 后，上游夹具观察到连接关闭。 |
| 第 3 周 · 多租户准入与计量 | 两个 Go 副本共享每租户 RPM（每分钟请求数）、预估 TPM（每分钟 Token 数）和并发上限。Redis 原子执行准入，并发槽使用带过期时间的租约。PostgreSQL 按请求及上游尝试幂等落账，Cogent 会话视图关联同一份用量。 | 租户交替访问两个副本也无法突破准入上限；另一租户在有剩余实例容量时仍能调用。终止一个网关进程后，租约可回收。Redis 不可用时，新推理请求返回 `503`。Cogent 调用在租户汇总中只计算一次。 |
| 第 4 周 · 调度与故障实验 | 以轮询为基线，实现 P2C。每次从同一模型的健康实例中随机抽取两个，将请求发给在途请求较少的一方。加入实例级故障摘除、半开探测和恢复，并导出 Prometheus 指标。[Envoy Least Request 设计](https://www.envoyproxy.io/docs/envoy/latest/intro/arch_overview/upstream/load_balancing/load_balancers) | 对两种策略重放相同输入和到达速率的长短请求，再注入一个慢实例。比较首个内容增量延迟、端到端 P95、成功吞吐和各实例在途请求数，保留原始结果。 |

### 第 1 周验收记录

2026-11-30 在隔离的 PostgreSQL 16、FastAPI、Go 网关和本地 Chat Completions 夹具上运行官方 OpenAI Python SDK 2.54.0。两个租户分别通过模型列表、普通文本、流式文本、普通函数调用和分片函数参数断言。双向请求对方的别名均返回 403。撤销租户 A 的 Key 后，列表和聊天立即返回 401，租户 B 仍能完成聊天。隔离 Compose 复验还覆盖了上游 Bearer 文件凭据、更改实例配置后立即生效，以及禁用注册模型后从列表移除并拒绝聊天。Go 镜像从源码构建，App 和迁移镜像在已有 Python 依赖层上装入本次源码。复现命令与管理员接口见[本机演示](../../examples/maas/README.md)。

### 第 2 周验收记录

2026-11-30 浏览器从工作台发送工具请求，Run `run_f0f8e028a47c` 的两轮请求到达同一发布版本的实例 1，网页显示已完成。本轮使用内存目录和真实 Go HTTP 转发。2026-12-01 在一次性 PostgreSQL 16 库执行到 0030，使用真实发布目录、服务端加密 Key、FastAPI、Go 网关和本机协议夹具复验。结果如下。

| 场景 | Run | 验收结果 |
| --- | --- | --- |
| 正常工具调用 | `run_241362d19398` | 两次网关请求、一次成功的 Glob。夹具校验回传的调用 ID 和工具结果，Run 完成并产生最终回答。 |
| 工具分片后断流 | `run_710e46779952` | 一次请求，Run 失败，工具执行次数为零。 |
| 取消静默流 | `run_a1307575eec8` | 一次请求，Run 进入 cancelled，夹具读到客户端 EOF，工具执行次数为零。 |

官方 OpenAI Python SDK 2.54.0 另行验证了主实例 503 后使用同一个请求 ID 转到实例 2，以及收到工具分片后断流抛出传输异常。原双租户 SDK 验收也通过。每轮请求 ID 和实例位置可通过[工作台验收脚本](../../examples/maas/workbench_demo.py)核对。Go race 测试另外覆盖首帧前连接失败或 503 换实例，以及角色帧或工具分片提交后断流不重放。

### 第 3 周验收记录

2026-12-02 在隔离的 `cogent-maas-demo` Compose 环境（PostgreSQL 16 执行到迁移 `20261202_0031` 并验证 `0031 -> 0030 -> 0031` 回滚/重升、Redis 7、两个 Go 网关副本 `maas-gateway` 与 `maas-gateway-2`、FastAPI 及本地协议夹具）复验全部准入与计量标志。

| 验证项 | 验收结果 |
| --- | --- |
| 跨副本共享 RPM 与租户隔离 | 租户 A（`rpm_limit=3`）交替访问 `maas-gateway-1` 与 `maas-gateway-2`，前 3 次成功、第 4 次返回 `429`（`rpm_limit_exceeded` + `Retry-After`）；租户 B 在两副本均可正常调用。 |
| 预估 TPM 预留、按实结算与流式 `include_usage` | 网关向上游始终请求流式 usage，客户端未启用 `include_usage` 时过滤 usage chunk、启用时透传并与 PostgreSQL 账本一致。2 次 `max_tokens=200` 流式请求在 `tpm_limit=300` 下因按实结算均成功；工具参数截断断流标记 `unknown` 并保留预留量，后续请求触发 `429`（`tpm_limit_exceeded`）。 |
| 跨副本并发上限与进程终止租约回收 | 租户在 `concurrency_limit=1` 下占满副本 1 槽位时，副本 2 返回 `429`（`concurrency_limit_exceeded`），租户 B 不受影响；`docker kill maas-gateway-2` 终止持槽副本后，副本 1 先返回 `429`，等待 5s 租约过期（复验等待 6.5s）后自动回收并恢复 200。 |
| Redis 故障 fail-closed | 停止 `maas-redis` 后，`POST /v1/chat/completions` 返回 `503`（`admission_unavailable`），`GET /v1/models` 保持 `200`；恢复 Redis 后推理立即可用。 |
| Cogent 会话用量关联与单次计数 | [工作台验收脚本](../../examples/maas/workbench_demo.py) 复验 `run_da378ca7efed`（2 轮工具调用，3291 tokens）、`run_ddf80b33aa5b`（截断，1 笔 `unknown`）和 `run_2aa54ea8f8b0`（取消，1 笔 `unknown`）。会话 `/token-usage` 通过 `maas_request_id` 与 `maas_requests` 关联同一份用量，租户汇总仅从 `maas_requests` 单次聚合，未知用量在报表单列。 |

复现命令见[本机演示](../../examples/maas/README.md)与[准入验收脚本](../../examples/maas/admission_demo.py)。Go `-race` 测试另外覆盖双副本共享限额、组合 chunk 去除 `usage`、RESP2 `AUTH`/`SELECT`/`EVALSHA` 回退 `EVAL` 以及两尝试一请求的幂等落账。

### 第 4 周验收记录

2026-12-02 在 `maas-gateway` 实现轮询（`round_robin`）与 P2C（`p2c`，默认，参照 Envoy Least Request 从健康实例随机二选一取在途更少方）、实例级连续失败摘除（默认 `3` 次连续上游故障摘除、冷却期到期单请求半开探测与恢复，4xx 与客户端取消不误摘除，全摘除时 panic 回退）及原生 Prometheus 0.0.4 `GET /metrics` 指标导出（覆盖首内容增量延迟、端到端耗时、在途/峰值在途、重试、断流中止、健康状态、摘除/探测/恢复及准入/Token 计数）。

在固定本机拓扑（Apple M4 10 核 / 16 GiB、Docker Compose 隔离项目 `cogent-maas-demo`：2 个 Go 网关副本 + 3 个可控协议夹具 + 2 个租户 + Redis 7 + PostgreSQL 16）完成三轮同输入同到达速率对照压测、故障验收与现场交付演示：

| 场景（本机协议夹具实测） | 验收结果 |
| --- | --- |
| 均匀负载（`uniform`，`90×3=270` 笔/策略） | RR 与 P2C 几乎持平（首增量 P95 `48.47ms` vs `48.53ms`，端到端 P95 `102.88ms` vs `99.70ms`，吞吐 `29.99` vs `29.96 req/s`，0 失败）。 |
| 长短请求混合（`mixed_short_long`，`120×3=360` 笔/策略） | P2C 将单实例最大排队峰值在途从 `8` 降至 `4`（`-50%`），首增量均值 `81.83ms → 72.65ms`（`-11.2%`），短请求首增量均值 `64.49ms → 54.33ms`（`-15.7%`），最大首增量 `1022.03ms → 509.04ms`（`-50.2%`），0 失败。 |
| 单实例变慢（`slow_instance`，`120×3=360` 笔/策略，实例 3 退化） | P2C 将慢实例流量占比从 `33.3%`（`120/360`）压低至 `14.2%`（`51/360`），慢实例峰值在途从 `24` 降至 `7`（`-70.8%`），**首增量 P95 `11,355.98ms → 669.30ms`（`-94.1%`）**、**端到端 P95 `11,537.35ms → 2,085.16ms`（`-81.9%`）**、**吞吐 `6.70 → 15.42 req/s`（`2.30×`）**，0 失败。 |
| 首帧前 503 失败、摘除与半开恢复 | 注入实例 3 返回 `503` 后，`42/42` 经 `attempt=2` 无感换实例返回 `200`；双副本均摘除实例 3，冷却期内 `12/12` 请求对实例 3 零命中；恢复并过 `5s` 冷却期后，双副本各完成 1 次半开探测并恢复健康承接流量。 |
| 工具参数输出后断流与客户端取消 | SDK 抛出 `RemoteProtocolError` 且并发槽即时释放，工作台断流 Run `run_967c1fbb4a8c` 失败且工具执行 `0` 次；4 次 SDK 取消均向上游传播 EOF 且 **0 次误摘除**，工作台取消 Run `run_559f6477b8e9` 进入 `cancelled` 且工具执行 `0` 次。 |
| 现场交付演示（[live_demo.py](../../examples/maas/live_demo.py)） | 租户 A 打满 `rpm_limit=3` 在第 4 次返回 `429`，租户 B 持续 `200`，切断工具参数流后并发槽即时释放，工作台 Run `run_5dcb4c36f2bd` 失败且工具执行 `0` 次。 |

完整逐轮数据、Prometheus 原始快照与 1,980 条逐笔记录见[调度对照压测与故障报告](../../docs/verification/maas-gateway-2026-12-02.md)与[压测脚本](../../examples/maas/benchmark_experiment.py)。Go `-race` 测试同步补充 9 项调度、摘除、单并发半开探测、panic 释放、4xx/取消不误摘除与 `/metrics` 单元测试。

## 三、三项独立验收

1. **流式故障。** 提交下游响应前，Go 遇到符合条件的连接失败或上游 `503`，可换一个健康实例重试一次。写出首个 SSE 事件后即停止自动重试，包括只发出了角色或一段工具参数的情况。中途断流时，SDK 和 Cogent 均应识别为未完成，Cogent 不执行残缺的工具调用。
2. **Token 预留与实际用量。** 准入时按估算输入与输出上限预留 TPM，取得上游 `usage` 后按实结算。网关向上游请求流式 usage，对下游遵守客户端的 `include_usage` 设置。中断导致最终用量缺失时标记为 `unknown`，在当前窗口保留预留量，报表单列未知用量的请求。[OpenAI Chat 流式用量协议](https://developers.openai.com/api/reference/resources/chat)
3. **调度对照实验。** 本机固定使用两个 Go 网关、三个可控推理实例和两个租户。依次覆盖均匀负载、长短请求混合、单实例变慢、首帧前失败、工具参数输出后断流，以及客户端取消。报告记录机器配置、并发数、请求分布、重复轮次、失败数及原始测量值。简历中的数字取自实际测量，并注明本地协议夹具条件。

## 四、投递交付标准

- 提供一条启动本地演示环境的命令、一份可直接运行的 SDK 示例和一个从工作台触发的工具调用场景。
- 提交一份带原始数据的压测与故障报告。现场演示先打满租户 A 的配额，让租户 B 继续请求，再切断一条正在输出工具参数的流，展示客户端结果、并发槽释放和 Cogent 工具执行记录。
- 各阶段实现时，同步更新 `README.md`、`INTERVIEW_NOTES.md`、相关手册章节及 `INTERVIEW_NOTES/facts.json`。在 Go 模块运行 `go test -race ./...`，在仓库根目录运行 `.venv/bin/python -m pytest -q`、`.venv/bin/python -m compileall ai_agent_platform tests evals` 和 `.venv/bin/python INTERVIEW_NOTES/validate.py`。

完成首版验收后的项目定位为 **支持 SDK 与 Agent 双入口的多租户 LLM 推理网关**。GPU 集群容量、Kubernetes 弹性和商业计费作为后续独立里程碑。
