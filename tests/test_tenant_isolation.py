"""End-to-end multi-tenant isolation tests across Cogent's own HTTP API."""

from __future__ import annotations

from pathlib import Path
from time import monotonic, sleep

from fastapi.testclient import TestClient

from ai_agent_platform.core import Settings
from ai_agent_platform.main import create_app

ADMIN_TOKEN = "cogent-admin-secret-token-2026"


def _wait_terminal(client: TestClient, run_id: str, headers: dict[str, str]):
    deadline = monotonic() + 5.0
    while monotonic() < deadline:
        resp = client.get(f"/api/v1/agent/runs/{run_id}", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        if body["status"] not in {"queued", "running"}:
            return body
        sleep(0.02)
    raise AssertionError(f"run {run_id} did not reach terminal state")


def test_cogent_multi_tenant_token_auth_and_resource_isolation(tmp_path: Path):
    ws_alpha = tmp_path / "alpha-repo"
    ws_beta = tmp_path / "beta-repo"
    ws_alpha.mkdir()
    ws_beta.mkdir()
    (ws_alpha / "README.md").write_text("# Alpha Repo\n", encoding="utf-8")
    (ws_beta / "README.md").write_text("# Beta Repo\n", encoding="utf-8")

    settings = Settings(
        auth_mode="tenant_token",
        cogent_admin_token=ADMIN_TOKEN,
        model_secret_backend="memory",
        workspace_allowed_roots=(str(tmp_path),),
        cogent_user_memory_root=str(tmp_path / "user-memory"),
        mcp_enabled=False,
        skills_enabled=False,
    )
    app = create_app(settings)

    with TestClient(app) as client:
        # 1. Health remains public, but all protected endpoints require Bearer auth.
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/api/v1/sessions").status_code == 401
        assert client.get("/api/v1/model-registry").status_code == 401

        admin_headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
        me_admin = client.get("/api/v1/auth/me", headers=admin_headers)
        assert me_admin.status_code == 200
        assert me_admin.json()["is_admin"] is True

        # 2. Admin registers two models, publishes two MaaS aliases, and registers two workspaces.
        client.put(
            "/api/v1/model-registry/connections/openai",
            json={"display_name": "OpenAI", "api_key": "sk-test-admin", "enabled": True},
            headers=admin_headers,
        ).raise_for_status()
        model_a = client.post(
            "/api/v1/model-registry/models",
            json={"provider": "openai", "model": "gpt-alpha", "enabled": True, "auto_eligible": True},
            headers=admin_headers,
        ).json()
        model_b = client.post(
            "/api/v1/model-registry/models",
            json={"provider": "openai", "model": "gpt-beta", "enabled": True, "auto_eligible": True},
            headers=admin_headers,
        ).json()
        # Also publish fake default model for offline Run execution in this test.
        fake_models = [
            m for m in client.get("/api/v1/model-registry", headers=admin_headers).json()["models"]
            if m["provider"] == "fake"
        ]
        assert fake_models
        fake_model_id = fake_models[0]["id"]

        client.put(
            "/api/v1/maas/models/alpha-chat",
            json={"model_id": model_a["id"], "instances": [{"base_url": "http://fixture-1:8081/v1"}]},
            headers=admin_headers,
        ).raise_for_status()
        client.put(
            "/api/v1/maas/models/beta-chat",
            json={"model_id": model_b["id"], "instances": [{"base_url": "http://fixture-2:8081/v1"}]},
            headers=admin_headers,
        ).raise_for_status()
        client.put(
            "/api/v1/maas/models/shared-fake",
            json={"model_id": fake_model_id, "instances": [{"base_url": "http://fixture-fake:8081/v1"}]},
            headers=admin_headers,
        ).raise_for_status()

        client.put(
            "/api/v1/workspaces/ws-alpha",
            json={"root_path": str(ws_alpha)},
            headers=admin_headers,
        ).raise_for_status()
        client.put(
            "/api/v1/workspaces/ws-beta",
            json={"root_path": str(ws_beta)},
            headers=admin_headers,
        ).raise_for_status()

        # 3. Admin creates Tenant Alpha and Tenant Beta with disjoint models & workspaces, and issues tokens.
        client.put(
            "/api/v1/tenants/alpha",
            json={
                "display_name": "Alpha Org",
                "models": ["alpha-chat", "shared-fake"],
                "workspaces": [{"workspace_id": "ws-alpha", "role": "editor"}],
                "rpm_limit": 30,
                "tpm_limit": 20000,
                "concurrency_limit": 2,
            },
            headers=admin_headers,
        ).raise_for_status()
        client.put(
            "/api/v1/tenants/beta",
            json={
                "display_name": "Beta Org",
                "models": ["beta-chat", "shared-fake"],
                "workspaces": [{"workspace_id": "ws-beta", "role": "viewer"}],
                "rpm_limit": 60,
            },
            headers=admin_headers,
        ).raise_for_status()

        tok_alpha = client.post(
            "/api/v1/tenants/alpha/tokens",
            json={"name": "alpha-web"},
            headers=admin_headers,
        ).json()
        tok_beta = client.post(
            "/api/v1/tenants/beta/tokens",
            json={"name": "beta-web"},
            headers=admin_headers,
        ).json()
        alpha_headers = {"Authorization": f"Bearer {tok_alpha['api_key']}"}
        beta_headers = {"Authorization": f"Bearer {tok_beta['api_key']}"}

        # 4. Verify Model Registry visibility isolation per tenant.
        alpha_models = {
            m["id"]
            for m in client.get("/api/v1/model-registry", headers=alpha_headers).json()["models"]
        }
        beta_models = {
            m["id"]
            for m in client.get("/api/v1/model-registry", headers=beta_headers).json()["models"]
        }
        assert alpha_models == {model_a["id"], fake_model_id}
        assert beta_models == {model_b["id"], fake_model_id}

        # 5. Verify Workspace visibility & host directory browse blocking.
        alpha_ws = [
            w["id"]
            for w in client.get("/api/v1/workspaces", headers=alpha_headers).json()["workspaces"]
        ]
        beta_ws = [
            w["id"]
            for w in client.get("/api/v1/workspaces", headers=beta_headers).json()["workspaces"]
        ]
        assert alpha_ws == ["ws-alpha"]
        assert beta_ws == ["ws-beta"]
        assert client.get("/api/v1/workspaces/ws-beta", headers=alpha_headers).status_code == 403
        assert client.get("/api/v1/workspace-directories", headers=alpha_headers).status_code == 403
        assert client.put(
            "/api/v1/workspaces/hack",
            json={"root_path": str(ws_beta)},
            headers=alpha_headers,
        ).status_code == 403

        # 6. Verify Session, Model Preference, and AgentRun isolation.
        sess_alpha = client.post("/api/v1/sessions", json={}, headers=alpha_headers).json()["id"]
        sess_beta = client.post("/api/v1/sessions", json={}, headers=beta_headers).json()["id"]

        assert client.get(f"/api/v1/sessions/{sess_alpha}", headers=alpha_headers).status_code == 200
        assert client.get(f"/api/v1/sessions/{sess_beta}", headers=alpha_headers).status_code == 403
        assert client.get(f"/api/v1/sessions/{sess_alpha}", headers=beta_headers).status_code == 403

        # Alpha cannot select Beta's model on Alpha's session, nor touch Beta's session preference.
        assert client.put(
            f"/api/v1/sessions/{sess_alpha}/model-preference",
            json={"mode": "manual", "routing_policy": "smart", "preferred_model_id": model_b["id"], "fallback_enabled": False},
            headers=alpha_headers,
        ).status_code == 403
        assert client.get(
            f"/api/v1/sessions/{sess_beta}/model-preference",
            headers=alpha_headers,
        ).status_code == 403

        # Alpha selects its granted fake model and executes an AgentRun in ws-alpha.
        assert client.put(
            f"/api/v1/sessions/{sess_alpha}/model-preference",
            json={"mode": "manual", "routing_policy": "smart", "preferred_model_id": fake_model_id, "fallback_enabled": False},
            headers=alpha_headers,
        ).status_code == 200
        run_resp = client.post(
            "/api/v1/agent/runs",
            json={"conversation_id": sess_alpha, "workspace_id": "ws-alpha", "message": "Hello from Alpha"},
            headers=alpha_headers,
        )
        assert run_resp.status_code == 202, run_resp.text
        run_id = run_resp.json()["run_id"]
        finished = _wait_terminal(client, run_id, alpha_headers)
        assert finished["status"] == "completed"
        assert [s["id"] for s in client.get("/api/v1/sessions", headers=alpha_headers).json()["sessions"]] == [sess_alpha]
        assert client.get("/api/v1/sessions", headers=beta_headers).json()["sessions"] == []

        # Beta cannot view, stream events, or cancel Alpha's Run.
        assert client.get(f"/api/v1/agent/runs/{run_id}", headers=beta_headers).status_code == 403
        assert client.get(f"/api/v1/agent/runs/{run_id}/events", headers=beta_headers).status_code == 403
        assert client.get(f"/api/v1/agent/runs/{run_id}/events/stream", headers=beta_headers).status_code == 403
        assert client.post(f"/api/v1/agent/runs/{run_id}/cancel", json={}, headers=beta_headers).status_code == 403

        # 7. Disabling Tenant Alpha blocks Alpha with 403 while Beta continues working.
        client.put(
            "/api/v1/tenants/alpha",
            json={"display_name": "Alpha Org", "status": "disabled", "models": ["alpha-chat"]},
            headers=admin_headers,
        ).raise_for_status()
        assert client.get("/api/v1/sessions", headers=alpha_headers).status_code == 403
        assert client.get("/api/v1/sessions", headers=beta_headers).status_code == 200
