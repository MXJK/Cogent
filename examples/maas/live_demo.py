"""Live delivery demo for Cogent Tenants + internal Go MaaS inference data plane.

Demonstrates the complete end-to-end delivery narrative without external OpenAI SDK keys:
  1. Exhaust Tenant A's quota across both internal Go gateway replicas -> HTTP 429 with Retry-After.
  2. Tenant B continues running across both replicas while Tenant A is capped.
  3. Cut a streaming tool-call response mid-arguments:
     - Cogent Run fails with 0 tool executions, correlated via X-Request-ID and maas_requests.
     - Concurrency slot is released immediately while reserved TPM stays in-window as unknown.
  4. Inspect internal Go gateway health and Prometheus /metrics through Cogent's control plane.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from time import monotonic, sleep
from uuid import uuid4

import httpx

from admission_demo import execute_tenant_turn
from workbench_demo import exercise as exercise_workbench, setup as setup_workbench


def _auth_headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def wait_for(check, description: str, timeout: float = 15.0):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        val = check()
        if val:
            return val
        sleep(0.1)
    raise AssertionError(f"timed out waiting for {description}")


def run(
    admin_url: str,
    admin_token: str,
    fixture_internal: str,
    fixture_admin: str,
    workspace_root: str = "/workspaces",
) -> dict:
    transcript: dict = {}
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

        registry = api("GET", "/model-registry").json()
        if not any(c["provider"] == "openai" for c in registry["connections"]):
            api("PUT", "/model-registry/connections/openai", json={"display_name": "OpenAI"})

        tag = uuid4().hex[:8]
        workspace_id = f"live-ws-{tag}"
        api("PUT", f"/workspaces/{workspace_id}", json={"root_path": workspace_root})
        cleanup.callback(api, "DELETE", f"/workspaces/{workspace_id}")

        model = api(
            "POST",
            "/model-registry/models",
            json={"provider": "openai", "model": f"fixture-live-{tag}", "auto_eligible": False},
        ).json()
        cleanup.callback(api, "DELETE", f"/model-registry/models/{model['id']}")

        alias = f"live-demo-{tag}"
        api(
            "PUT",
            f"/maas/models/{alias}",
            json={
                "model_id": model["id"],
                "instances": [
                    {"base_url": fixture_internal},
                    {"base_url": "http://maas-fixture-2:8081/v1"},
                    {"base_url": "http://maas-fixture-3:8081/v1"},
                ],
            },
        )
        cleanup.callback(api, "DELETE", f"/maas/models/{alias}")

        ta_id = f"live-tenant-a-{tag}"
        tb_id = f"live-tenant-b-{tag}"
        api(
            "PUT",
            f"/tenants/{ta_id}",
            json={
                "display_name": "Live Tenant A",
                "models": [alias],
                "workspaces": [{"workspace_id": workspace_id, "role": "editor"}],
                "rpm_limit": 3,
                "tpm_limit": 500000,
                "concurrency_limit": 1,
            },
        )
        cleanup.callback(api, "DELETE", f"/tenants/{ta_id}")
        api(
            "PUT",
            f"/tenants/{tb_id}",
            json={
                "display_name": "Live Tenant B",
                "models": [alias],
                "workspaces": [{"workspace_id": workspace_id, "role": "editor"}],
                "rpm_limit": 20,
                "tpm_limit": 500000,
                "concurrency_limit": 1,
            },
        )
        cleanup.callback(api, "DELETE", f"/tenants/{tb_id}")

        ta_tok = api("POST", f"/tenants/{ta_id}/tokens", json={"name": "live-a"}).json()["api_key"]
        tb_tok = api("POST", f"/tenants/{tb_id}/tokens", json={"name": "live-b"}).json()["api_key"]
        ta_client = cleanup.enter_context(
            httpx.Client(base_url=admin_url, headers=_auth_headers(ta_tok), trust_env=False, timeout=20.0)
        )
        tb_client = cleanup.enter_context(
            httpx.Client(base_url=admin_url, headers=_auth_headers(tb_tok), trust_env=False, timeout=20.0)
        )

        # Step 1: Exhaust Tenant A across maas-gateway-1 and maas-gateway-2.
        print("Step 1: Exhausting Tenant A quota (rpm_limit=3) across internal Go gateway replicas...")
        ta_results = []
        for idx in range(1, 5):
            run_rec, traces = execute_tenant_turn(
                ta_client,
                model_id=model["id"],
                workspace_id=workspace_id,
                message=f"MaaS plain tenant-a #{idx}",
            )
            tr = traces[-1]
            entry = {
                "seq": idx,
                "run_status": run_rec["status"],
                "http_status": tr["status_code"],
                "gateway_id": tr.get("gateway_id"),
                "instance": tr.get("instance"),
                "limit_reason": tr.get("limit_reason"),
                "retry_after": tr.get("retry_after"),
                "request_id": tr.get("request_id"),
            }
            ta_results.append(entry)
            print("  Tenant A:", entry)
        assert [r["http_status"] for r in ta_results] == [200, 200, 200, 429]
        assert ta_results[-1]["limit_reason"] == "rpm_limit_exceeded"

        # Step 2: Tenant B continues succeeding across both replicas.
        print("Step 2: Tenant B continues calling both replicas while Tenant A is capped...")
        tb_results = []
        for idx in range(1, 3):
            run_rec, traces = execute_tenant_turn(
                tb_client,
                model_id=model["id"],
                workspace_id=workspace_id,
                message=f"MaaS plain tenant-b #{idx}",
            )
            assert run_rec["status"] == "completed", run_rec
            tr = traces[-1]
            entry = {
                "seq": idx,
                "run_status": run_rec["status"],
                "http_status": tr["status_code"],
                "gateway_id": tr.get("gateway_id"),
                "instance": tr.get("instance"),
                "request_id": tr.get("request_id"),
            }
            tb_results.append(entry)
            print("  Tenant B:", entry)

        # Step 3: Cut a streaming tool-call response mid-arguments on Tenant B (concurrency_limit=1),
        # show Run failure with 0 tool executions, immediate concurrency slot release, and unknown usage retention.
        print("Step 3: Cutting a streaming tool-argument response on Tenant B...")
        trunc_run, _ = execute_tenant_turn(
            tb_client,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS fixture truncate",
        )
        assert trunc_run["status"] == "failed", trunc_run
        trunc_events = tb_client.get(f"/agent/runs/{trunc_run['run_id']}/events").raise_for_status().json()["events"]
        assert [e for e in trunc_events if e["type"] == "tool_started"] == []

        followup_run, followup_traces = execute_tenant_turn(
            tb_client,
            model_id=model["id"],
            workspace_id=workspace_id,
            message="MaaS plain slot released check",
        )
        assert followup_run["status"] == "completed", followup_run

        tb_usage = wait_for(
            lambda: (
                u
                if (u := tb_client.get("/tenants/me/usage").raise_for_status().json())["summary"]["unknown_usage_requests"] == 1
                and u["summary"]["in_flight_requests"] == 0
                else None
            ),
            "Tenant B unknown usage settlement",
        )
        print(
            "  Concurrency slot released immediately (followup Run completed); "
            f"Tenant B unknown_usage_requests={tb_usage['summary']['unknown_usage_requests']} "
            f"unknown_reserved_tokens={tb_usage['summary']['unknown_reserved_tokens']}"
        )

        # Workbench verification for truncate scenario with fixture observation correlation.
        with httpx.Client(base_url=fixture_admin, trust_env=False, timeout=15.0) as fx:
            wb_model_id, wb_token = setup_workbench(admin, fixture_internal, workspace_root)
            with httpx.Client(
                base_url=admin_url,
                headers=_auth_headers(wb_token),
                trust_env=False,
                timeout=20.0,
            ) as wb_tenant_client:
                wb_run = exercise_workbench(wb_tenant_client, admin, fx, wb_model_id, "truncate")
        print(f"  Cogent Workbench truncate Run: run_id={wb_run['run_id']} status={wb_run['status']} tool_executions=0")

        # Step 4: Inspect gateways and Prometheus snapshot through Cogent control plane.
        gateways = api("GET", "/maas/gateways").json()
        prom_text = api("GET", "/maas/metrics").text
        prom_lines = [
            line
            for line in prom_text.splitlines()
            if line.startswith(
                (
                    "# gateway_endpoint",
                    "maas_gateway_info",
                    "maas_upstream_in_flight{",
                    "maas_upstream_stream_aborts_total{",
                )
            )
        ]
        print("  Prometheus /maas/metrics snapshot:")
        for line in prom_lines[:12]:
            print("   ", line)

        transcript = {
            "tenant_a_quota_exhaustion": ta_results,
            "tenant_b_isolation": tb_results,
            "tenant_b_truncated_run_id": trunc_run["run_id"],
            "tenant_b_truncated_error": trunc_run.get("error"),
            "tenant_b_slot_released_http_status": followup_traces[-1]["status_code"],
            "tenant_b_usage_summary": tb_usage["summary"],
            "workbench_truncate_run_id": wb_run["run_id"],
            "workbench_truncate_status": wb_run["status"],
            "workbench_truncate_tool_executions": 0,
            "gateways": gateways["gateways"],
            "metrics_excerpt": prom_lines[:16],
        }
    return transcript


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin", default="http://127.0.0.1:18000/api/v1")
    parser.add_argument(
        "--admin-token",
        default=os.environ.get("COGENT_ADMIN_TOKEN", "cogent-demo-admin-token-2026"),
    )
    parser.add_argument("--fixture-internal", default="http://maas-fixture:8081/v1")
    parser.add_argument("--fixture-admin", default="http://127.0.0.1:18081")
    parser.add_argument("--workspace-root", default="/workspaces")
    parser.add_argument("--save-json", default=None)
    args = parser.parse_args()
    out = run(
        args.admin,
        args.admin_token,
        args.fixture_internal,
        args.fixture_admin,
        workspace_root=args.workspace_root,
    )
    if args.save_json:
        with open(args.save_json, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
