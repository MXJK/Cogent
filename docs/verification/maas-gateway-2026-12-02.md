# Go MaaS 推理网关调度对照压测与故障验收报告（2026-12-02）

> **边界说明**：本报告中的全部延迟、吞吐、在途请求数与故障恢复数据均为 **2026-12-02 本机 Docker Compose 协议夹具（`examples/maas/fixture.py`）条件下的实际测量结果**。它们用于验证双副本 Go 网关的 P2C（Envoy Least Request）调度、实例级健康摘除/半开探测/恢复、流式断流与取消传播行为，**不代表真实 GPU / vLLM 集群吞吐或生产 SLA**。

## 一、实验环境与固定拓扑

| 项目 | 实测配置 |
| --- | --- |
| 采集时间（UTC） | `2026-12-02T09:23:47Z` |
| 宿主机硬件与系统 | Apple M4（10 核 CPU、16 GiB RAM、`arm64`）、`macOS-26.6.2-arm64` |
| 工具链版本 | Go `1.27.4`（容器内 `golang:1.25-alpine` 静态构建）、Python `3.11.15`、OpenAI Python SDK `2.54.0` |
| 容器运行环境 | Docker `29.4.0`、Docker Compose `5.1.2`（隔离项目 `cogent-maas-demo`） |
| 网关副本 | 2 个 Go 推理网关：`maas-gateway-1`（`127.0.0.1:18080`）、`maas-gateway-2`（`127.0.0.1:18082`） |
| 上游实例池 | 3 个可控 Chat Completions 夹具：`maas-fixture`（`18081`）、`maas-fixture-2`（`18083`）、`maas-fixture-3`（`18084`） |
| 共享状态与控制面 | Redis 7（`maas-redis`）、PostgreSQL 16（Alembic 迁移至 `20261202_0031`）、FastAPI 工作台（`127.0.0.1:18000`） |
| 租户设置 | 2 个独立租户（调度对照每租户均分 50% 请求，交替经两个网关副本发送） |
| 健康摘除参数 | `MAAS_EJECT_CONSECUTIVE_FAILURES=3`、`MAAS_EJECT_DURATION=5s`、`MAAS_HALF_OPEN_SUCCESSES=1` |

复现命令：

```bash
docker compose -p cogent-maas-demo -f docker-compose.yml -f examples/maas/compose.demo.yml --profile maas up -d --build --wait
uv run --no-project --with 'openai==2.54.0' python examples/maas/benchmark_experiment.py --rounds 3 --output-dir docs/verification/maas-gateway-2026-12-02
uv run --no-project --with 'openai==2.54.0' python examples/maas/live_demo.py --save-json docs/verification/maas-gateway-2026-12-02/live_demo_transcript.json
```

## 二、调度对照实验（Round Robin vs P2C）

三种调度对照场景均使用固定随机种子（`base_seed=20261202`）生成相同的到达时刻表、租户归属、网关归属与请求分布，每个场景重复 **3 轮**，客户端并发上限 `max_concurrency=24`。轮询（`MAAS_LB_POLICY=round_robin`）与 P2C（`MAAS_LB_POLICY=p2c`）在完全相同的输入与到达速率下依次重放；每轮期间后台每 `100ms` 轮询两个 Go 副本的 `GET /metrics` 采样 `maas_upstream_in_flight`，同时在每轮结束读取各夹具 `/stats` 精确峰值在途请求数。

### 1. 场景参数

