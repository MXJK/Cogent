"""Cogent tenant, credential, and internal MaaS management API."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, HttpUrl, field_validator

from ai_agent_platform.core import (
    Principal,
    Settings,
    request_principal,
    require_admin_capability,
)
from ai_agent_platform.model_registry import ModelRegistryService
from ai_agent_platform.repositories.tenant_maas import (
    InMemoryTenantMaasRepository,
    TenantMaasConflictError,
    TenantMaasNotFoundError,
)
from ai_agent_platform.services.tenant_maas_service import (
    TenantMaasService,
    TenantMaasValidationError,
)

_NAME = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$"
Name = Annotated[str, Field(pattern=_NAME)]
PathName = Annotated[str, Path(pattern=_NAME)]
UsageStatus = Literal["pending", "known", "unknown", "not_applicable"]
TenantStatus = Literal["active", "disabled"]
WorkspaceRole = Literal["viewer", "editor", "admin"]


class Instance(BaseModel, extra="forbid"):
    base_url: HttpUrl
    credential_file: Name | None = None

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, url: HttpUrl) -> HttpUrl:
        if any(
            value is not None
            for value in (url.username, url.password, url.query, url.fragment)
        ):
            raise ValueError("use a base URL without user info, query, or fragment")
        return url


class PublicationPayload(BaseModel, extra="forbid"):
    model_id: str = Field(min_length=1, max_length=128)
    instances: list[Instance] = Field(min_length=1, max_length=64)


class WorkspaceGrantPayload(BaseModel, extra="forbid"):
    workspace_id: str = Field(
        min_length=1,
        max_length=128,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$",
    )
    role: WorkspaceRole = "editor"


class TenantPayload(BaseModel, extra="forbid"):
    display_name: str | None = Field(default=None, max_length=120)
    status: TenantStatus = "active"
    models: list[Name] = Field(default_factory=list, max_length=1024)
    workspaces: list[WorkspaceGrantPayload] | None = Field(
        default=None,
        max_length=256,
    )
    rpm_limit: int | None = Field(default=None, ge=1, le=1_000_000)
    tpm_limit: int | None = Field(default=None, ge=1, le=1_000_000_000)
    concurrency_limit: int | None = Field(default=None, ge=1, le=100_000)


class IssueTokenPayload(BaseModel, extra="forbid"):
    name: str = Field(default="default", min_length=1, max_length=80)


def create_maas_router(
    settings: Settings,
    registry: ModelRegistryService | None = None,
    *,
    tenant_service: TenantMaasService | None = None,
) -> APIRouter:
    service = tenant_service or TenantMaasService(
        repository=InMemoryTenantMaasRepository(),
        model_registry=registry,
        gateway_urls=settings.maas_gateway_urls,
        owner_id=settings.single_user_id.strip() or "owner",
    )

    def current_principal(request: Request) -> Principal:
        return request_principal(request, settings, tenant_service=service)

    def admin_only(request: Request) -> Principal:
        return require_admin_capability(
            request,
            settings,
            detail="Tenant and MaaS administration requires platform administrator privileges",
            tenant_service=service,
        )

    router = APIRouter()

    @router.get("/auth/me")
    def get_auth_me(principal: Principal = Depends(current_principal)) -> dict[str, Any]:
        limits = {"rpm_limit": None, "tpm_limit": None, "concurrency_limit": None}
        models: list[str] = []
        workspaces: list[dict[str, str]] = []
        status_val = "active"
        try:
            detail = service.get_tenant(principal.tenant_id)
            limits = {
                "rpm_limit": detail["rpm_limit"],
                "tpm_limit": detail["tpm_limit"],
                "concurrency_limit": detail["concurrency_limit"],
            }
            models = list(detail["models"])
            workspaces = list(detail["workspaces"])
            status_val = str(detail["status"])
        except TenantMaasNotFoundError:
            if principal.is_admin:
                models = [item["alias"] for item in service.list_publications()]
        return {
            "tenant_id": principal.tenant_id,
            "actor_user_id": principal.actor_user_id,
            "display_name": principal.display_name,
            "is_admin": principal.is_admin,
            "auth_mode": principal.auth_mode,
            "status": status_val,
            "models": models,
            "workspaces": workspaces,
            "limits": limits,
            "maas_enabled": bool(settings.maas_gateway_urls),
        }

    @router.get("/tenants/me/usage")
    def get_my_usage(
        principal: Principal = Depends(current_principal),
        limit: int = Query(default=50, ge=1, le=500),
        run_id: str | None = Query(default=None, max_length=96),
        session_id: str | None = Query(default=None, max_length=96),
        usage_status: UsageStatus | None = Query(default=None),
    ) -> dict[str, Any]:
        try:
            return service.tenant_usage(
                principal.tenant_id,
                limit=limit,
                run_id=run_id,
                session_id=session_id,
                usage_status=usage_status,
            )
        except TenantMaasNotFoundError:
            return {
                "tenant_id": principal.tenant_id,
                "limits": {
                    "rpm_limit": None,
                    "tpm_limit": None,
                    "concurrency_limit": None,
                },
                "summary": {
                    "total_requests": 0,
                    "admitted_requests": 0,
                    "completed_requests": 0,
                    "failed_requests": 0,
                    "cancelled_requests": 0,
                    "rejected_requests": 0,
                    "in_flight_requests": 0,
                    "known_usage_requests": 0,
                    "unknown_usage_requests": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "unknown_reserved_tokens": 0,
                },
                "unknown_usage_requests": [],
                "requests": [],
            }

    admin = APIRouter(dependencies=[Depends(admin_only)])

    @admin.get("/tenants")
    @admin.get("/maas/tenants")
    def list_tenants() -> dict[str, Any]:
        return {"tenants": service.list_tenants()}

    @admin.get("/tenants/{tenant_id}")
    @admin.get("/maas/tenants/{tenant_id}")
    def get_tenant(tenant_id: PathName) -> dict[str, Any]:
        try:
            return service.get_tenant(tenant_id)
        except TenantMaasNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @admin.put("/tenants/{tenant_id}")
    @admin.put("/maas/tenants/{tenant_id}")
    def upsert_tenant(tenant_id: PathName, payload: TenantPayload) -> dict[str, Any]:
        try:
            return service.upsert_tenant(
                tenant_id,
                display_name=payload.display_name,
                status=payload.status,
                models=list(payload.models),
                workspaces=(
                    [item.model_dump() for item in payload.workspaces]
                    if payload.workspaces is not None
                    else None
                ),
                rpm_limit=payload.rpm_limit,
                tpm_limit=payload.tpm_limit,
                concurrency_limit=payload.concurrency_limit,
            )
        except TenantMaasNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except TenantMaasValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @admin.delete("/tenants/{tenant_id}", status_code=204)
    @admin.delete("/maas/tenants/{tenant_id}", status_code=204)
    def remove_tenant(tenant_id: PathName) -> Response:
        try:
            service.delete_tenant(tenant_id)
        except TenantMaasConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return Response(status_code=204)

    @admin.post("/tenants/{tenant_id}/tokens", status_code=201)
    def issue_tenant_token(
        tenant_id: PathName,
        response: Response,
        payload: IssueTokenPayload | None = None,
    ) -> dict[str, Any]:
        body = payload or IssueTokenPayload()
        try:
            issued = service.issue_token(tenant_id, name=body.name)
        except TenantMaasNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        response.headers["Cache-Control"] = "no-store"
        return {
            "id": issued.record.id,
            "tenant_id": issued.record.tenant_id,
            "name": issued.record.name,
            "token_prefix": issued.record.token_prefix,
            "api_key": issued.api_key,
            "created_at": issued.record.created_at.isoformat(),
        }

    @admin.get("/tenants/{tenant_id}/tokens")
    def list_tenant_tokens(tenant_id: PathName) -> dict[str, Any]:
        try:
            return {"tokens": service.list_tokens(tenant_id)}
        except TenantMaasNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @admin.delete("/tenants/{tenant_id}/tokens/{token_id}", status_code=204)
    def revoke_tenant_token(tenant_id: PathName, token_id: UUID) -> Response:
        try:
            service.revoke_token(tenant_id, token_id)
        except TenantMaasNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(status_code=204)

    @admin.get("/maas/models")
    def list_published_models() -> dict[str, Any]:
        return {"publications": service.list_publications()}

    @admin.put("/maas/models/{alias}")
    def publish(alias: PathName, publication: PublicationPayload) -> dict[str, Any]:
        instances = [item.model_dump(mode="json") for item in publication.instances]
        try:
            return service.publish_model(
                alias,
                model_id=publication.model_id,
                instances=instances,
            )
        except TenantMaasNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @admin.delete("/maas/models/{alias}", status_code=204)
    def unpublish(alias: PathName) -> Response:
        service.unpublish_model(alias)
        return Response(status_code=204)

    @admin.get("/maas/gateways")
    def inspect_gateways() -> dict[str, Any]:
        return service.inspect_gateways()

    @admin.get("/maas/metrics", response_class=PlainTextResponse)
    def gateway_prometheus_metrics() -> PlainTextResponse:
        return PlainTextResponse(
            service.collect_prometheus_metrics(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @admin.get("/maas/tenants/{tenant_id}/usage")
    @admin.get("/tenants/{tenant_id}/usage")
    def tenant_usage(
        tenant_id: PathName,
        limit: int = Query(default=100, ge=1, le=500),
        run_id: str | None = Query(default=None, max_length=96),
        session_id: str | None = Query(default=None, max_length=96),
        usage_status: UsageStatus | None = Query(default=None),
    ) -> dict[str, Any]:
        try:
            return service.tenant_usage(
                tenant_id,
                limit=limit,
                run_id=run_id,
                session_id=session_id,
                usage_status=usage_status,
            )
        except TenantMaasNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @admin.get("/maas/requests/{request_id}")
    def get_request(
        request_id: str = Path(pattern=r"^[a-fA-F0-9]{16,64}$"),
    ) -> dict[str, Any]:
        try:
            return service.get_request(request_id)
        except TenantMaasNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @admin.get("/maas/usage")
    def global_usage(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        return service.global_usage(limit=limit)

    router.include_router(admin)
    return router
