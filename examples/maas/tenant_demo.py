"""End-to-end Cogent multi-tenant onboarding, isolation, tool Run, and token revocation demo."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from time import monotonic, sleep
from uuid import uuid4

import httpx


def wait_for(check, description: str, timeout: float = 20.0):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        val = check()
        if val:
            return val
        sleep(0.05)
    raise AssertionError(f"timed out waiting for {description}")


def auth_headers(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def run_demo(
    base_url: str,
    admin_token: str,
    fixture_url: str,
    workspace_root: str,
) -> dict:
    tag = uuid4().hex[:8]
    alias = f"tenant-demo-{tag}"
    workspace_id = f"ws-alpha-{tag}"
    alpha_id = f"team-alpha-{tag}"
    beta_id = f"team-beta-{tag}"

    with (
        httpx.Client(
            base_url=base_url,
            headers=auth_headers(admin_token),
            trust_env=False,
            timeout=20.0,
        ) as admin,
        ExitStack() as cleanup,
    ):
        def admin_api(method: str, path: str, **kwargs):
            return admin.request(method, path, **kwargs).raise_for_status()

        # 1. Platform Admin configures catalog model, MaaS publication, and workspace.
        me_admin = admin_api("GET", "/auth/me").json()
        assert me_admin["is_admin"] is True, me_admin

        registry = admin_api("GET", "/model-registry").json()
        if not any(c["provider"] == "openai" for c in registry["connections"]):
            admin_api(
                "PUT",
                "/model-registry/connections/openai",
                json={"display_name": "OpenAI"},
            )
        model = admin_api(
            "POST",
            "/model-registry/models",
            json={
                "provider": "openai",
                "model": f"fixture-tenant-{tag}",
                "auto_eligible": False,
            },
        ).json()
        cleanup.callback(admin_api, "DELETE", f"/model-registry/models/{model['id']}")

        admin_api(
            "PUT",
            f"/maas/models/{alias}",
            json={"model_id": model["id"], "instances": [{"base_url": fixture_url}]},
        )
        cleanup.callback(admin_api, "DELETE", f"/maas/models/{alias}")

        admin_api(
            "PUT",
            f"/workspaces/{workspace_id}",
            json={"root_path": workspace_root},
        )
        cleanup.callback(admin_api, "DELETE", f"/workspaces/{workspace_id}")

        # 2. Onboard two isolated Cogent tenants and issue cgt_... tokens.
        admin_api(
            "PUT",
            f"/tenants/{alpha_id}",
            json={
                "display_name": "Team Alpha",
                "status": "active",
                "models": [alias],
                "workspaces": [{"workspace_id": workspace_id, "role": "editor"}],
                "rpm_limit": 20,
                "tpm_limit": 100000,
                "concurrency_limit": 4,
            },
        )
        cleanup.callback(admin_api, "DELETE", f"/tenants/{alpha_id}")

        admin_api(
            "PUT",
            f"/tenants/{beta_id}",
            json={
                "display_name": "Team Beta",
                "status": "active",
                "models": [],
                "workspaces": [],
                "rpm_limit": 10,
                "tpm_limit": 50000,
                "concurrency_limit": 2,
            },
        )
        cleanup.callback(admin_api, "DELETE", f"/tenants/{beta_id}")

        alpha_tok = admin_api(
            "POST", f"/tenants/{alpha_id}/tokens", json={"name": "alpha-cli"}
        ).json()
        beta_tok = admin_api(
            "POST", f"/tenants/{beta_id}/tokens", json={"name": "beta-cli"}
        ).json()
        assert alpha_tok["api_key"].startswith("cgt_")
        assert beta_tok["api_key"].startswith("cgt_")

        alpha = cleanup.enter_context(
            httpx.Client(
                base_url=base_url,
                headers=auth_headers(alpha_tok["api_key"]),
                trust_env=False,
                timeout=20.0,
            )
        )
        beta = cleanup.enter_context(
            httpx.Client(
                base_url=base_url,
                headers=auth_headers(beta_tok["api_key"]),
                trust_env=False,
                timeout=20.0,
            )
        )

        # 3. Verify tenant-scoped /auth/me, /model-registry, /workspaces, and admin 403 guardrails.
        alpha_me = alpha.get("/auth/me").raise_for_status().json()
        beta_me = beta.get("/auth/me").raise_for_status().json()
        assert alpha_me["tenant_id"] == alpha_id and alpha_me["is_admin"] is False
        assert beta_me["tenant_id"] == beta_id and beta_me["is_admin"] is False

        alpha_models = alpha.get("/model-registry").raise_for_status().json()["models"]
        beta_models = beta.get("/model-registry").raise_for_status().json()["models"]
        assert [m["id"] for m in alpha_models] == [model["id"]]
        assert beta_models == []

        alpha_ws = alpha.get("/workspaces").raise_for_status().json()["workspaces"]
        beta_ws = beta.get("/workspaces").raise_for_status().json()["workspaces"]
        assert [w["id"] for w in alpha_ws] == [workspace_id]
        assert beta_ws == []
        assert beta.get("/tenants").status_code == 403
        assert (
            beta.put(
                "/model-registry/connections/openai",
                json={"display_name": "Unauthorized"},
            ).status_code
            == 403
        )
        print(f"[PASS] Catalog & workspace visibility isolated between {alpha_id} and {beta_id}.")

        # 4. Team Alpha runs a streamed Glob tool round-trip through Cogent -> internal Go MaaS gateway.
        session_id = alpha.post("/sessions", json={}).raise_for_status().json()["id"]
        alpha.put(
            f"/sessions/{session_id}/model-preference",
            json={
                "mode": "manual",
                "routing_policy": "smart",
                "preferred_model_id": model["id"],
                "fallback_enabled": False,
            },
        ).raise_for_status()
        run_id = (
            alpha.post(
                "/agent/runs",
                json={
                    "conversation_id": session_id,
                    "workspace_id": workspace_id,
                    "message": "MaaS fixture tool",
                },
            )
            .raise_for_status()
            .json()["run_id"]
        )

        streamed_events: list[dict] = []
        with alpha.stream("GET", f"/agent/runs/{run_id}/events/stream") as sse:
            sse.raise_for_status()
            for line in sse.iter_lines():
                if line.startswith("data:"):
                    payload = json.loads(line[5:].lstrip(" "))
                    streamed_events.append(payload)
                    if payload.get("type") in {"run_completed", "run_failed", "run_cancelled"}:
                        break

        run_detail = alpha.get(f"/agent/runs/{run_id}").raise_for_status().json()
        assert run_detail["status"] == "completed", run_detail
        tool_results = run_detail["result"]["tool_results"]
        assert len(tool_results) == 1 and tool_results[0]["name"] == "Glob" and tool_results[0]["ok"]
        maas_traces = [e["output"] for e in streamed_events if e.get("type") == "maas_request"]
        assert len(maas_traces) == 2
        assert all(t["tenant_id"] == alpha_id and t["alias"] == alias for t in maas_traces)

        def alpha_settled():
            usage = alpha.get("/tenants/me/usage", params={"run_id": run_id}).raise_for_status().json()
            if usage["summary"]["known_usage_requests"] == 2 and usage["summary"]["in_flight_requests"] == 0:
                return usage
            return None

        my_usage = wait_for(alpha_settled, "Team Alpha self-service usage settlement")
        print(
            f"[PASS] Team Alpha Run {run_id} completed with Glob tool + 2 internal MaaS calls "
            f"(tokens={my_usage['summary']['total_tokens']})."
        )

        # 5. Cross-tenant resource isolation: Team Beta cannot read Team Alpha's session or run.
        assert beta.get(f"/sessions/{session_id}").status_code == 403
        assert beta.get(f"/agent/runs/{run_id}").status_code == 403
        assert beta.get(f"/agent/runs/{run_id}/events").status_code == 403
        print(f"[PASS] Cross-tenant session & run access from {beta_id} rejected with HTTP 403.")

        # 6. Token revocation takes effect immediately.
        admin_api("DELETE", f"/tenants/{alpha_id}/tokens/{alpha_tok['id']}")
        assert alpha.get("/auth/me").status_code == 401
        print(f"[PASS] Revoked token {alpha_tok['token_prefix']}... immediately rejected with HTTP 401.")

        return {
            "alpha_tenant_id": alpha_id,
            "beta_tenant_id": beta_id,
            "alias": alias,
            "run_id": run_id,
            "total_tokens": my_usage["summary"]["total_tokens"],
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default="http://127.0.0.1:18000/api/v1")
    parser.add_argument(
        "--admin-token",
        default=os.environ.get("COGENT_ADMIN_TOKEN", "cogent-demo-admin-token-2026"),
    )
    parser.add_argument("--fixture", default="http://maas-fixture:8081/v1")
    parser.add_argument("--workspace-root", default="/workspaces")
    args = parser.parse_args()
    run_demo(args.api, args.admin_token, args.fixture, args.workspace_root)