| 场景 | 每轮请求 × 轮次 | 到达速率 | 请求分布 | 夹具配置（`fixture-1 / 2 / 3`） |
| --- | --- | --- | --- | --- |
| `uniform`（均匀负载） | `90 × 3 = 270` | `30 req/s` | 100% 均匀流式（`ttft=25ms`，4 chunks × `12ms`） | 三实例一致：`worker_slots=4, mult=1.0` |
| `mixed_short_long`（长短请求混合） | `120 × 3 = 360` | `22 req/s` | 75% 短请求（`ttft=15ms`, 2×`8ms`，267 笔）/ 25% 长请求（`ttft=90ms`, 10×`45ms`，93 笔） | 三实例一致：`worker_slots=2, mult=1.0` |
| `slow_instance`（长短混合 + 单实例变慢） | `120 × 3 = 360` | `22 req/s` | 75% 短请求（275 笔）/ 25% 长请求（85 笔） | `fixture-1/2`: `slots=3, mult=1.0`；`fixture-3`: `slots=2, mult=4.0, base_ttft=120ms, inter_token=20ms` |

### 2. 三轮汇总对照结果

| 场景 | 策略 | 成功 / 总数（失败） | 首个内容增量延迟 Mean / P50 / P95 / P99（ms） | 端到端延迟 Mean / P50 / P95 / P99（ms） | 平均吞吐（req/s） | 各实例请求分配（`1 / 2 / 3`） | 各实例峰值在途（`fixture-1 / 2 / 3`） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `uniform` | Round Robin | `270 / 270 (0)` | `39.75 / 39.05 / 48.47 / 56.32` | `88.92 / 88.28 / 102.88 / 111.41` | `29.99` | `90 / 90 / 90` | `3 / 3 / 3` |
| `uniform` | **P2C** | `270 / 270 (0)` | `39.72 / 39.52 / 48.53 / 50.90` | `88.03 / 87.73 / 99.70 / 107.20` | `29.96` | `95 / 87 / 88` | `3 / 4 / 3` |
| `mixed_short_long` | Round Robin | `360 / 360 (0)` | `81.83 / 36.69 / 239.55 / 473.96`（Max `1022.03`） | `206.55 / 55.57 / 559.30 / 820.12`（Max `1089.20`） | `20.22` | `120 / 120 / 120` | `8 / 5 / 5` |
| `mixed_short_long` | **P2C** | `360 / 360 (0)` | `72.65 / 33.82 / 250.55 / 429.24`（Max `509.04`） | `198.20 / 51.32 / 559.23 / 811.41`（Max `917.24`） | `20.23` | `126 / 120 / 114` | `4 / 4 / 4` |
| `slow_instance` | Round Robin | `360 / 360 (0)` | `1964.37 / 41.38 / 11355.98 / 13857.01` | `2230.31 / 59.61 / 11537.35 / 15113.17` | `6.70` | `120 / 120 / 120`（慢实例占 `33.3%`） | `7 / 5 / 24` |
| `slow_instance` | **P2C** | `360 / 360 (0)` | **`159.42 / 33.41 / 669.30 / 2200.24`** | **`333.36 / 51.55 / 2085.16 / 2604.64`** | **`15.42`** | **`151 / 158 / 51`**（慢实例降至 `14.2%`） | **`6 / 5 / 7`** |

### 3. 逐轮原始明细

