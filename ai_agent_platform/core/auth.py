"""Identity and tenant boundary shared by HTTP routers."""

from __future__ import annotations

from dataclasses import dataclass
import hmac
import ipaddress
from typing import Any

from fastapi import HTTPException, Request

from ai_agent_platform.core.config import Settings


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    actor_user_id: str
    display_name: str
    is_admin: bool
    auth_mode: str


def _extract_bearer_token(request: Request) -> str | None:
    raw = request.headers.get("Authorization", "").strip()
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _resolve_tenant_service(request: Request, explicit: Any | None = None) -> Any | None:
    if explicit is not None:
        return explicit
    app = getattr(request, "app", None)
    state = getattr(app, "state", None)
    return getattr(state, "tenant_maas_service", None)


def request_principal(
    request: Request,
    settings: Settings,
    *,
    tenant_service: Any | None = None,
    claimed_user_id: str | None = None,
) -> Principal:
    cached = getattr(getattr(request, "state", None), "_cogent_principal", None)
    if isinstance(cached, Principal) and claimed_user_id is None:
        return cached

    owner_id = settings.single_user_id.strip() or "owner"
    if settings.auth_mode == "single_user":
        principal = Principal(
            tenant_id=owner_id,
            actor_user_id=owner_id,
            display_name="Local Owner",
            is_admin=True,
            auth_mode="single_user",
        )
    elif settings.auth_mode == "disabled":
        user_id = (
            claimed_user_id
            or request.headers.get("X-User-ID")
            or "demo_user"
        ).strip()
        raw_tenant = (request.headers.get("X-Tenant-ID") or "").strip()
        if raw_tenant:
            tenant_id = raw_tenant
        elif user_id.startswith("tenant:") and len(user_id) > 7:
            tenant_id = user_id[7:]
        else:
            tenant_id = user_id
        principal = Principal(
            tenant_id=tenant_id,
            actor_user_id=user_id,
            display_name=tenant_id,
            is_admin=is_loopback_request(request),
            auth_mode="disabled",
        )
    elif settings.auth_mode == "tenant_token":
        token = _extract_bearer_token(request)
        if not token:
            raise HTTPException(
                status_code=401,
                detail="Bearer tenant or admin token required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        admin_secret = (settings.cogent_admin_token or "").strip()
        if admin_secret and hmac.compare_digest(token, admin_secret):
            principal = Principal(
                tenant_id=owner_id,
                actor_user_id=owner_id,
                display_name="Platform Admin",
                is_admin=True,
                auth_mode="tenant_token",
            )
        else:
            service = _resolve_tenant_service(request, tenant_service)
            if service is None:
                raise HTTPException(
                    status_code=503,
                    detail="tenant authentication service is unavailable",
                )
            tenant = service.authenticate_token(token)
            if tenant is None:
                raise HTTPException(
                    status_code=401,
                    detail="invalid or revoked tenant token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if tenant.status != "active":
                raise HTTPException(
                    status_code=403,
                    detail="tenant is disabled",
                )
            actor = (
                tenant.id
                if tenant.is_admin or tenant.id == owner_id
                else f"tenant:{tenant.id}"
            )
            principal = Principal(
                tenant_id=tenant.id,
                actor_user_id=actor,
                display_name=tenant.display_name,
                is_admin=bool(tenant.is_admin),
                auth_mode="tenant_token",
            )
    else:
        supplied_secret = request.headers.get("X-Gateway-Auth", "")
        expected_secret = settings.gateway_trust_secret or ""
        if not supplied_secret or not hmac.compare_digest(
            supplied_secret, expected_secret
        ):
            raise HTTPException(status_code=401, detail="trusted gateway identity required")
        user_id = request.headers.get("X-Authenticated-User", "").strip()
        if not user_id or len(user_id) > 256:
            raise HTTPException(status_code=401, detail="authenticated user is missing")
        tenant_id = (
            request.headers.get("X-Authenticated-Tenant", "").strip() or user_id
        )
        if len(tenant_id) > 256:
            raise HTTPException(status_code=401, detail="authenticated tenant is invalid")
        principal = Principal(
            tenant_id=tenant_id,
            actor_user_id=user_id,
            display_name=tenant_id,
            is_admin=False,
            auth_mode="trusted_header",
        )

    state = getattr(request, "state", None)
    if state is not None and claimed_user_id is None:
        try:
            setattr(state, "_cogent_principal", principal)
        except Exception:
            pass
    return principal


def request_user_id(
    request: Request,
    settings: Settings,
    *,
    claimed_user_id: str | None = None,
) -> str:
    return request_principal(
        request,
        settings,
        claimed_user_id=claimed_user_id,
    ).actor_user_id


def is_loopback_request(request: Request) -> bool:
    """Return whether the HTTP peer itself is a loopback address."""
    if request.client is None:
        return False
    normalized = request.client.host.strip().strip("[]").lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def require_admin_capability(
    request: Request,
    settings: Settings,
    *,
    detail: str,
    tenant_service: Any | None = None,
) -> Principal:
    """Authorize a platform-admin capability."""
    principal = request_principal(
        request,
        settings,
        tenant_service=tenant_service,
    )
    if principal.is_admin:
        return principal
    raise HTTPException(status_code=403, detail=detail)


def require_local_capability(
    request: Request,
    settings: Settings,
    *,
    detail: str,
    tenant_service: Any | None = None,
) -> str:
    """Authorize a capability owned by the platform administrator."""
    return require_admin_capability(
        request,
        settings,
        detail=detail,
        tenant_service=tenant_service,
    ).actor_user_id


def validate_bind_host(*, host: str, auth_mode: str) -> None:
    """Fail closed when unauthenticated development would listen off-machine."""
    if auth_mode != "disabled":
        return
    normalized = host.strip().strip("[]").lower()
    if normalized == "localhost":
        return
    try:
        address = ipaddress.ip_address(normalized)
    except ValueError as exc:
        raise ValueError(
            "AUTH_MODE=disabled requires APP_HOST to be a loopback address"
        ) from exc
    if not address.is_loopback:
        raise ValueError(
            "AUTH_MODE=disabled requires APP_HOST to be a loopback address"
        )


__all__ = [
    "Principal",
    "is_loopback_request",
    "request_principal",
    "request_user_id",
    "require_admin_capability",
    "require_local_capability",
    "validate_bind_host",
]
