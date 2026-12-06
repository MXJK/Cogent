"""Check the platform admin and tenant boundary on MaaS & tenant management routes."""

from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from ai_agent_platform.api.routes.maas import create_maas_router
from ai_agent_platform.core import Settings

ADMIN_TOKEN = "admin-secret-token-12345"


def admin_client(auth_mode="single_user"):
    kwargs = {"auth_mode": auth_mode}
    if auth_mode == "tenant_token":
        kwargs["cogent_admin_token"] = ADMIN_TOKEN
    app = FastAPI()
    app.include_router(create_maas_router(Settings(**kwargs), Mock(get_model_domain=lambda _: None)))
    return TestClient(app)


def test_remote_peer_cannot_administer_maas_in_disabled_auth_mode():
    response = admin_client("disabled").post("/tenants/one/tokens", headers={
        "X-Forwarded-For": "127.0.0.1",
    })
    assert response.status_code == 403


def test_removed_external_sdk_key_and_workbench_key_endpoints_return_404():
    client = admin_client("single_user")
    assert client.put("/maas/workbench/key", json={"api_key": "legacy"}).status_code in {404, 405}
    assert client.post("/maas/tenants/one/keys").status_code in {404, 405}


@pytest.mark.parametrize("instance", [
    {"base_url": "file:///etc/config"},
    {"base_url": "https://user:password@fixture.example/v1"},
    {"base_url": "https://fixture.example/v1", "credential_file": "../other"},
    {"base_url": "http://fixture/v1", "api_key": "inline"},
])
def test_publication_requires_http_base_url_and_a_secret_file_name(instance):
    response = admin_client().put("/maas/models/demo", json={"model_id": "id", "instances": [instance]})
    assert response.status_code == 422


@pytest.mark.parametrize("payload", [
    {"models": [], "rpm_limit": 0},
    {"models": [], "tpm_limit": -5},
    {"models": [], "concurrency_limit": 0},
    {"models": [], "unknown_quota": 10},
])
def test_tenant_quota_validation_rejects_non_positive_or_unknown_fields(payload):
    response = admin_client().put("/tenants/demo", json=payload)
    assert response.status_code == 422


@pytest.mark.parametrize("path", [
    "/maas/usage",
    "/tenants",
    "/tenants/one",
    "/maas/tenants/one/usage",
    "/maas/requests/0123456789abcdef0123456789abcdef",
])
def test_remote_peer_cannot_read_maas_metering_in_disabled_auth_mode(path):
    response = admin_client("disabled").get(path, headers={"X-Forwarded-For": "127.0.0.1"})
    assert response.status_code == 403


def test_tenant_token_cannot_administer_tenants_or_publications():
    client = admin_client("tenant_token")
    admin_headers = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    created = client.put("/tenants/team-a", json={"display_name": "Team A", "models": []}, headers=admin_headers)
    assert created.status_code == 200
    issued = client.post("/tenants/team-a/tokens", json={"name": "cli"}, headers=admin_headers)
    assert issued.status_code == 201
    tenant_key = issued.json()["api_key"]
    assert tenant_key.startswith("cgt_")

    tenant_headers = {"Authorization": f"Bearer {tenant_key}"}
    me = client.get("/auth/me", headers=tenant_headers)
    assert me.status_code == 200
    assert me.json()["tenant_id"] == "team-a"
    assert me.json()["is_admin"] is False

    # Self usage is allowed, platform admin endpoints are forbidden.
    assert client.get("/tenants/me/usage", headers=tenant_headers).status_code == 200
    assert client.get("/tenants", headers=tenant_headers).status_code == 403
    assert client.put("/tenants/team-b", json={"models": []}, headers=tenant_headers).status_code == 403
    assert client.get("/maas/usage", headers=tenant_headers).status_code == 403

    # Revoking the token immediately blocks access with 401.
    token_id = issued.json()["id"]
    assert client.delete(f"/tenants/team-a/tokens/{token_id}", headers=admin_headers).status_code == 204
    assert client.get("/auth/me", headers=tenant_headers).status_code == 401