| 场景 | 策略 | 轮次 | 成功/总数 | 首增量 P95（ms） | 端到端 P95（ms） | 吞吐（req/s） | 实例请求分布（`1/2/3`） | 夹具峰值在途（`1/2/3`） | Prometheus 采样均值在途（`1/2/3`） |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `uniform` | RR | R1 | 90/90 | 49.42 | 101.45 | 31.08 | 31 / 30 / 29 | 3 / 3 / 3 | 0.84 / 0.88 / 0.80 |
| `uniform` | RR | R2 | 90/90 | 47.91 | 102.88 | 28.52 | 30 / 30 / 30 | 2 / 2 / 2 | 0.69 / 0.83 / 0.93 |
| `uniform` | RR | R3 | 90/90 | 48.76 | 105.30 | 30.36 | 29 / 30 / 31 | 2 / 3 / 3 | 0.79 / 0.64 / 0.71 |
| `uniform` | P2C | R1 | 90/90 | 48.86 | 101.58 | 31.02 | 33 / 28 / 29 | 3 / 4 / 3 | 0.77 / 0.92 / 0.81 |
| `uniform` | P2C | R2 | 90/90 | 48.30 | 102.54 | 28.58 | 30 / 31 / 29 | 3 / 3 / 3 | 0.93 / 0.86 / 0.66 |
| `uniform` | P2C | R3 | 90/90 | 47.51 | 97.37 | 30.28 | 32 / 28 / 30 | 3 / 2 / 3 | 0.79 / 0.75 / 0.79 |
| `mixed_short_long` | RR | R1 | 120/120 | 125.10 | 548.32 | 20.99 | 40 / 40 / 40 | 3 / 5 / 4 | 0.89 / 1.53 / 0.87 |
| `mixed_short_long` | RR | R2 | 120/120 | 367.58 | 655.08 | 19.78 | 40 / 40 / 40 | 8 / 5 / 5 | 1.91 / 1.54 / 1.29 |
| `mixed_short_long` | RR | R3 | 120/120 | 237.65 | 554.87 | 19.91 | 40 / 40 / 40 | 3 / 5 / 5 | 0.69 / 1.24 / 1.84 |
| `mixed_short_long` | P2C | R1 | 120/120 | 110.81 | 551.19 | 21.03 | 37 / 41 / 42 | 3 / 3 / 4 | 0.98 / 0.89 / 1.40 |
| `mixed_short_long` | P2C | R2 | 120/120 | 315.84 | 589.68 | 19.79 | 46 / 37 / 37 | 4 / 4 / 4 | 1.32 / 1.52 / 1.59 |
| `mixed_short_long` | P2C | R3 | 120/120 | 229.99 | 560.48 | 19.86 | 43 / 42 / 35 | 3 / 4 / 4 | 1.11 / 1.23 / 1.27 |
| `slow_instance` | RR | R1 | 120/120 | 10794.15 | 10855.28 | 6.91 | 40 / 40 / 40 | 7 / 3 / 24 | 0.39 / 0.38 / 14.08 |
| `slow_instance` | RR | R2 | 120/120 | 11571.86 | 12719.90 | 6.43 | 40 / 40 / 40 | 3 / 3 / 24 | 0.29 / 0.22 / 14.50 |
| `slow_instance` | RR | R3 | 120/120 | 10756.59 | 10898.94 | 6.77 | 40 / 40 / 40 | 2 / 5 / 24 | 0.22 / 0.40 / 13.90 |
| `slow_instance` | P2C | R1 | 120/120 | 686.74 | 1635.70 | 12.75 | 40 / 57 / 23 | 5 / 5 / 6 | 0.88 / 0.97 / 2.62 |
| `slow_instance` | P2C | R2 | 120/120 | 673.84 | 1522.20 | 15.07 | 62 / 45 / 13 | 6 / 4 / 5 | 0.97 / 0.95 / 2.67 |
| `slow_instance` | P2C | R3 | 120/120 | 553.48 | 2293.45 | 18.44 | 49 / 56 / 15 | 5 / 4 / 7 | 1.47 / 1.17 / 3.42 |

### 4. 调度结论与取舍分析

