"""Shared Redis admission across two internal Go replicas, lease recovery, and metering via Cogent Tenant API."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
import subprocess
from time import monotonic, sleep
from uuid import uuid4

import httpx


def _auth_headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def wait_for(check, description: str, timeout: float = 20.0):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        value = check()
        if value:
            return value
        sleep(0.08)
    raise AssertionError(f"timed out waiting for {description}")


def compose(project: str, *args: str):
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
        *args,
    ]
    return subprocess.run(cmd, check=True, capture_output=True, text=True)


def execute_tenant_turn(
    client: httpx.Client,
    *,
    model_id: str,
    workspace_id: str,
    message: str,
    timeout: float = 25.0,
) -> tuple[dict, list[dict]]:
    session_id = client.post("/sessions", json={}).raise_for_status().json()["id"]
    client.put(
        f"/sessions/{session_id}/model-preference",
        json={
            "mode": "manual",
            "routing_policy": "smart",
            "preferred_model_id": model_id,
            "fallback_enabled": False,
        },
    ).raise_for_status()
    run_id = (
        client.post(
            "/agent/runs",
            json={
                "conversation_id": session_id,
                "workspace_id": workspace_id,
                "message": message,
            },
        )
        .raise_for_status()
        .json()["run_id"]
    )
    run = wait_for(
        lambda: (
            r
            if (r := client.get(f"/agent/runs/{run_id}").raise_for_status().json())["status"]
            not in {"queued", "running"}
            else None
        ),
        f"terminal Run state for {run_id}",
        timeout=timeout,
    )
    events = client.get(f"/agent/runs/{run_id}/events").raise_for_status().json()["events"]
    maas_traces = [e["output"] for e in events if e["type"] == "maas_request"]
    return run, maas_traces


def run(
    admin_url: str,
    admin_token: str,
    fixture_url: str,
    *,
    workspace_root: str = "/workspaces",
    compose_project: str | None = None,
    lease_wait: float = 6.5,
) -> None:
    with (
        httpx.Client(
            base_url=admin_url,
            headers=_auth_headers(admin_token),
            trust_env=False,
            timeout=20.0,
        ) as admin,
        ExitStack() as cleanup,
    ):
        def api(method: str, path: str, **kwargs):
            return admin.request(method, path, **kwargs).raise_for_status()

        gateways_info = api("GET", "/maas/gateways").json()
        healthy_gws = [g for g in gateways_info["gateways"] if g["healthy"]]
        assert len(healthy_gws) >= 2, f"expected 2 healthy Go replicas, got {gateways_info}"

        registry = api("GET", "/model-registry").json()
        provider = next((p for p in registry["connections"] if p["provider"] == "openai"), None)
        if provider is None:
            api("PUT", "/model-registry/connections/openai", json={"display_name": "OpenAI"})
        elif not provider["enabled"]:
            raise RuntimeError("the demo requires an enabled OpenAI catalog connection")

        tag = uuid4().hex[:10]
        workspace_id = f"w3-ws-{tag}"
        api("PUT", f"/workspaces/{workspace_id}", json={"root_path": workspace_root})
        cleanup.callback(api, "DELETE", f"/workspaces/{workspace_id}")

        model = api(
            "POST",
            "/model-registry/models",
            json={"provider": "openai", "model": f"fixture-w3-{tag}", "auto_eligible": False},
        ).json()
        cleanup.callback(api, "DELETE", f"/model-registry/models/{model['id']}")

        alias = f"w3-shared-{tag}"
        api(
            "PUT",
            f"/maas/models/{alias}",
            json={"model_id": model["id"], "instances": [{"base_url": fixture_url}]},
        )
        cleanup.callback(api, "DELETE", f"/maas/models/{alias}")

        def make_tenant(suffix: str, *, rpm: int | None = None, tpm: int | None = None, concurrency: int | None = None):
            tid = f"w3-{suffix}-{tag}"
            payload: dict = {
                "display_name": tid,
                "status": "active",
                "models": [alias],
                "workspaces": [{"workspace_id": workspace_id, "role": "editor"}],
            }
            if rpm is not None:
                payload["rpm_limit"] = rpm
            if tpm is not None:
                payload["tpm_limit"] = tpm
            if concurrency is not None:
                payload["concurrency_limit"] = concurrency
            api("PUT", f"/tenants/{tid}", json=payload)
            cleanup.callback(api, "DELETE", f"/tenants/{tid}")
            token = api("POST", f"/tenants/{tid}/tokens", json={"name": "demo"}).json()["api_key"]
            client = cleanup.enter_context(
                httpx.Client(
                    base_url=admin_url,
                    headers=_auth_headers(token),
                    trust_env=False,
                    timeout=25.0,
                )
            )
            return tid, token, client

        # 1. Shared RPM across two internal Go replicas + Tenant B isolation.
        ta_id, _, ta_client = make_tenant("rpm-a", rpm=3, tpm=500000, concurrency=4)
        tb_id, _, tb_client = make_tenant("rpm-b", rpm=20, tpm=500000, concurrency=4)
        gateways_seen = set()
        for idx in range(1, 4):
            r_ok, traces = execute_tenant_turn(
                ta_client,
                model_id=model["id"],
                workspace_id=workspace_id,
                message=f"MaaS plain hi {idx}",
            )
            assert r_ok["status"] == "completed", r_ok
            assert len(traces) == 1
            gateways_seen.add(traces[0]["gateway_id"])
        assert len(gateways_seen) == 2, f"expected two distinct replicas via Cogent round-robin, saw {gateways_seen}"

        r_429, traces_429 = execute_tenant_turn(
            ta_client,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS plain over rpm",
        )
        assert r_429["status"] == "failed", r_429
        assert traces_429[-1]["status_code"] == 429, traces_429
        assert traces_429[-1]["limit_reason"] == "rpm_limit_exceeded", traces_429
        assert int(traces_429[-1]["retry_after"] or "0") >= 1

        for idx in range(1, 3):
            rb, _ = execute_tenant_turn(
                tb_client,
                model_id=model["id"],
                workspace_id=workspace_id,
                message=f"MaaS plain ok b{idx}",
            )
            assert rb["status"] == "completed", rb

        ta_usage = api("GET", f"/maas/tenants/{ta_id}/usage").json()
        assert ta_usage["summary"]["completed_requests"] == 3
        assert ta_usage["summary"]["rejected_requests"] == 1
        assert ta_usage["summary"]["known_usage_requests"] == 3
        print(f"[PASS] Shared RPM across {sorted(gateways_seen)}: tenant A capped at 3 (4th=429), tenant B unaffected.")

        # 2. Shared TPM reservation + actual settlement + unknown-usage reservation retention.
        # Calibrate exact prompt+output reservation vs settled token count on a probe tenant first.
        _, _, cal_client = make_tenant("tpm-cal", rpm=20, tpm=500000, concurrency=2)
        cal_ok, cal_traces = execute_tenant_turn(
            cal_client,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS plain short",
        )
        assert cal_ok["status"] == "completed"
        cal_req = wait_for(
            lambda: (
                d
                if (d := api("GET", f"/maas/requests/{cal_traces[0]['request_id']}").json())["usage_status"] == "known"
                else None
            ),
            "calibration request settlement",
        )
        settled_tokens = int(cal_req["total_tokens"])
        reserved_tokens = int(cal_req["reserved_tokens"])
        assert reserved_tokens > settled_tokens + 200, cal_req

        # Choose tpm_limit so: 1 settled turn + 1 truncated unknown reservation fit, leaving < reserved_tokens headroom.
        tpm_budget = settled_tokens + reserved_tokens + max(120, (reserved_tokens - settled_tokens) // 3)
        tc_id, _, tc_client = make_tenant("tpm-c", rpm=20, tpm=tpm_budget, concurrency=2)

        c1_run, c1_traces = execute_tenant_turn(
            tc_client,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS plain short",
        )
        assert c1_run["status"] == "completed", c1_run
        c1_detail = wait_for(
            lambda: (
                d
                if (d := api("GET", f"/maas/requests/{c1_traces[0]['request_id']}").json())["usage_status"] == "known"
                else None
            ),
            "Tenant C first request settlement",
        )
        assert c1_detail["total_tokens"] > 0 and len(c1_detail["attempts"]) == 1

        # Truncated tool-argument stream: Run fails with 0 tool executions, slot freed, reserved TPM retained!
        trunc_run, _ = execute_tenant_turn(
            tc_client,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS fixture truncate",
        )
        assert trunc_run["status"] == "failed", trunc_run

        tc_usage = wait_for(
            lambda: (
                u
                if (u := api("GET", f"/maas/tenants/{tc_id}/usage").json())["summary"]["unknown_usage_requests"] == 1
                and u["summary"]["in_flight_requests"] == 0
                else None
            ),
            "unknown usage metering for truncated stream",
        )
        assert tc_usage["unknown_usage_requests"][0]["reserved_tokens"] >= reserved_tokens // 2

        # Next request requires ~reserved_tokens, which exceeds remaining window because truncated reserve stayed!
        tpm_429_run, tpm_429_traces = execute_tenant_turn(
            tc_client,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS plain exceeds remaining",
        )
        assert tpm_429_run["status"] == "failed", tpm_429_run
        assert tpm_429_traces[-1]["status_code"] == 429, tpm_429_traces
        assert tpm_429_traces[-1]["limit_reason"] == "tpm_limit_exceeded", tpm_429_traces
        print("[PASS] Shared TPM settlement and unknown-usage reservation retention verified.")

        # 3. Cross-replica concurrency cap + immediate release on completion + Tenant B unaffected.
        td_id, _, td_client = make_tenant("conc-d", rpm=20, tpm=500000, concurrency=1)

        def hold_turn():
            return execute_tenant_turn(
                td_client,
                model_id=model["id"],
                workspace_id=workspace_id,
                message="MaaS fixture hold 2.5",
            )

        with ThreadPoolExecutor(max_workers=1) as pool:
            fut = pool.submit(hold_turn)
            wait_for(
                lambda: api("GET", f"/maas/tenants/{td_id}/usage").json()["summary"]["in_flight_requests"] == 1,
                "held stream in-flight on Tenant D",
            )
            conc_429, conc_traces = execute_tenant_turn(
                td_client,
                model_id=model["id"],
                workspace_id=workspace_id,
                message="MaaS plain second concurrent",
            )
            assert conc_429["status"] == "failed", conc_429
            assert conc_traces[-1]["status_code"] == 429
            assert conc_traces[-1]["limit_reason"] == "concurrency_limit_exceeded"

            tb_ok, _ = execute_tenant_turn(
                tb_client,
                model_id=model["id"],
                workspace_id=workspace_id,
                message="MaaS plain tenant b ok",
            )
            assert tb_ok["status"] == "completed"
            held_run, held_traces = fut.result(timeout=20)
            assert held_run["status"] == "completed"

        released_ok, _ = execute_tenant_turn(
            td_client,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS plain after release",
        )
        assert released_ok["status"] == "completed"
        held_detail = api("GET", f"/maas/requests/{held_traces[0]['request_id']}").json()
        assert held_detail["status"] == "completed" and held_detail["usage_status"] == "known"
        print("[PASS] Cross-replica concurrency limit (429), tenant B isolation, and post-completion release verified.")

        # 4. Fault tests (optional, requires Docker Compose control): replica SIGKILL lease recovery & Redis-down 503.
        if compose_project:
            te_id, _, te_client = make_tenant("fault-e", rpm=20, tpm=500000, concurrency=1)

            def long_hold():
                return execute_tenant_turn(
                    te_client,
                    model_id=model["id"],
                    workspace_id=workspace_id,
                    message="MaaS fixture hold 25",
                    timeout=35.0,
                )

            with ThreadPoolExecutor(max_workers=1) as pool:
                fut = pool.submit(long_hold)
                in_flight_row = wait_for(
                    lambda: next(
                        (
                            r
                            for r in api("GET", f"/maas/tenants/{te_id}/usage").json()["requests"]
                            if r["status"] == "in_flight"
                        ),
                        None,
                    ),
                    "in-flight request row before SIGKILL",
                )
                service_to_kill = (
                    "maas-gateway-2"
                    if in_flight_row.get("gateway_id") == "maas-gateway-2"
                    else "maas-gateway"
                )
                compose(compose_project, "kill", service_to_kill)
                try:
                    # Surviving replica immediately sees the active Redis lease -> 429!
                    before_ttl, before_traces = execute_tenant_turn(
                        te_client,
                        model_id=model["id"],
                        workspace_id=workspace_id,
                        message="MaaS plain before lease ttl",
                    )
                    assert before_ttl["status"] == "failed"
                    assert before_traces[-1]["status_code"] == 429
                    assert before_traces[-1]["limit_reason"] == "concurrency_limit_exceeded"

                    # Wait for lease TTL to expire -> surviving replica automatically reclaims the slot!
                    sleep(lease_wait)
                    after_ttl, _ = execute_tenant_turn(
                        te_client,
                        model_id=model["id"],
                        workspace_id=workspace_id,
                        message="MaaS plain after lease ttl",
                    )
                    assert after_ttl["status"] == "completed", after_ttl
                    print(f"[PASS] {service_to_kill} SIGKILL failover & lease recovery verified after {lease_wait}s TTL.")
                finally:
                    fut.result(timeout=20)
                    compose(compose_project, "up", "-d", "--wait", service_to_kill)

            # Stop Redis -> inference fails closed with HTTP 503 while tenant catalog stays 200!
            compose(compose_project, "stop", "maas-redis")
            try:
                models_resp = te_client.get("/model-registry").raise_for_status().json()
                assert [m["id"] for m in models_resp["models"]] == [model["id"]]
                redis_down, redis_traces = execute_tenant_turn(
                    te_client,
                    model_id=model["id"],
                    workspace_id=workspace_id,
                    message="MaaS plain redis down",
                )
                assert redis_down["status"] == "failed"
                assert redis_traces[-1]["status_code"] == 503
                assert redis_traces[-1]["error_code"] == "admission_unavailable"
                print("[PASS] Redis outage fails closed with HTTP 503 on inference while /model-registry returns 200.")
            finally:
                compose(compose_project, "up", "-d", "--wait", "maas-redis")

            restored, _ = execute_tenant_turn(
                te_client,
                model_id=model["id"],
                workspace_id=workspace_id,
                message="MaaS plain redis restored",
            )
            assert restored["status"] == "completed"
            print("[PASS] Inference automatically recovered after Redis restart.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin", default="http://127.0.0.1:18000/api/v1")
    parser.add_argument(
        "--admin-token",
        default=os.environ.get("COGENT_ADMIN_TOKEN", "cogent-demo-admin-token-2026"),
    )
    parser.add_argument("--fixture", default="http://maas-fixture:8081/v1")
    parser.add_argument("--workspace-root", default="/workspaces")
    parser.add_argument("--compose-project", default=None, help="If set, also run replica SIGKILL and Redis-down fault tests")
    parser.add_argument("--lease-wait", type=float, default=6.5)
    args = parser.parse_args()
    run(
        args.admin,
        args.admin_token,
        args.fixture,
        workspace_root=args.workspace_root,
        compose_project=args.compose_project,
        lease_wait=args.lease_wait,
    )
