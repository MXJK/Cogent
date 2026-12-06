"""Domain service for Cogent tenants, tenant tokens, MaaS publications, and gateway telemetry."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import secrets
from typing import Any
from uuid import UUID, uuid4

import httpx

from ai_agent_platform.domain import WORKSPACE_ROLE_RANK
from ai_agent_platform.integrations.maas_transport import Publication
from ai_agent_platform.repositories.tenant_maas import (
    MaasPublicationRecord,
    TenantMaasConflictError,
    TenantMaasNotFoundError,
    TenantRecord,
    TenantTokenRecord,
)


class TenantMaasValidationError(ValueError):
    """Raised when tenant or publication configuration is invalid."""


@dataclass(frozen=True)
class IssuedTenantToken:
    record: TenantTokenRecord
    api_key: str


_METRIC_LINE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{([^}]*)\})?\s+([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)$"
)
_LABEL_PAIR_RE = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')


def tenant_actor_id(tenant_id: str, *, is_admin: bool = False) -> str:
    if is_admin or tenant_id == "owner":
        return tenant_id
    return f"tenant:{tenant_id}"


def parse_prometheus_samples(text: str) -> list[tuple[str, dict[str, str], float]]:
    samples: list[tuple[str, dict[str, str], float]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _METRIC_LINE_RE.match(line)
        if not match:
            continue
        name, raw_labels, raw_val = match.groups()
        labels = {
            k: v.replace('\\"', '"').replace("\\\\", "\\")
            for k, v in _LABEL_PAIR_RE.findall(raw_labels or "")
        }
        try:
            value = float(raw_val)
        except ValueError:
            continue
        samples.append((name, labels, value))
    return samples


class TenantMaasService:
    """Manages Cogent tenants, credentials, workspace/model grants, and MaaS observability."""

    def __init__(
        self,
        *,
        repository: Any,
        model_registry: Any | None = None,
        workspace_service: Any | None = None,
        workspace_access_service: Any | None = None,
        gateway_urls: tuple[str, ...] = (),
        owner_id: str = "owner",
    ) -> None:
        self._repository = repository
        self._model_registry = model_registry
        self._workspace_service = workspace_service
        self._workspace_access = workspace_access_service
        self._gateway_urls = gateway_urls
        self._owner_id = owner_id
        if model_registry is not None and hasattr(repository, "bind_model_lookup"):
            repository.bind_model_lookup(model_registry.get_model_domain)

    @property
    def gateway_urls(self) -> tuple[str, ...]:
        return self._gateway_urls

    def bind_model_registry(self, model_registry: Any) -> None:
        self._model_registry = model_registry
        if hasattr(self._repository, "bind_model_lookup"):
            self._repository.bind_model_lookup(model_registry.get_model_domain)

    def ensure_owner(self) -> TenantRecord:
        return self._repository.ensure_owner(self._owner_id)

    def authenticate_token(self, token: str) -> TenantRecord | None:
        cleaned = token.strip()
        if not cleaned:
            return None
        digest = hashlib.sha256(cleaned.encode("utf-8")).digest()
        return self._repository.authenticate_digest(digest)

    def list_tenants(self) -> list[dict[str, Any]]:
        rows = self._repository.list_tenants()
        usage_by_tenant: dict[str, dict[str, int]] = {}
        try:
            global_report = self._repository.global_usage(limit=1)
            usage_by_tenant = {
                item["tenant_id"]: {
                    k: v for k, v in item.items() if k != "tenant_id"
                }
                for item in global_report.get("tenants", [])
            }
        except Exception:
            usage_by_tenant = {}
        items: list[dict[str, Any]] = []
        for tenant, models, active_token_count in rows:
            actor = tenant_actor_id(tenant.id, is_admin=tenant.is_admin)
            workspaces = (
                self._workspace_access.list_user_workspaces(actor_user_id=actor)
                if self._workspace_access is not None and not tenant.is_admin
                else []
            )
            items.append(
                self._serialize_tenant(
                    tenant,
                    models=models,
                    workspaces=workspaces,
                    active_token_count=active_token_count,
                    usage_summary=usage_by_tenant.get(tenant.id),
                )
            )
        return items

    def get_tenant(self, tenant_id: str) -> dict[str, Any]:
        found = self._repository.get_tenant(tenant_id)
        if found is None:
            raise TenantMaasNotFoundError("tenant not found")
        tenant, models = found
        actor = tenant_actor_id(tenant.id, is_admin=tenant.is_admin)
        workspaces = (
            self._workspace_access.list_user_workspaces(actor_user_id=actor)
            if self._workspace_access is not None and not tenant.is_admin
            else []
        )
        tokens = [self._serialize_token(t) for t in self._repository.list_tokens(tenant_id)]
        active_tokens = sum(1 for item in tokens if item["revoked_at"] is None)
        return {
            **self._serialize_tenant(
                tenant,
                models=models,
                workspaces=workspaces,
                active_token_count=active_tokens,
            ),
            "tokens": tokens,
        }

    def upsert_tenant(
        self,
        tenant_id: str,
        *,
        display_name: str | None = None,
        status: str = "active",
        models: list[str],
        workspaces: list[dict[str, str]] | None = None,
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        concurrency_limit: int | None = None,
    ) -> dict[str, Any]:
        if status not in {"active", "disabled"}:
            raise TenantMaasValidationError("status must be 'active' or 'disabled'")
        if tenant_id == self._owner_id and status != "active":
            raise TenantMaasValidationError("built-in owner tenant cannot be disabled")
        validated_ws: list[tuple[str, str]] | None = None
        if workspaces is not None:
            validated_ws = []
            seen: set[str] = set()
            for entry in workspaces:
                wid = str(entry.get("workspace_id") or "").strip()
                role = str(entry.get("role") or "editor").strip()
                if not wid or role not in WORKSPACE_ROLE_RANK:
                    raise TenantMaasValidationError("invalid workspace grant")
                if wid in seen:
                    continue
                seen.add(wid)
                if self._workspace_service is not None:
                    try:
                        self._workspace_service.get(wid)
                    except Exception as exc:
                        raise TenantMaasNotFoundError(f"workspace not found: {wid}") from exc
                validated_ws.append((wid, role))

        tenant, granted_models = self._repository.upsert_tenant(
            tenant_id,
            display_name=display_name,
            status=status,
            is_admin=(True if tenant_id == self._owner_id else None),
            models=models,
            rpm_limit=rpm_limit,
            tpm_limit=tpm_limit,
            concurrency_limit=concurrency_limit,
        )
        actor = tenant_actor_id(tenant.id, is_admin=tenant.is_admin)
        if validated_ws is not None and self._workspace_access is not None and not tenant.is_admin:
            saved_ws = self._workspace_access.set_user_workspaces(
                actor_user_id=actor,
                grants=validated_ws,
            )
        elif self._workspace_access is not None and not tenant.is_admin:
            saved_ws = self._workspace_access.list_user_workspaces(actor_user_id=actor)
        else:
            saved_ws = []
        tokens = [self._serialize_token(t) for t in self._repository.list_tokens(tenant_id)]
        active_tokens = sum(1 for item in tokens if item["revoked_at"] is None)
        return self._serialize_tenant(
            tenant,
            models=granted_models,
            workspaces=saved_ws,
            active_token_count=active_tokens,
        )

    def delete_tenant(self, tenant_id: str) -> None:
        if tenant_id == self._owner_id:
            raise TenantMaasConflictError("built-in owner tenant cannot be deleted")
        found = self._repository.get_tenant(tenant_id)
        if found is not None:
            tenant, _ = found
            if tenant.is_admin:
                raise TenantMaasConflictError("admin tenant cannot be deleted")
            if self._workspace_access is not None:
                self._workspace_access.delete_user_access(
                    actor_user_id=tenant_actor_id(tenant.id, is_admin=False)
                )
        self._repository.delete_tenant(tenant_id)

    def issue_token(
        self,
        tenant_id: str,
        *,
        name: str = "default",
    ) -> IssuedTenantToken:
        cleaned_name = name.strip() or "default"
        token_id = uuid4()
        raw_secret = "cgt_" + secrets.token_urlsafe(32)
        prefix = raw_secret[:12]
        digest = hashlib.sha256(raw_secret.encode("utf-8")).digest()
        record = self._repository.create_token(
            tenant_id,
            token_id=token_id,
            name=cleaned_name,
            token_prefix=prefix,
            digest=digest,
        )
        return IssuedTenantToken(record=record, api_key=raw_secret)

    def list_tokens(self, tenant_id: str) -> list[dict[str, Any]]:
        return [self._serialize_token(item) for item in self._repository.list_tokens(tenant_id)]

    def revoke_token(self, tenant_id: str, token_id: UUID) -> None:
        if not self._repository.revoke_token(tenant_id, token_id):
            raise TenantMaasNotFoundError("token not found")

    def list_publications(self) -> list[dict[str, Any]]:
        publications = self._repository.list_publications()
        return [self._serialize_publication(item) for item in publications]

    def publish_model(
        self,
        alias: str,
        *,
        model_id: str,
        instances: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if self._model_registry is not None:
            if self._model_registry.get_model_domain(model_id) is None:
                raise TenantMaasNotFoundError("registered model not found")
        record = self._repository.publish_model(
            alias,
            model_id=model_id,
            instances=instances,
        )
        return self._serialize_publication(record)

    def unpublish_model(self, alias: str) -> None:
        self._repository.unpublish_model(alias)

    def publications_for_tenant(
        self,
        tenant_id: str,
        *,
        is_admin: bool = False,
    ) -> dict[tuple[str, str], Publication]:
        return self._repository.publications_for_tenant(tenant_id, is_admin=is_admin)

    def granted_model_ids(
        self,
        tenant_id: str,
        *,
        is_admin: bool = False,
    ) -> set[str] | None:
        return self._repository.granted_model_ids(tenant_id, is_admin=is_admin)

    def tenant_usage(
        self,
        tenant_id: str,
        *,
        limit: int = 100,
        run_id: str | None = None,
        session_id: str | None = None,
        usage_status: str | None = None,
    ) -> dict[str, Any]:
        return self._repository.tenant_usage(
            tenant_id,
            limit=limit,
            run_id=run_id,
            session_id=session_id,
            usage_status=usage_status,
        )

    def get_request(self, request_id: str) -> dict[str, Any]:
        return self._repository.get_request(request_id)

    def global_usage(self, *, limit: int = 100) -> dict[str, Any]:
        return self._repository.global_usage(limit=limit)

    def inspect_gateways(self, *, timeout: float = 2.0) -> dict[str, Any]:
        if not self._gateway_urls:
            return {"configured": False, "gateways": []}
        gateways: list[dict[str, Any]] = []
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            for base_url in self._gateway_urls:
                root = self._gateway_root_url(base_url)
                entry: dict[str, Any] = {
                    "url": root,
                    "gateway_id": None,
                    "lb_policy": None,
                    "healthy": False,
                    "error": None,
                    "instances": [],
                    "admission": {"allowed": 0, "rejected": 0, "error": 0},
                }
                try:
                    health_resp = client.get(f"{root}/healthz")
                    if health_resp.status_code == 200:
                        payload = health_resp.json()
                        entry["healthy"] = payload.get("status") == "ok"
                        entry["gateway_id"] = payload.get("gateway_id")
                        entry["lb_policy"] = payload.get("lb_policy")
                    else:
                        entry["error"] = f"healthz HTTP {health_resp.status_code}"
                    metrics_resp = client.get(f"{root}/metrics")
                    if metrics_resp.status_code == 200:
                        self._populate_gateway_metrics(entry, metrics_resp.text)
                except Exception as exc:
                    entry["error"] = str(exc)
                gateways.append(entry)
        return {"configured": True, "gateways": gateways}

    def collect_prometheus_metrics(self, *, timeout: float = 2.0) -> str:
        if not self._gateway_urls:
            return ""
        blocks: list[str] = []
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            for base_url in self._gateway_urls:
                root = self._gateway_root_url(base_url)
                try:
                    resp = client.get(f"{root}/metrics")
                    if resp.status_code == 200:
                        blocks.append(f"# gateway_endpoint {root}\n{resp.text.rstrip()}")
                    else:
                        blocks.append(f"# gateway_endpoint {root} error=HTTP_{resp.status_code}")
                except Exception as exc:
                    blocks.append(f"# gateway_endpoint {root} error={exc}")
        return "\n\n".join(blocks) + ("\n" if blocks else "")

    @staticmethod
    def _gateway_root_url(url: str) -> str:
        trimmed = url.rstrip("/")
        for suffix in ("/internal/v1", "/v1"):
            if trimmed.endswith(suffix):
                return trimmed[: -len(suffix)]
        return trimmed

    @staticmethod
    def _populate_gateway_metrics(entry: dict[str, Any], raw_metrics: str) -> None:
        instances: dict[tuple[str, str], dict[str, Any]] = {}
        admission = {"allowed": 0, "rejected": 0, "error": 0}
        for name, labels, value in parse_prometheus_samples(raw_metrics):
            if name == "maas_admission_decisions_total":
                decision = labels.get("decision", "")
                if decision in admission:
                    admission[decision] += int(value)
                continue
            alias = labels.get("alias")
            instance_id = labels.get("instance_id")
            if not alias or not instance_id:
                continue
            inst = instances.setdefault(
                (alias, instance_id),
                {
                    "alias": alias,
                    "instance_id": instance_id,
                    "upstream_host": labels.get("upstream_host") or "",
                    "state": "healthy",
                    "in_flight": 0,
                    "peak_in_flight": 0,
                    "ejections": 0,
                    "probes": 0,
                    "recoveries": 0,
                },
            )
            if labels.get("upstream_host") and not inst["upstream_host"]:
                inst["upstream_host"] = labels["upstream_host"]
            if name == "maas_upstream_state" and value >= 1.0:
                inst["state"] = labels.get("state") or "healthy"
            elif name == "maas_upstream_in_flight":
                inst["in_flight"] = int(value)
            elif name == "maas_upstream_in_flight_peak":
                inst["peak_in_flight"] = int(value)
            elif name == "maas_upstream_ejections_total":
                inst["ejections"] += int(value)
            elif name == "maas_upstream_probes_total":
                inst["probes"] += int(value)
            elif name == "maas_upstream_recoveries_total":
                inst["recoveries"] += int(value)
        entry["admission"] = admission
        entry["instances"] = sorted(
            instances.values(),
            key=lambda item: (item["alias"], item["instance_id"]),
        )

    @staticmethod
    def _serialize_tenant(
        tenant: TenantRecord,
        *,
        models: list[str],
        workspaces: list[dict[str, str]],
        active_token_count: int = 0,
        usage_summary: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "tenant_id": tenant.id,
            "display_name": tenant.display_name,
            "status": tenant.status,
            "is_admin": tenant.is_admin,
            "models": models,
            "workspaces": workspaces,
            "rpm_limit": tenant.rpm_limit,
            "tpm_limit": tenant.tpm_limit,
            "concurrency_limit": tenant.concurrency_limit,
            "active_token_count": active_token_count,
            "created_at": tenant.created_at.isoformat(),
            "updated_at": tenant.updated_at.isoformat(),
        }
        if usage_summary is not None:
            payload["usage_summary"] = usage_summary
        return payload

    @staticmethod
    def _serialize_token(token: TenantTokenRecord) -> dict[str, Any]:
        return {
            "id": token.id,
            "tenant_id": token.tenant_id,
            "name": token.name,
            "token_prefix": token.token_prefix,
            "created_at": token.created_at.isoformat(),
            "last_used_at": token.last_used_at.isoformat() if token.last_used_at else None,
            "revoked_at": token.revoked_at.isoformat() if token.revoked_at else None,
        }

    def _serialize_publication(self, pub: MaasPublicationRecord) -> dict[str, Any]:
        model = (
            self._model_registry.get_model_domain(pub.model_id)
            if self._model_registry is not None
            else None
        )
        return {
            "alias": pub.alias,
            "model_id": pub.model_id,
            "provider": model.provider if model is not None else None,
            "model": model.model if model is not None else None,
            "display_name": model.display_name if model is not None else None,
            "enabled": bool(model.enabled) if model is not None else None,
            "revision": pub.revision,
            "instances": list(pub.instances),
        }


__all__ = [
    "IssuedTenantToken",
    "TenantMaasService",
    "TenantMaasValidationError",
    "parse_prometheus_samples",
    "tenant_actor_id",
]