1. **均匀负载（`uniform`）**：P2C 与轮询几乎持平（首增量 P95 `48.53ms` vs `48.47ms`，端到端 P95 `99.70ms` vs `102.88ms`，吞吐 `29.96` vs `29.99 req/s`），说明 P2C 在均衡健康池下没有引入明显调度开销。
2. **长短请求混合（`mixed_short_long`）**：P2C 将单实例最大排队峰值在途从 `8` 降至 `4`（`-50%`），首增量均值从 `81.83ms` 降至 `72.65ms`（`-11.2%`），短请求首增量均值从 `64.49ms` 降至 `54.33ms`（`-15.7%`），首增量最大值从 `1022.03ms` 降至 `509.04ms`（`-50.2%`）；三轮各自的逐轮首增量 P95 均低于 RR（R1 `-11.4%`、R2 `-14.1%`、R3 `-3.2%`），合并分位 P95 受两副本各自维护本地在途计数与突发采样波动影响为 `250.55ms` vs `239.55ms`（`+4.6%`），端到端 P95 持平（`559.23ms` vs `559.30ms`，主要由 25% 长请求本身 ~540ms 服务时长主导）。
3. **单实例变慢（`slow_instance`）**：当 `fixture-3` 退化为慢节点时，轮询仍僵化分配 `33.3%`（`120/360`）流量，`fixture-3` 在途请求迅速打满客户端并发上限 `24`（平均在途 `13.9–14.5`），导致首增量 P95 飙升至 `11,355.98ms`、端到端 P95 达 `11,537.35ms`、吞吐跌至 `6.70 req/s`。P2C 借助在途计数自动把慢实例流量压低至 `14.2%`（`51/360`），`fixture-3` 峰值在途压至 `7`（平均 `2.6–3.4`），**首增量 P95 降至 `669.30ms`（`-94.1%`）、端到端 P95 降至 `2,085.16ms`（`-81.9%`）、成功吞吐提升至 `15.42 req/s`（`2.30×`）**。
4. **本地在途计数取舍**：参照 Envoy Least Request 设计，各 Go 副本仅使用本地进程内在途计数做 O(1) 随机二选一，避免每次选实例增加 Redis 网络 RTT 与可用性耦合；代价是两个副本间存在短暂局部视野滞后，但在慢节点持续堆积场景下仍可快速收敛。

## 三、故障与取消实验（场景 4–6）

### 1. 场景 4：首帧前 503 失败 → 自动换实例重试 → 连续失败摘除 → 半开探测 → 自动恢复

- **阶段 A（注入 `fixture-3` 返回 HTTP `503`）**：双租户经双副本共发 `42` 次请求，**`42/42` 全部返回 `200 OK`**；其中 `6` 次命中 `fixture-3` 的请求均在同一 `request_id` 下经 `attempt=2` 无感切换至健康实例（如样本 `dbed6813797c0da667384b3b83e9c648`：`attempt=1` 在 `maas-fixture-3:8081` 记 `failed/503`，`attempt=2` 在 `maas-fixture:8081` 记 `completed/200`）。两个副本各自累计 3 次连续失败后均将 `fixture-3` 摘除（`maas_upstream_ejections_total=2`，两副本 `maas_upstream_state{upstream_host="maas-fixture-3:8081",state="ejected"}=1`）。
- **阶段 B（冷却期内）**：紧接着再发 `12` 次请求，`12/12` 均在 `attempt=1` 直接路由到 `fixture-1/2`，**`fixture-3` 命中次数为 `0`**，不再浪费首帧重试开销。
- **阶段 C（恢复 `fixture-3` + 等待 `5.8s` > `5s` 冷却期）**：发送 `18` 次请求，两副本各自发起 1 次半开探测并成功（`maas_upstream_probes_total{result="success"}=2`、`maas_upstream_recoveries_total=2`），两副本 `state="healthy"` 恢复为 `1`，`fixture-3` 重新承接 `6` 次请求。

### 2. 场景 5：工具参数输出后断流（SDK + Cogent 工作台）

- **OpenAI SDK（`concurrency_limit=1`、`tpm_limit=400`）**：收到第一段工具参数分片后上游断流，网关不重试并立即中止下游连接；SDK 抛出 `RemoteProtocolError: peer closed connection without sending complete message body (incomplete chunked read)`。随后立刻在副本 2 发起新请求返回 `200 OK`（并发槽已即时释放），PostgreSQL 租户报表记录 `unknown_usage_requests=1`、`unknown_reserved_tokens=250`，`maas_upstream_stream_aborts_total{reason="incomplete_upstream_stream"}=2`。
- **Cogent 工作台联动**：
  - 正常工具调用 `run_91f91276ba00`：`completed`，2 轮网关请求，执行 `Glob` `1` 次，`total_tokens=3291`，`unknown=0`。
  - 工具分片断流 `run_967c1fbb4a8c`：`failed`，1 轮网关请求，**工具执行次数 `0`**，`unknown=1`。

