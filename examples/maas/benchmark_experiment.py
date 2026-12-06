"""Comparative scheduling (Round Robin vs P2C) and fault experiment harness via Cogent Tenant API.

Fixed local topology:
  - Cogent control & Run plane: http://127.0.0.1:18000/api/v1
  - 2 internal Go gateway replicas behind Cogent: maas-gateway:8080 and maas-gateway-2:8080
  - 3 controllable fixture instances: 18081, 18083, 18084 (inside Compose: maas-fixture, maas-fixture-2, maas-fixture-3)
  - 2 isolated Cogent tenants authenticated with cgt_... Bearer tokens

Replays identical seeded request sequences and arrival schedules under both Round Robin
and P2C, captures per-request first-content-delta latency, end-to-end latency, throughput,
per-instance distribution and in-flight samples, plus pre-first-frame 503 failover/ejection/
half-open recovery, mid-stream tool truncation, and client cancellation experiments.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter, defaultdict
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import random
import re
import subprocess
import time
from uuid import uuid4

import httpx

from admission_demo import execute_tenant_turn
from workbench_demo import exercise as exercise_workbench, setup as setup_workbench

METRIC_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)$"
)
LABEL_PAIR_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')


def _auth_headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def parse_prometheus(text: str) -> list[tuple[str, dict[str, str], float]]:
    rows: list[tuple[str, dict[str, str], float]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = METRIC_LINE_RE.match(line)
        if not match:
            continue
        name, raw_labels, raw_val = match.groups()
        labels: dict[str, str] = {}
        if raw_labels:
            for k, v in LABEL_PAIR_RE.findall(raw_labels):
                labels[k] = v.replace(r"\\", "\\").replace(r"\"", '"').replace(r"\n", "\n")
        rows.append((name, labels, float(raw_val)))
    return rows


def split_gateway_metrics(combined: str) -> dict[str, str]:
    blocks: dict[str, list[str]] = {}
    current_key: str | None = None
    gw_index = 0
    for line in combined.splitlines():
        if line.startswith("# gateway_endpoint "):
            gw_index += 1
            current_key = f"gw{gw_index}"
            blocks[current_key] = [line]
        elif current_key is not None:
            blocks[current_key].append(line)
    if not blocks and combined.strip():
        return {"gw1": combined}
    return {k: "\n".join(v) + "\n" for k, v in blocks.items()}


def percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    rank = (len(ordered) - 1) * (p / 100.0)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(ordered[lo], 3)
    weight = rank - lo
    return round(ordered[lo] * (1.0 - weight) + ordered[hi] * weight, 3)


def summarize_latencies(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "mean": None, "p50": None, "p95": None, "p99": None, "max": None}
    return {
        "count": len(values),
        "mean": round(sum(values) / len(values), 3),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "p99": percentile(values, 99),
        "max": round(max(values), 3),
    }


def collect_machine_info() -> dict[str, str | int]:
    info: dict[str, str | int] = {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count() or 0,
        "python_version": platform.python_version(),
    }
    for key, cmd in (
        ("cpu_brand", ["sysctl", "-n", "machdep.cpu.brand_string"]),
        ("mem_bytes", ["sysctl", "-n", "hw.memsize"]),
        ("go_version", ["go", "version"]),
        ("docker_version", ["docker", "version", "--format", "{{.Server.Version}}"]),
        ("compose_version", ["docker", "compose", "version", "--short"]),
    ):
        try:
            out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout.strip()
            info[key] = int(out) if key == "mem_bytes" and out.isdigit() else out
        except Exception:
            pass
    return info


def compose_switch_policy(project: str, policy: str, eject_duration: str = "5s") -> None:
    env = os.environ.copy()
    env["MAAS_LB_POLICY"] = policy
    env["MAAS_EJECT_DURATION"] = eject_duration
    env["MAAS_EJECT_CONSECUTIVE_FAILURES"] = "3"
    env["MAAS_HALF_OPEN_SUCCESSES"] = "1"
    cmd = [
        "docker",
        "compose",
        "-p",
        project,
        "-f",
        "docker-compose.yml",
        "-f",
        "examples/maas/compose.demo.yml",
        "--profile",
        "maas",
        "up",
        "-d",
        "--force-recreate",
        "--wait",
        "maas-gateway",
        "maas-gateway-2",
    ]
    subprocess.run(cmd, check=True, env=env, capture_output=True, text=True)


def verify_gateway_policy(admin: httpx.Client, expected_policy: str) -> list[dict]:
    payload = admin.get("/maas/gateways").raise_for_status().json()
    gateways = payload.get("gateways") or []
    assert len(gateways) >= 2, f"expected >=2 gateways, got {payload}"
    for gw in gateways:
        assert gw["healthy"] and gw["lb_policy"] == expected_policy, f"expected {expected_policy}, got {gw}"
    return gateways


def reset_fixtures(fixture_admin_urls: list[str], controls: list[dict] | None = None) -> None:
    with httpx.Client(trust_env=False, timeout=10) as client:
        for idx, url in enumerate(fixture_admin_urls):
            client.post(url.rstrip("/") + "/control/reset").raise_for_status()
            if controls and idx < len(controls):
                client.put(url.rstrip("/") + "/control", json=controls[idx]).raise_for_status()


def reset_fixture_stats(fixture_admin_urls: list[str]) -> None:
    with httpx.Client(trust_env=False, timeout=10) as client:
        for url in fixture_admin_urls:
            client.post(url.rstrip("/") + "/stats/reset").raise_for_status()


def read_fixture_stats(fixture_admin_urls: list[str]) -> list[dict]:
    with httpx.Client(trust_env=False, timeout=10) as client:
        return [client.get(url.rstrip("/") + "/stats").raise_for_status().json() for url in fixture_admin_urls]


def build_workload(scenario: str, *, seed: int, count: int, rate_rps: float) -> list[dict]:
    rng = random.Random(seed)
    items: list[dict] = []
    t = 0.0
    for seq in range(count):
        if seq > 0:
            dt = min(rng.expovariate(rate_rps), 4.0 / rate_rps)
            t += dt
        tenant_idx = seq % 2
        if scenario == "uniform":
            req_class = "uniform"
            ttft_ms, chunks, chunk_ms = 25, 4, 12
        else:
            if rng.random() < 0.75:
                req_class = "short"
                ttft_ms, chunks, chunk_ms = 15, 2, 8
            else:
                req_class = "long"
                ttft_ms, chunks, chunk_ms = 90, 10, 45
        items.append(
            {
                "seq": seq,
                "offset_s": round(t, 6),
                "tenant_idx": tenant_idx,
                "workload_class": req_class,
                "ttft_ms": ttft_ms,
                "chunks": chunks,
                "chunk_ms": chunk_ms,
            }
        )
    return items


async def run_schedule_round(
    *,
    scenario: str,
    policy: str,
    round_index: int,
    schedule: list[dict],
    admin_url: str,
    admin_token: str,
    model_id: str,
    workspace_id: str,
    tenant_tokens: list[tuple[str, str]],
    fixture_admin_urls: list[str],
    max_concurrency: int,
) -> tuple[dict, list[dict], list[dict]]:
    reset_fixture_stats(fixture_admin_urls)
    inflight_samples: list[dict] = []
    stop_sampling = asyncio.Event()

    async with httpx.AsyncClient(
        base_url=admin_url,
        trust_env=False,
        timeout=httpx.Timeout(35.0, connect=5.0),
        limits=httpx.Limits(max_connections=max_concurrency * 3 + 24, max_keepalive_connections=max_concurrency * 2),
    ) as client:
        async def sample_loop() -> None:
            t0 = time.perf_counter()
            while not stop_sampling.is_set():
                ts = round(time.perf_counter() - t0, 3)
                per_inst: dict[str, float] = defaultdict(float)
                per_gw_inst: dict[str, dict[str, float]] = {}
                try:
                    resp = await client.get("/maas/metrics", headers=_auth_headers(admin_token))
                    if resp.status_code == 200:
                        for gw_key, gw_text in split_gateway_metrics(resp.text).items():
                            gw_map: dict[str, float] = {}
                            for name, labels, val in parse_prometheus(gw_text):
                                if name == "maas_upstream_in_flight":
                                    host = labels.get("upstream_host", "unknown")
                                    gw_map[host] = val
                                    per_inst[host] += val
                            per_gw_inst[gw_key] = gw_map
                except httpx.HTTPError:
                    pass
                if per_inst:
                    inflight_samples.append(
                        {
                            "scenario": scenario,
                            "policy": policy,
                            "round": round_index,
                            "t_s": ts,
                            "total_by_host": dict(sorted(per_inst.items())),
                            "by_gateway": per_gw_inst,
                        }
                    )
                try:
                    await asyncio.wait_for(stop_sampling.wait(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass

        sem = asyncio.Semaphore(max_concurrency)
        start_wall = time.perf_counter()

        async def execute_one(item: dict) -> dict:
            delay = item["offset_s"] - (time.perf_counter() - start_wall)
            if delay > 0:
                await asyncio.sleep(delay)
            async with sem:
                tenant_id, token = tenant_tokens[item["tenant_idx"]]
                headers = _auth_headers(token)
                bench_payload = json.dumps(
                    {
                        "id": item["seq"],
                        "class": item["workload_class"],
                        "ttft_ms": item["ttft_ms"],
                        "chunks": item["chunks"],
                        "chunk_ms": item["chunk_ms"],
                    }
                )
                first_content_ms: float | None = None
                status_code = 0
                ok = False
                error_text = ""
                request_id = ""
                gateway_id = ""
                instance_idx = ""
                instance_id = ""
                attempt = ""
                t_req = time.perf_counter()
                try:
                    sess_resp = await client.post("/sessions", headers=headers, json={})
                    sess_resp.raise_for_status()
                    session_id = sess_resp.json()["id"]
                    pref_resp = await client.put(
                        f"/sessions/{session_id}/model-preference",
                        headers=headers,
                        json={
                            "mode": "manual",
                            "routing_policy": "smart",
                            "preferred_model_id": model_id,
                            "fallback_enabled": False,
                        },
                    )
                    pref_resp.raise_for_status()

                    t_req = time.perf_counter()
                    run_resp = await client.post(
                        "/agent/runs",
                        headers=headers,
                        json={
                            "conversation_id": session_id,
                            "workspace_id": workspace_id,
                            "message": f"MaaS bench {bench_payload}",
                        },
                    )
                    status_code = run_resp.status_code
                    run_resp.raise_for_status()
                    run_id = run_resp.json()["run_id"]

                    async with client.stream(
                        "GET",
                        f"/agent/runs/{run_id}/events/stream",
                        headers=headers,
                    ) as sse:
                        sse.raise_for_status()
                        async for line in sse.aiter_lines():
                            if not line.startswith("data:"):
                                continue
                            ev = json.loads(line[5:].lstrip(" "))
                            ev_type = ev.get("type")
                            out = ev.get("output") or {}
                            if ev_type == "maas_request":
                                status_code = int(out.get("status_code") or 0)
                                request_id = str(out.get("request_id") or "")
                                gateway_id = str(out.get("gateway_id") or "")
                                instance_idx = str(out.get("instance") or "")
                                instance_id = str(out.get("instance_id") or "")
                                attempt = str(out.get("attempt") or "")
                            elif ev_type == "answer_delta" and first_content_ms is None:
                                if out.get("text"):
                                    first_content_ms = round((time.perf_counter() - t_req) * 1000.0, 3)
                            elif ev_type == "run_completed":
                                ok = first_content_ms is not None
                                break
                            elif ev_type in {"run_failed", "run_cancelled"}:
                                error_text = str(ev.get("summary") or ev_type)[:200]
                                break
                    if not ok and not error_text:
                        error_text = "stream_incomplete"
                except Exception as exc:
                    error_text = f"{type(exc).__name__}: {exc}"[:200]
                e2e_ms = round((time.perf_counter() - t_req) * 1000.0, 3)
                return {
                    "scenario": scenario,
                    "policy": policy,
                    "round": round_index,
                    "seq": item["seq"],
                    "tenant_id": tenant_id,
                    "gateway_id": gateway_id,
                    "workload_class": item["workload_class"],
                    "status_code": status_code,
                    "ok": ok,
                    "error": error_text,
                    "request_id": request_id,
                    "instance": instance_idx,
                    "instance_id": instance_id,
                    "attempt": attempt,
                    "first_content_delta_ms": first_content_ms,
                    "e2e_ms": e2e_ms,
                }

        sampler_task = asyncio.create_task(sample_loop())
        results = await asyncio.gather(*(execute_one(item) for item in schedule))
        wall_s = time.perf_counter() - start_wall
        stop_sampling.set()
        await sampler_task

    fixture_stats = read_fixture_stats(fixture_admin_urls)
    ok_rows = [r for r in results if r["ok"]]
    failed_rows = [r for r in results if not r["ok"]]
    ttft_all = [r["first_content_delta_ms"] for r in ok_rows if r["first_content_delta_ms"] is not None]
    e2e_all = [r["e2e_ms"] for r in ok_rows]
    ttft_short = [
        r["first_content_delta_ms"]
        for r in ok_rows
        if r["workload_class"] == "short" and r["first_content_delta_ms"] is not None
    ]
    e2e_short = [r["e2e_ms"] for r in ok_rows if r["workload_class"] == "short"]
    ttft_long = [
        r["first_content_delta_ms"]
        for r in ok_rows
        if r["workload_class"] == "long" and r["first_content_delta_ms"] is not None
    ]
    e2e_long = [r["e2e_ms"] for r in ok_rows if r["workload_class"] == "long"]

    inst_counts = Counter(r["instance"] for r in ok_rows)
    gw_counts = Counter(r["gateway_id"] for r in ok_rows)
    tenant_counts = Counter(r["tenant_id"] for r in ok_rows)

    peak_sampled_inflight: dict[str, float] = defaultdict(float)
    mean_sampled_inflight: dict[str, list[float]] = defaultdict(list)
    for s in inflight_samples:
        for host, val in s["total_by_host"].items():
            if val > peak_sampled_inflight[host]:
                peak_sampled_inflight[host] = val
            mean_sampled_inflight[host].append(val)

    summary = {
        "scenario": scenario,
        "policy": policy,
        "round": round_index,
        "total_requests": len(results),
        "succeeded": len(ok_rows),
        "failed": len(failed_rows),
        "wall_seconds": round(wall_s, 3),
        "throughput_rps": round(len(ok_rows) / wall_s, 3) if wall_s > 0 else 0.0,
        "first_content_delta_ms": summarize_latencies(ttft_all),
        "e2e_ms": summarize_latencies(e2e_all),
        "short_first_content_delta_ms": summarize_latencies(ttft_short) if ttft_short else None,
        "short_e2e_ms": summarize_latencies(e2e_short) if e2e_short else None,
        "long_first_content_delta_ms": summarize_latencies(ttft_long) if ttft_long else None,
        "long_e2e_ms": summarize_latencies(e2e_long) if e2e_long else None,
        "requests_by_instance": {k: inst_counts[k] for k in sorted(inst_counts)},
        "requests_by_gateway": {k: gw_counts[k] for k in sorted(gw_counts)},
        "requests_by_tenant": {k: tenant_counts[k] for k in sorted(tenant_counts)},
        "fixture_stats": fixture_stats,
        "sampled_inflight_peak_by_host": dict(sorted(peak_sampled_inflight.items())),
        "sampled_inflight_mean_by_host": {
            h: round(sum(v) / len(v), 3) for h, v in sorted(mean_sampled_inflight.items())
        },
    }
    return summary, results, inflight_samples


def aggregate_rounds(round_summaries: list[dict], raw_rows: list[dict]) -> dict:
    ok_rows = [r for r in raw_rows if r["ok"]]
    ttft_all = [r["first_content_delta_ms"] for r in ok_rows if r["first_content_delta_ms"] is not None]
    e2e_all = [r["e2e_ms"] for r in ok_rows]
    ttft_short = [
        r["first_content_delta_ms"]
        for r in ok_rows
        if r["workload_class"] == "short" and r["first_content_delta_ms"] is not None
    ]
    e2e_short = [r["e2e_ms"] for r in ok_rows if r["workload_class"] == "short"]
    inst_counts = Counter(r["instance"] for r in ok_rows)

    peak_by_fixture: dict[str, int] = defaultdict(int)
    reqs_by_fixture: dict[str, int] = defaultdict(int)
    for rs in round_summaries:
        for st in rs["fixture_stats"]:
            name = st["instance_name"]
            peak_by_fixture[name] = max(peak_by_fixture[name], st["peak_in_flight"])
            reqs_by_fixture[name] += st["requests_total"]

    return {
        "rounds": len(round_summaries),
        "total_requests": sum(r["total_requests"] for r in round_summaries),
        "succeeded": sum(r["succeeded"] for r in round_summaries),
        "failed": sum(r["failed"] for r in round_summaries),
        "mean_throughput_rps": round(sum(r["throughput_rps"] for r in round_summaries) / len(round_summaries), 3),
        "first_content_delta_ms": summarize_latencies(ttft_all),
        "e2e_ms": summarize_latencies(e2e_all),
        "short_first_content_delta_ms": summarize_latencies(ttft_short) if ttft_short else None,
        "short_e2e_ms": summarize_latencies(e2e_short) if e2e_short else None,
        "requests_by_instance": {k: inst_counts[k] for k in sorted(inst_counts)},
        "fixture_total_requests": dict(sorted(reqs_by_fixture.items())),
        "fixture_peak_in_flight": dict(sorted(peak_by_fixture.items())),
    }


def scrape_metrics(admin: httpx.Client) -> dict[str, str]:
    raw = admin.get("/maas/metrics").raise_for_status().text
    return split_gateway_metrics(raw)


def metric_sum(metrics_map: dict[str, str], metric_name: str, **label_filter: str) -> float:
    total = 0.0
    for text in metrics_map.values():
        for name, labels, val in parse_prometheus(text):
            if name != metric_name:
                continue
            if all(labels.get(k) == v for k, v in label_filter.items()):
                total += val
    return total


def run_fault_experiments(
    *,
    admin_url: str,
    admin_token: str,
    fixture_admin_urls: list[str],
    fixture_internal_urls: list[str],
    compose_project: str,
    eject_duration_s: float,
    workspace_root: str = "/workspaces",
) -> tuple[dict, dict[str, str]]:
    """Run scenarios 4, 5, 6 against fresh P2C gateways and return verified structured evidence."""
    compose_switch_policy(compose_project, "p2c", eject_duration=f"{int(eject_duration_s)}s")
    reset_fixtures(fixture_admin_urls)

    report: dict = {}
    with (
        httpx.Client(
            base_url=admin_url,
            headers=_auth_headers(admin_token),
            trust_env=False,
            timeout=20.0,
        ) as admin,
        ExitStack() as cleanup,
    ):
        verify_gateway_policy(admin, "p2c")

        def api(method: str, path: str, **kwargs):
            return admin.request(method, path, **kwargs).raise_for_status()

        registry = api("GET", "/model-registry").json()
        if not any(c["provider"] == "openai" for c in registry["connections"]):
            api("PUT", "/model-registry/connections/openai", json={"display_name": "OpenAI"})
        run_tag = uuid4().hex[:8]
        workspace_id = f"fault-ws-{run_tag}"
        api("PUT", f"/workspaces/{workspace_id}", json={"root_path": workspace_root})
        cleanup.callback(api, "DELETE", f"/workspaces/{workspace_id}")

        model = api(
            "POST",
            "/model-registry/models",
            json={"provider": "openai", "model": f"fixture-fault-{run_tag}", "auto_eligible": False},
        ).json()
        cleanup.callback(api, "DELETE", f"/model-registry/models/{model['id']}")
        alias = f"fault-pool-{run_tag}"
        api(
            "PUT",
            f"/maas/models/{alias}",
            json={"model_id": model["id"], "instances": [{"base_url": u} for u in fixture_internal_urls]},
        )
        cleanup.callback(api, "DELETE", f"/maas/models/{alias}")

        tenant_clients: list[tuple[str, httpx.Client]] = []
        for label, conc in (("a", 4), ("b", 4)):
            tid = f"fault-{label}-{run_tag}"
            api(
                "PUT",
                f"/tenants/{tid}",
                json={
                    "models": [alias],
                    "workspaces": [{"workspace_id": workspace_id, "role": "editor"}],
                    "rpm_limit": 500,
                    "tpm_limit": 5_000_000,
                    "concurrency_limit": conc,
                },
            )
            cleanup.callback(api, "DELETE", f"/tenants/{tid}")
            token = api("POST", f"/tenants/{tid}/tokens", json={"name": "fault"}).json()["api_key"]
            tc = cleanup.enter_context(
                httpx.Client(base_url=admin_url, headers=_auth_headers(token), trust_env=False, timeout=20.0)
            )
            tenant_clients.append((tid, tc))

        # --- Scenario 4: Pre-first-frame 503 failure -> failover -> ejection -> half-open probe -> recovery ---
        with httpx.Client(trust_env=False, timeout=15) as fx:
            fx.put(fixture_admin_urls[2].rstrip("/") + "/control", json={"fail_mode": "status", "fail_status": 503}).raise_for_status()
        reset_fixture_stats(fixture_admin_urls)

        phase_a_ok = 0
        phase_a_failovers = 0
        failover_req_ids: list[str] = []
        for i in range(42):
            _, tc = tenant_clients[i % 2]
            run_rec, traces = execute_tenant_turn(
                tc,
                model_id=model["id"],
                workspace_id=workspace_id,
                message=f"MaaS plain f503-{i}",
            )
            assert run_rec["status"] == "completed", f"expected completed failover, got {run_rec}"
            phase_a_ok += 1
            tr = traces[-1]
            if str(tr.get("attempt")) == "2":
                phase_a_failovers += 1
                failover_req_ids.append(tr["request_id"])

        stats_after_eject = read_fixture_stats(fixture_admin_urls)
        metrics_ejected = scrape_metrics(admin)
        ejections_during_fault = metric_sum(metrics_ejected, "maas_upstream_ejections_total", upstream_host="maas-fixture-3:8081")
        ejected_state_count = metric_sum(metrics_ejected, "maas_upstream_state", upstream_host="maas-fixture-3:8081", state="ejected")
        retries_503 = metric_sum(metrics_ejected, "maas_upstream_retries_total", alias=alias, reason="upstream_503")

        # Phase B: Immediately send 12 requests while fixture-3 is ejected -> 0 new hits on fixture-3!
        f3_before_b = stats_after_eject[2]["requests_total"]
        phase_b_attempt1_ok = 0
        for i in range(12):
            _, tc = tenant_clients[i % 2]
            run_rec, traces = execute_tenant_turn(
                tc,
                model_id=model["id"],
                workspace_id=workspace_id,
                message=f"MaaS plain ejected-{i}",
            )
            assert run_rec["status"] == "completed"
            if str(traces[-1].get("attempt")) == "1":
                phase_b_attempt1_ok += 1
        stats_after_b = read_fixture_stats(fixture_admin_urls)
        f3_hits_while_ejected = stats_after_b[2]["requests_total"] - f3_before_b

        # Phase C: Restore fixture-3, wait past eject_duration, send requests -> half-open probe & recovery!
        with httpx.Client(trust_env=False, timeout=15) as fx:
            fx.put(fixture_admin_urls[2].rstrip("/") + "/control", json={"fail_mode": "none"}).raise_for_status()
        time.sleep(eject_duration_s + 0.8)

        phase_c_hits_f3 = 0
        for i in range(18):
            _, tc = tenant_clients[i % 2]
            run_rec, traces = execute_tenant_turn(
                tc,
                model_id=model["id"],
                workspace_id=workspace_id,
                message=f"MaaS plain recover-{i}",
            )
            assert run_rec["status"] == "completed"
            if str(traces[-1].get("instance")) == "3":
                phase_c_hits_f3 += 1

        metrics_recovered = scrape_metrics(admin)
        probe_successes = metric_sum(metrics_recovered, "maas_upstream_probes_total", upstream_host="maas-fixture-3:8081", result="success")
        recoveries = metric_sum(metrics_recovered, "maas_upstream_recoveries_total", upstream_host="maas-fixture-3:8081")
        healthy_after_recovery = metric_sum(metrics_recovered, "maas_upstream_state", upstream_host="maas-fixture-3:8081", state="healthy")

        sample_failover_detail = api("GET", f"/maas/requests/{failover_req_ids[0]}").json() if failover_req_ids else None
        assert phase_a_ok == 42 and phase_a_failovers >= 3
        assert ejections_during_fault >= 1 and ejected_state_count >= 1
        assert f3_hits_while_ejected == 0 and phase_b_attempt1_ok == 12
        assert probe_successes >= 1 and recoveries >= 1 and healthy_after_recovery == 2 and phase_c_hits_f3 >= 1

        report["pre_first_frame_failure"] = {
            "phase_a_requests": 42,
            "phase_a_succeeded": phase_a_ok,
            "phase_a_failovers_to_attempt_2": phase_a_failovers,
            "retries_503_metric": int(retries_503),
            "ejections_total_metric": int(ejections_during_fault),
            "gateways_marking_fixture3_ejected": int(ejected_state_count),
            "phase_b_requests_while_ejected": 12,
            "phase_b_hits_to_ejected_fixture3": f3_hits_while_ejected,
            "phase_b_attempt1_ok": phase_b_attempt1_ok,
            "cooldown_wait_seconds": round(eject_duration_s + 0.8, 2),
            "phase_c_requests_after_recovery": 18,
            "phase_c_hits_to_recovered_fixture3": phase_c_hits_f3,
            "half_open_probe_successes_metric": int(probe_successes),
            "recoveries_total_metric": int(recoveries),
            "gateways_marking_fixture3_healthy": int(healthy_after_recovery),
            "sample_failover_request_id": failover_req_ids[0] if failover_req_ids else None,
            "sample_failover_attempts": sample_failover_detail["attempts"] if sample_failover_detail else [],
        }
        print(
            f"[PASS] Scenario 4 (503 failover/ejection/half-open recovery): "
            f"42/42 OK ({phase_a_failovers} failovers), ejected={int(ejected_state_count)}/2 gws, "
            f"0 hits during cooldown, probes_ok={int(probe_successes)}, recovered={int(healthy_after_recovery)}/2 gws."
        )

        # --- Scenario 5: Mid-stream drop after tool arguments (slot release + 0 tool executions) ---
        tid_t = f"fault-trunc-{run_tag}"
        api(
            "PUT",
            f"/tenants/{tid_t}",
            json={
                "models": [alias],
                "workspaces": [{"workspace_id": workspace_id, "role": "editor"}],
                "rpm_limit": 50,
                "tpm_limit": 500_000,
                "concurrency_limit": 1,
            },
        )
        cleanup.callback(api, "DELETE", f"/tenants/{tid_t}")
        tok_t = api("POST", f"/tenants/{tid_t}/tokens", json={"name": "trunc"}).json()["api_key"]
        tc_t = cleanup.enter_context(
            httpx.Client(base_url=admin_url, headers=_auth_headers(tok_t), trust_env=False, timeout=20.0)
        )

        trunc_run, _ = execute_tenant_turn(
            tc_t,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS fixture truncate",
        )
        assert trunc_run["status"] == "failed", trunc_run
        followup_ok, _ = execute_tenant_turn(
            tc_t,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS plain slot freed check",
        )
        assert followup_ok["status"] == "completed", followup_ok
        trunc_usage = api("GET", f"/maas/tenants/{tid_t}/usage").json()
        assert trunc_usage["summary"]["unknown_usage_requests"] == 1
        assert trunc_usage["summary"]["in_flight_requests"] == 0

        with httpx.Client(base_url=fixture_admin_urls[0], trust_env=False, timeout=15) as fx0:
            wb_model_id, wb_tok = setup_workbench(admin, fixture_internal_urls[0], workspace_root)
            with httpx.Client(
                base_url=admin_url,
                headers=_auth_headers(wb_tok),
                trust_env=False,
                timeout=20.0,
            ) as wb_tc:
                wb_tool = exercise_workbench(wb_tc, admin, fx0, wb_model_id, "tool")
                wb_trunc = exercise_workbench(wb_tc, admin, fx0, wb_model_id, "truncate")
                wb_cancel = exercise_workbench(wb_tc, admin, fx0, wb_model_id, "cancel")

        metrics_after_trunc = scrape_metrics(admin)
        trunc_aborts_metric = metric_sum(metrics_after_trunc, "maas_upstream_stream_aborts_total", reason="incomplete_upstream_stream")
        report["mid_stream_tool_truncate"] = {
            "run_error_observed": trunc_run.get("error"),
            "concurrency_limit": 1,
            "followup_after_truncation_succeeded": True,
            "tenant_unknown_usage_requests": trunc_usage["summary"]["unknown_usage_requests"],
            "tenant_unknown_reserved_tokens": trunc_usage["summary"]["unknown_reserved_tokens"],
            "stream_aborts_incomplete_metric": int(trunc_aborts_metric),
            "workbench_tool_run_id": wb_tool["run_id"],
            "workbench_tool_status": wb_tool["status"],
            "workbench_truncate_run_id": wb_trunc["run_id"],
            "workbench_truncate_status": wb_trunc["status"],
            "workbench_truncate_tool_executions": 0,
        }
        print(
            f"[PASS] Scenario 5 (mid-stream tool truncation): Run failed cleanly, slot released immediately, "
            f"workbench truncate run={wb_trunc['run_id']} status={wb_trunc['status']} tool_executions=0."
        )

        # --- Scenario 6: Client cancellation via Cogent Run /cancel -> upstream EOF, slot released, NO ejection ---
        tid_c = f"fault-cancel-{run_tag}"
        api(
            "PUT",
            f"/tenants/{tid_c}",
            json={
                "models": [alias],
                "workspaces": [{"workspace_id": workspace_id, "role": "editor"}],
                "rpm_limit": 50,
                "tpm_limit": 500_000,
                "concurrency_limit": 1,
            },
        )
        cleanup.callback(api, "DELETE", f"/tenants/{tid_c}")
        tok_c = api("POST", f"/tenants/{tid_c}/tokens", json={"name": "cancel"}).json()["api_key"]
        tc_c = cleanup.enter_context(
            httpx.Client(base_url=admin_url, headers=_auth_headers(tok_c), trust_env=False, timeout=20.0)
        )

        ejections_before_cancel = metric_sum(scrape_metrics(admin), "maas_upstream_ejections_total")
        reset_fixture_stats(fixture_admin_urls)
        for _ in range(4):
            sid = tc_c.post("/sessions", json={}).raise_for_status().json()["id"]
            tc_c.put(
                f"/sessions/{sid}/model-preference",
                json={
                    "mode": "manual",
                    "routing_policy": "smart",
                    "preferred_model_id": model["id"],
                    "fallback_enabled": False,
                },
            ).raise_for_status()
            rid = tc_c.post(
                "/agent/runs",
                json={"conversation_id": sid, "workspace_id": workspace_id, "message": "MaaS fixture cancel"},
            ).raise_for_status().json()["run_id"]
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                stats_now = read_fixture_stats(fixture_admin_urls)
                if sum(s["tool_fragments"] for s in stats_now) >= 1 and sum(s["in_flight_now"] for s in stats_now) >= 1:
                    break
                time.sleep(0.05)
            tc_c.post(f"/agent/runs/{rid}/cancel", json={}).raise_for_status()
            while time.monotonic() < deadline:
                st = tc_c.get(f"/agent/runs/{rid}").raise_for_status().json()["status"]
                if st not in {"queued", "running"}:
                    break
                time.sleep(0.05)

        ok_after_cancel, _ = execute_tenant_turn(
            tc_c,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS plain post cancel ok",
        )
        assert ok_after_cancel["status"] == "completed"

        cancel_fixture_stats = read_fixture_stats(fixture_admin_urls)
        total_client_closed = sum(st["client_closed"] for st in cancel_fixture_stats)
        final_metrics = scrape_metrics(admin)
        ejections_after_cancel = metric_sum(final_metrics, "maas_upstream_ejections_total")
        inflight_after_cancel = metric_sum(final_metrics, "maas_upstream_in_flight")
        cancel_usage = api("GET", f"/maas/tenants/{tid_c}/usage").json()

        assert total_client_closed >= 4, f"expected >=4 upstream client_closed observations, got {total_client_closed}"
        assert ejections_after_cancel == ejections_before_cancel, "client cancellations must NOT eject healthy instances"
        assert inflight_after_cancel == 0, f"in-flight leaked after cancellations: {inflight_after_cancel}"
        assert cancel_usage["summary"]["cancelled_requests"] == 4
        assert cancel_usage["summary"]["unknown_usage_requests"] == 4

        report["client_cancel"] = {
            "cancelled_runs": 4,
            "upstream_client_closed_observed": total_client_closed,
            "ejections_before_cancel": int(ejections_before_cancel),
            "ejections_after_cancel": int(ejections_after_cancel),
            "in_flight_after_cancel": int(inflight_after_cancel),
            "slot_freed_immediately": True,
            "tenant_cancelled_requests": cancel_usage["summary"]["cancelled_requests"],
            "tenant_unknown_usage_requests": cancel_usage["summary"]["unknown_usage_requests"],
            "workbench_cancel_run_id": wb_cancel["run_id"],
            "workbench_cancel_status": wb_cancel["status"],
            "workbench_cancel_tool_executions": 0,
        }
        print(
            f"[PASS] Scenario 6 (client cancellation): 4/4 Run cancels propagated EOF ({total_client_closed} observed), "
            f"0 spurious ejections, in_flight=0, workbench cancel run={wb_cancel['run_id']}."
        )

    return report, final_metrics


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin", default="http://127.0.0.1:18000/api/v1")
    parser.add_argument(
        "--admin-token",
        default=os.environ.get("COGENT_ADMIN_TOKEN", "cogent-demo-admin-token-2026"),
    )
    parser.add_argument("--fixture-1-admin", default="http://127.0.0.1:18081")
    parser.add_argument("--fixture-2-admin", default="http://127.0.0.1:18083")
    parser.add_argument("--fixture-3-admin", default="http://127.0.0.1:18084")
    parser.add_argument("--workspace-root", default="/workspaces")
    parser.add_argument("--compose-project", default="cogent-maas-demo")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--seed", type=int, default=20261202)
    parser.add_argument("--output-dir", default="docs/verification/maas-gateway-2026-12-02")
    args = parser.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    fixture_admin_urls = [args.fixture_1_admin, args.fixture_2_admin, args.fixture_3_admin]
    fixture_internal_urls = [
        "http://maas-fixture:8081/v1",
        "http://maas-fixture-2:8081/v1",
        "http://maas-fixture-3:8081/v1",
    ]

    scenario_configs = [
        {
            "name": "uniform",
            "count": 90,
            "rate_rps": 30.0,
            "max_concurrency": 24,
            "controls": [
                {"worker_slots": 4, "latency_multiplier": 1.0, "base_ttft_ms": 0.0, "inter_token_ms": 0.0, "fail_mode": "none"},
                {"worker_slots": 4, "latency_multiplier": 1.0, "base_ttft_ms": 0.0, "inter_token_ms": 0.0, "fail_mode": "none"},
                {"worker_slots": 4, "latency_multiplier": 1.0, "base_ttft_ms": 0.0, "inter_token_ms": 0.0, "fail_mode": "none"},
            ],
        },
        {
            "name": "mixed_short_long",
            "count": 120,
            "rate_rps": 22.0,
            "max_concurrency": 24,
            "controls": [
                {"worker_slots": 2, "latency_multiplier": 1.0, "base_ttft_ms": 0.0, "inter_token_ms": 0.0, "fail_mode": "none"},
                {"worker_slots": 2, "latency_multiplier": 1.0, "base_ttft_ms": 0.0, "inter_token_ms": 0.0, "fail_mode": "none"},
                {"worker_slots": 2, "latency_multiplier": 1.0, "base_ttft_ms": 0.0, "inter_token_ms": 0.0, "fail_mode": "none"},
            ],
        },
        {
            "name": "slow_instance",
            "count": 120,
            "rate_rps": 22.0,
            "max_concurrency": 24,
            "controls": [
                {"worker_slots": 3, "latency_multiplier": 1.0, "base_ttft_ms": 0.0, "inter_token_ms": 0.0, "fail_mode": "none"},
                {"worker_slots": 3, "latency_multiplier": 1.0, "base_ttft_ms": 0.0, "inter_token_ms": 0.0, "fail_mode": "none"},
                {"worker_slots": 2, "latency_multiplier": 4.0, "base_ttft_ms": 120.0, "inter_token_ms": 20.0, "fail_mode": "none"},
            ],
        },
    ]

    all_raw_requests: list[dict] = []
    all_inflight_samples: list[dict] = []
    comparison_results: dict[str, dict] = {cfg["name"]: {"config": cfg, "policies": {}} for cfg in scenario_configs}

    with (
        httpx.Client(
            base_url=args.admin,
            headers=_auth_headers(args.admin_token),
            trust_env=False,
            timeout=20.0,
        ) as admin,
        ExitStack() as cleanup,
    ):
        def api(method: str, path: str, **kwargs):
            return admin.request(method, path, **kwargs).raise_for_status()

        registry = api("GET", "/model-registry").json()
        if not any(c["provider"] == "openai" for c in registry["connections"]):
            api("PUT", "/model-registry/connections/openai", json={"display_name": "OpenAI"})
        run_tag = uuid4().hex[:8]
        workspace_id = f"bench-ws-{run_tag}"
        api("PUT", f"/workspaces/{workspace_id}", json={"root_path": args.workspace_root})
        cleanup.callback(api, "DELETE", f"/workspaces/{workspace_id}")

        model = api(
            "POST",
            "/model-registry/models",
            json={"provider": "openai", "model": f"fixture-bench-{run_tag}", "auto_eligible": False},
        ).json()
        cleanup.callback(api, "DELETE", f"/model-registry/models/{model['id']}")
        alias = f"bench-pool-{run_tag}"
        api(
            "PUT",
            f"/maas/models/{alias}",
            json={"model_id": model["id"], "instances": [{"base_url": u} for u in fixture_internal_urls]},
        )
        cleanup.callback(api, "DELETE", f"/maas/models/{alias}")

        tenant_tokens: list[tuple[str, str]] = []
        for label in ("a", "b"):
            tid = f"bench-{label}-{run_tag}"
            api(
                "PUT",
                f"/tenants/{tid}",
                json={
                    "models": [alias],
                    "workspaces": [{"workspace_id": workspace_id, "role": "editor"}],
                    "rpm_limit": 5000,
                    "tpm_limit": 50_000_000,
                    "concurrency_limit": 64,
                },
            )
            cleanup.callback(api, "DELETE", f"/tenants/{tid}")
            token = api("POST", f"/tenants/{tid}/tokens", json={"name": "bench"}).json()["api_key"]
            tenant_tokens.append((tid, token))

        for policy in ("round_robin", "p2c"):
            print(f"\n=== Switching both internal gateways to MAAS_LB_POLICY={policy} ===")
            compose_switch_policy(args.compose_project, policy, eject_duration="5s")
            verify_gateway_policy(admin, policy)

            for sc_idx, cfg in enumerate(scenario_configs):
                sc_name = cfg["name"]
                reset_fixtures(fixture_admin_urls, cfg["controls"])
                round_summaries: list[dict] = []
                sc_raw_rows: list[dict] = []
                for r_idx in range(1, args.rounds + 1):
                    schedule = build_workload(
                        sc_name,
                        seed=args.seed + sc_idx * 100 + r_idx,
                        count=cfg["count"],
                        rate_rps=cfg["rate_rps"],
                    )
                    rs, rows, samples = asyncio.run(
                        run_schedule_round(
                            scenario=sc_name,
                            policy=policy,
                            round_index=r_idx,
                            schedule=schedule,
                            admin_url=args.admin,
                            admin_token=args.admin_token,
                            model_id=model["id"],
                            workspace_id=workspace_id,
                            tenant_tokens=tenant_tokens,
                            fixture_admin_urls=fixture_admin_urls,
                            max_concurrency=cfg["max_concurrency"],
                        )
                    )
                    round_summaries.append(rs)
                    sc_raw_rows.extend(rows)
                    all_raw_requests.extend(rows)
                    all_inflight_samples.extend(samples)
                    print(
                        f"  [{policy:11s}] {sc_name:16s} round {r_idx}/{args.rounds}: "
                        f"ok={rs['succeeded']}/{rs['total_requests']} "
                        f"ttft_p95={rs['first_content_delta_ms']['p95']}ms "
                        f"e2e_p95={rs['e2e_ms']['p95']}ms "
                        f"tput={rs['throughput_rps']}rps "
                        f"inst={rs['requests_by_instance']} "
                        f"peak_inflight={ {st['instance_name']: st['peak_in_flight'] for st in rs['fixture_stats']} }"
                    )
                comparison_results[sc_name]["policies"][policy] = {
                    "aggregate": aggregate_rounds(round_summaries, sc_raw_rows),
                    "rounds": round_summaries,
                }

            prom = scrape_metrics(admin)
            for gw_key, text in prom.items():
                (out_dir / f"metrics_{policy}_{gw_key}.prom").write_text(text, encoding="utf-8")

    reset_fixtures(fixture_admin_urls)
    print("\n=== Running Fault & Cancellation Experiments (Scenarios 4-6) ===")
    fault_report, fault_metrics = run_fault_experiments(
        admin_url=args.admin,
        admin_token=args.admin_token,
        fixture_admin_urls=fixture_admin_urls,
        fixture_internal_urls=fixture_internal_urls,
        compose_project=args.compose_project,
        eject_duration_s=5.0,
        workspace_root=args.workspace_root,
    )
    for gw_key, text in fault_metrics.items():
        (out_dir / f"metrics_faults_{gw_key}.prom").write_text(text, encoding="utf-8")

    reset_fixtures(fixture_admin_urls)

    summary = {
        "machine": collect_machine_info(),
        "topology": {
            "cogent_api": args.admin,
            "internal_gateways": ["http://maas-gateway:8080", "http://maas-gateway-2:8080"],
            "fixtures": fixture_internal_urls,
            "tenants": 2,
            "rounds_per_scenario": args.rounds,
            "base_seed": args.seed,
            "conditions": "Local Docker Compose protocol fixtures (examples/maas/fixture.py) via Cogent Tenant API + internal Go MaaS plane.",
        },
        "scheduling_comparison": comparison_results,
        "fault_experiments": fault_report,
    }

    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (out_dir / "raw_requests.jsonl").open("w", encoding="utf-8") as fh:
        for row in all_raw_requests:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    with (out_dir / "inflight_samples.jsonl").open("w", encoding="utf-8") as fh:
        for row in all_inflight_samples:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    print(f"\nSaved benchmark & fault experiment artifacts to {out_dir}")


if __name__ == "__main__":
    main()
