"""Set up an isolated Cogent tenant and exercise its Run API and MaaS metering."""

from __future__ import annotations

import argparse
import os
from time import monotonic, sleep

import httpx


MODEL = "fixture-workbench"
ALIAS = "workbench-demo"
TENANT_ID = "workbench-demo"
WORKSPACE_ID = "maas-demo"


def _auth_headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def setup(admin_api: httpx.Client, fixture: str, workspace_root: str) -> tuple[str, str]:
    """Provision model, MaaS publication, workspace, tenant grant, and return (model_id, tenant_token)."""
    registry = admin_api.get("/model-registry").raise_for_status().json()
    if not any(c["provider"] == "openai" for c in registry["connections"]):
        admin_api.put("/model-registry/connections/openai", json={"display_name": "OpenAI"}).raise_for_status()
    model = next((m for m in registry["models"] if m["provider"] == "openai" and m["model"] == MODEL), None)
    if model is None:
        model = admin_api.post(
            "/model-registry/models",
            json={"provider": "openai", "model": MODEL, "auto_eligible": False},
        ).raise_for_status().json()
    admin_api.put(
        f"/maas/models/{ALIAS}",
        json={"model_id": model["id"], "instances": [{"base_url": fixture}]},
    ).raise_for_status()
    admin_api.put(
        f"/workspaces/{WORKSPACE_ID}",
        json={"root_path": workspace_root},
    ).raise_for_status()
    admin_api.put(
        f"/tenants/{TENANT_ID}",
        json={
            "display_name": "Workbench Demo Tenant",
            "status": "active",
            "models": [ALIAS],
            "workspaces": [{"workspace_id": WORKSPACE_ID, "role": "editor"}],
        },
    ).raise_for_status()
    issued = admin_api.post(
        f"/tenants/{TENANT_ID}/tokens",
        json={"name": "workbench-demo"},
    ).raise_for_status().json()
    return model["id"], issued["api_key"]


def wait_for(check, description: str, timeout: float = 20.0):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        value = check()
        if value:
            return value
        sleep(0.05)
    raise AssertionError(f"timed out waiting for {description}")