### 3. 场景 6：客户端取消（SDK + Cogent 工作台）

- **OpenAI SDK（`concurrency_limit=1`）**：4 次流式工具请求在收到首个工具分片后主动断开客户端连接。上游夹具记录 `client_closed=4`，并发槽即时释放（后续请求立即返回 `200`），租户报表记 `cancelled_requests=4`、`unknown_usage_requests=4`。**关键验证**：取消前后两副本累计 `maas_upstream_ejections_total` 保持 `2 -> 2`（**0 次误摘除**），`maas_upstream_in_flight` 全部归 `0`。
- **Cogent 工作台取消**：`run_559f6477b8e9` 在首个工具分片后调用 `/cancel`，上游夹具收到连接 EOF，Run 进入 `cancelled`，**工具执行次数 `0`**，`unknown=1`。

## 四、现场交付演示实录（`examples/maas/live_demo.py`）

对应方案第四节现场演示流程，已固化为可执行脚本并保存实录至 [live_demo_transcript.json](maas-gateway-2026-12-02/live_demo_transcript.json)：

1. **打满租户 A 配额**：租户 A（`rpm_limit=3`）交替访问 `maas-gateway-1` 与 `maas-gateway-2`，前 3 次分别在实例 `3 / 2 / 3` 返回 `200`，第 4 次在 `maas-gateway-2` 返回 `429`（`X-Maas-Limit-Reason: rpm_limit_exceeded`、`Retry-After: 60`）。
2. **租户 B 继续请求**：租户 B 立即在 `maas-gateway-1` 与 `maas-gateway-2` 均返回 `200 OK`，不受租户 A 限流影响。
3. **切断工具参数流**：
   - SDK 收到 `RemoteProtocolError`（不误判完成）；
   - 租户 B（`concurrency_limit=1`）并发槽即时释放，副本 2 紧随请求返回 `200 OK`，租户账本单列 `unknown_usage_requests=1`（`unknown_reserved_tokens=170`）；
   - Cogent 工作台 Run `run_5dcb4c36f2bd` 进入 `failed`，**工具执行次数为 `0`**；
   - `maas-gateway-1` 的 `GET /metrics` 显示 `maas_gateway_info{...,lb_policy="p2c"} 1`、三实例 `maas_upstream_in_flight=0` 及精确的 `maas_upstream_stream_aborts_total` 计数。

## 五、原始数据文件索引

- 汇总 JSON（含机器配置、逐轮统计与故障验收明细）：[summary.json](maas-gateway-2026-12-02/summary.json)
- 逐笔请求原始记录（1,980 条 JSONL）：[raw_requests.jsonl](maas-gateway-2026-12-02/raw_requests.jsonl)
- 每 `100ms` Prometheus 在途采样序列（1,203 条 JSONL）：[inflight_samples.jsonl](maas-gateway-2026-12-02/inflight_samples.jsonl)
- 现场交付演示实录：[live_demo_transcript.json](maas-gateway-2026-12-02/live_demo_transcript.json)
- Prometheus `/metrics` 原始快照：
  - Round Robin：[metrics_round_robin_gw1.prom](maas-gateway-2026-12-02/metrics_round_robin_gw1.prom) · [metrics_round_robin_gw2.prom](maas-gateway-2026-12-02/metrics_round_robin_gw2.prom)
  - P2C：[metrics_p2c_gw1.prom](maas-gateway-2026-12-02/metrics_p2c_gw1.prom) · [metrics_p2c_gw2.prom](maas-gateway-2026-12-02/metrics_p2c_gw2.prom)
  - 故障实验后：[metrics_faults_gw1.prom](maas-gateway-2026-12-02/metrics_faults_gw1.prom) · [metrics_faults_gw2.prom](maas-gateway-2026-12-02/metrics_faults_gw2.prom)