def exercise(
    tenant_api: httpx.Client,
    admin_api: httpx.Client,
    fixture: httpx.Client,
    model_id: str,
    scenario: str,
):
    session = tenant_api.post("/sessions", json={}).raise_for_status().json()["id"]
    tenant_api.put(
        f"/sessions/{session}/model-preference",
        json={
            "mode": "manual",
            "routing_policy": "smart",
            "preferred_model_id": model_id,
            "fallback_enabled": False,
        },
    ).raise_for_status()
    request = {
        "conversation_id": session,
        "workspace_id": WORKSPACE_ID,
        "message": "MaaS fixture " + scenario,
    }
    run_id = tenant_api.post("/agent/runs", json=request).raise_for_status().json()["run_id"]
    path = "/agent/runs/" + run_id

    def observations():
        return fixture.get("/observations/" + run_id).raise_for_status().json()

    if scenario == "cancel":
        wait_for(lambda: any(row["event"] == "tool_fragment" for row in observations()), "first tool fragment")
        tenant_api.post(path + "/cancel", json={}).raise_for_status()
        wait_for(lambda: any(row["event"] == "client_closed" for row in observations()), "upstream socket EOF")

    def finished():
        run = tenant_api.get(path).raise_for_status().json()
        return run if run["status"] not in {"queued", "running"} else None

    run = wait_for(finished, "terminal Run state")
    assert run["status"] == {"tool": "completed", "cancel": "cancelled", "truncate": "failed"}[scenario], run
    events = tenant_api.get(path + "/events").raise_for_status().json()["events"]
    observed = observations()
    upstream = [row for row in observed if row["event"] == "request"]
    traces = [e["output"] for e in events if e["type"] == "maas_request"]
    assert len(traces) == len(upstream) == (2 if scenario == "tool" else 1)
    assert [row["request_id"] for row in upstream] == [t["request_id"] for t in traces]
    assert len({t["request_id"] for t in traces}) == len(traces)
    assert all(
        t["request_id"]
        and t["instance_id"]
        and t["alias"] == ALIAS
        and t["tenant_id"] == TENANT_ID
        and t["instance"] == "1"
        for t in traces
    )
    executions = [e for e in events if e["type"] == "tool_started"]
    assert len(executions) == (1 if scenario == "tool" else 0)
    if scenario == "tool":
        (result,) = run["result"]["tool_results"]
        assert result["ok"] and result["name"] == "Glob", result
        assert any(row.get("call_id") == result["call_id"] for row in observed)
        assert run["result"]["answer"].startswith("Fixture: ") and upstream[-1]["last_role"] == "tool"

    # Verify PostgreSQL idempotent metering, session view correlation, and single counting.
    def settled_views():
        report = admin_api.get(f"/maas/tenants/{TENANT_ID}/usage", params={"run_id": run_id}).raise_for_status().json()
        expected = 2 if scenario == "tool" else 1
        if report["summary"]["total_requests"] != expected or report["summary"]["in_flight_requests"] != 0:
            return None
        session_tenant = tenant_api.get("/tenants/me/usage", params={"session_id": session}).raise_for_status().json()
        if session_tenant["summary"]["in_flight_requests"] != 0:
            return None
        session_usage = tenant_api.get(f"/sessions/{session}/token-usage").raise_for_status().json()
        if session_usage["record_count"] != session_tenant["summary"]["known_usage_requests"]:
            return None
        return report, session_usage, session_tenant

    report, session_usage, session_tenant = wait_for(settled_views, "finalized MaaS tenant and session metering")
    trace_ids = [t["request_id"] for t in traces]
    run_maas = [r for r in session_usage["maas_requests"] if r["run_id"] == run_id]
    run_records = [r for r in session_usage["records"] if r["resource_id"] == run_id]
    assert sorted(r["request_id"] for r in report["requests"]) == sorted(trace_ids)
    assert sorted(r["request_id"] for r in run_maas) == sorted(trace_ids)
    assert all(len(r["attempts"]) == 1 for r in report["requests"])
    assert session_usage["total_tokens"] == session_tenant["summary"]["total_tokens"]
    assert session_usage["input_tokens"] == session_tenant["summary"]["prompt_tokens"]
    assert session_usage["output_tokens"] == session_tenant["summary"]["completion_tokens"]
    if scenario == "tool":
        assert report["summary"]["known_usage_requests"] == 2
        assert report["summary"]["unknown_usage_requests"] == 0
        assert report["summary"]["total_tokens"] > 0
        assert [r["maas_request_id"] for r in run_records] == trace_ids
        assert sum(r["total_tokens"] for r in run_records) == report["summary"]["total_tokens"]
    else:
        assert report["summary"]["known_usage_requests"] == 0
        assert report["summary"]["unknown_usage_requests"] == 1
        assert len(report["unknown_usage_requests"]) == 1
        assert report["unknown_usage_requests"][0]["reserved_tokens"] > 0
        assert len(run_records) == 0
        assert run_maas[0]["usage_status"] == "unknown"

    print(
        run_id,
        run["status"],
        "tool executions:",
        len(executions),
        "tokens:",
        report["summary"]["total_tokens"],
        "unknown:",
        report["summary"]["unknown_usage_requests"],
        "requests:",
        [(t["request_id"], t["alias"], t["revision"], t["instance"]) for t in traces],
    )
    return run


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--admin", default="http://127.0.0.1:18000/api/v1")
    parser.add_argument(
        "--admin-token",
        default=os.environ.get("COGENT_ADMIN_TOKEN", "cogent-demo-admin-token-2026"),
    )
    parser.add_argument("--fixture", default="http://maas-fixture:8081/v1", help="URL reachable from Go")
    parser.add_argument("--observations", default="http://127.0.0.1:18081", help="URL reachable from this script")
    parser.add_argument("--workspace-root", default="/workspaces")
    parser.add_argument("--setup-only", action="store_true")
    args = parser.parse_args()
    with (
        httpx.Client(base_url=args.admin, headers=_auth_headers(args.admin_token), trust_env=False, timeout=20.0) as admin_api,
        httpx.Client(base_url=args.observations, trust_env=False, timeout=15.0) as fixture,
    ):
        model_id, tenant_token = setup(admin_api, args.fixture, args.workspace_root)
        if not args.setup_only:
            with httpx.Client(
                base_url=args.admin,
                headers=_auth_headers(tenant_token),
                trust_env=False,
                timeout=20.0,
            ) as tenant_api:
                for scenario in ("tool", "truncate", "cancel"):
                    exercise(tenant_api, admin_api, fixture, model_id, scenario)
