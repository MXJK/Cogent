"""Repositories for Cogent tenants, tenant tokens, MaaS publications, and metering."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Callable
from uuid import UUID

from ai_agent_platform.integrations.maas_transport import Publication
from ai_agent_platform.repositories.postgres import _require_psycopg


class TenantMaasNotFoundError(LookupError):
    """Raised when a tenant, token, publication, or request does not exist."""


class TenantMaasConflictError(RuntimeError):
    """Raised when a tenant or publication operation violates constraints."""


@dataclass(frozen=True)
class TenantRecord:
    id: str
    display_name: str
    status: str
    is_admin: bool
    rpm_limit: int | None
    tpm_limit: int | None
    concurrency_limit: int | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class TenantTokenRecord:
    id: str
    tenant_id: str
    name: str
    token_prefix: str
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None


@dataclass(frozen=True)
class MaasPublicationRecord:
    alias: str
    model_id: str
    revision: int
    instances: tuple[dict[str, Any], ...]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


_SUMMARY_SELECT = """
    COUNT(*)::bigint AS total_requests,
    COUNT(*) FILTER (WHERE status <> 'rejected')::bigint AS admitted_requests,
    COUNT(*) FILTER (WHERE status = 'completed')::bigint AS completed_requests,
    COUNT(*) FILTER (WHERE status = 'failed')::bigint AS failed_requests,
    COUNT(*) FILTER (WHERE status = 'cancelled')::bigint AS cancelled_requests,
    COUNT(*) FILTER (WHERE status = 'rejected')::bigint AS rejected_requests,
    COUNT(*) FILTER (WHERE status = 'in_flight')::bigint AS in_flight_requests,
    COUNT(*) FILTER (WHERE usage_status = 'known')::bigint AS known_usage_requests,
    COUNT(*) FILTER (WHERE usage_status = 'unknown')::bigint AS unknown_usage_requests,
    COALESCE(SUM(prompt_tokens) FILTER (WHERE usage_status = 'known'), 0)::bigint AS prompt_tokens,
    COALESCE(SUM(completion_tokens) FILTER (WHERE usage_status = 'known'), 0)::bigint AS completion_tokens,
    COALESCE(SUM(total_tokens) FILTER (WHERE usage_status = 'known'), 0)::bigint AS total_tokens,
    COALESCE(SUM(reserved_tokens) FILTER (WHERE usage_status = 'unknown'), 0)::bigint AS unknown_reserved_tokens
"""

_REQUEST_COLUMNS = """
    request_id, tenant_id, alias, model_id, provider, upstream_model,
    revision, gateway_id, stream, run_id, session_id, workspace_id,
    status, http_status, error_code, usage_status,
    estimated_input_tokens, reserved_tokens,
    prompt_tokens, completion_tokens, total_tokens,
    created_at, completed_at
"""


def _empty_summary() -> dict[str, int]:
    return {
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
    }


def _summary_from_row(row: tuple[Any, ...]) -> dict[str, int]:
    return {
        "total_requests": int(row[0]),
        "admitted_requests": int(row[1]),
        "completed_requests": int(row[2]),
        "failed_requests": int(row[3]),
        "cancelled_requests": int(row[4]),
        "rejected_requests": int(row[5]),
        "in_flight_requests": int(row[6]),
        "known_usage_requests": int(row[7]),
        "unknown_usage_requests": int(row[8]),
        "prompt_tokens": int(row[9]),
        "completion_tokens": int(row[10]),
        "total_tokens": int(row[11]),
        "unknown_reserved_tokens": int(row[12]),
    }


def _summarize_dicts(items: list[dict[str, Any]]) -> dict[str, int]:
    summary = _empty_summary()
    summary["total_requests"] = len(items)
    for item in items:
        status = item.get("status")
        usage_status = item.get("usage_status")
        if status != "rejected":
            summary["admitted_requests"] += 1
        if status == "completed":
            summary["completed_requests"] += 1
        elif status == "failed":
            summary["failed_requests"] += 1
        elif status == "cancelled":
            summary["cancelled_requests"] += 1
        elif status == "rejected":
            summary["rejected_requests"] += 1
        elif status == "in_flight":
            summary["in_flight_requests"] += 1
        if usage_status == "known":
            summary["known_usage_requests"] += 1
            summary["prompt_tokens"] += int(item.get("prompt_tokens") or 0)
            summary["completion_tokens"] += int(item.get("completion_tokens") or 0)
            summary["total_tokens"] += int(item.get("total_tokens") or 0)
        elif usage_status == "unknown":
            summary["unknown_usage_requests"] += 1
            summary["unknown_reserved_tokens"] += int(item.get("reserved_tokens") or 0)
    return summary


class InMemoryTenantMaasRepository:
    """Thread-safe in-memory store mirroring PostgreSQL tenant & MaaS semantics."""

    def __init__(
        self,
        *,
        model_lookup: Callable[[str], Any] | None = None,
    ) -> None:
        self._lock = RLock()
        self._model_lookup = model_lookup
        self._tenants: dict[str, TenantRecord] = {}
        self._grants: dict[str, set[str]] = {}
        self._tokens: dict[str, tuple[TenantTokenRecord, bytes]] = {}
        self._publications: dict[str, MaasPublicationRecord] = {}
        self._next_revision = 1
        self._requests: dict[str, dict[str, Any]] = {}
        self.ensure_owner("owner")

    def bind_model_lookup(self, lookup: Callable[[str], Any]) -> None:
        self._model_lookup = lookup

    def ensure_owner(self, owner_id: str = "owner") -> TenantRecord:
        with self._lock:
            existing = self._tenants.get(owner_id)
            if existing is not None:
                if not existing.is_admin:
                    existing = replace(existing, is_admin=True, updated_at=_now())
                    self._tenants[owner_id] = existing
                return existing
            now = _now()
            record = TenantRecord(
                id=owner_id,
                display_name="Local Owner",
                status="active",
                is_admin=True,
                rpm_limit=None,
                tpm_limit=None,
                concurrency_limit=None,
                created_at=now,
                updated_at=now,
            )
            self._tenants[owner_id] = record
            self._grants.setdefault(owner_id, set())
            return record

    def list_tenants(self) -> list[tuple[TenantRecord, list[str], int]]:
        with self._lock:
            result = []
            for tid in sorted(self._tenants):
                tenant = self._tenants[tid]
                aliases = sorted(self._grants.get(tid, set()))
                active_tokens = sum(
                    1
                    for rec, _ in self._tokens.values()
                    if rec.tenant_id == tid and rec.revoked_at is None
                )
                result.append((tenant, aliases, active_tokens))
            return result

    def get_tenant(self, tenant_id: str) -> tuple[TenantRecord, list[str]] | None:
        with self._lock:
            tenant = self._tenants.get(tenant_id)
            if tenant is None:
                return None
            return tenant, sorted(self._grants.get(tenant_id, set()))

    def upsert_tenant(
        self,
        tenant_id: str,
        *,
        display_name: str | None = None,
        status: str = "active",
        is_admin: bool | None = None,
        models: list[str],
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        concurrency_limit: int | None = None,
    ) -> tuple[TenantRecord, list[str]]:
        with self._lock:
            aliases = sorted(set(models))
            for alias in aliases:
                if alias not in self._publications:
                    raise TenantMaasNotFoundError("published model not found")
            now = _now()
            existing = self._tenants.get(tenant_id)
            resolved_name = (
                display_name.strip()
                if display_name and display_name.strip()
                else (existing.display_name if existing else tenant_id)
            )
            resolved_admin = (
                existing.is_admin
                if is_admin is None and existing is not None
                else bool(is_admin)
            )
            record = TenantRecord(
                id=tenant_id,
                display_name=resolved_name,
                status=status,
                is_admin=resolved_admin,
                rpm_limit=rpm_limit,
                tpm_limit=tpm_limit,
                concurrency_limit=concurrency_limit,
                created_at=existing.created_at if existing else now,
                updated_at=now,
            )
            self._tenants[tenant_id] = record
            self._grants[tenant_id] = set(aliases)
            return record, aliases

    def delete_tenant(self, tenant_id: str) -> bool:
        with self._lock:
            if tenant_id not in self._tenants:
                return False
            del self._tenants[tenant_id]
            self._grants.pop(tenant_id, None)
            self._tokens = {
                tid: pair
                for tid, pair in self._tokens.items()
                if pair[0].tenant_id != tenant_id
            }
            return True

    def create_token(
        self,
        tenant_id: str,
        *,
        token_id: UUID,
        name: str,
        token_prefix: str,
        digest: bytes,
    ) -> TenantTokenRecord:
        with self._lock:
            if tenant_id not in self._tenants:
                raise TenantMaasNotFoundError("tenant not found")
            for _, existing_digest in self._tokens.values():
                if existing_digest == digest:
                    raise TenantMaasConflictError("duplicate token digest")
            record = TenantTokenRecord(
                id=str(token_id),
                tenant_id=tenant_id,
                name=name,
                token_prefix=token_prefix,
                created_at=_now(),
            )
            self._tokens[record.id] = (record, digest)
            return record

    def list_tokens(self, tenant_id: str) -> list[TenantTokenRecord]:
        with self._lock:
            if tenant_id not in self._tenants:
                raise TenantMaasNotFoundError("tenant not found")
            items = [
                rec
                for rec, _ in self._tokens.values()
                if rec.tenant_id == tenant_id
            ]
            return sorted(items, key=lambda item: item.created_at, reverse=True)

    def revoke_token(self, tenant_id: str, token_id: UUID) -> bool:
        with self._lock:
            key = str(token_id)
            pair = self._tokens.get(key)
            if pair is None or pair[0].tenant_id != tenant_id:
                return False
            rec, digest = pair
            if rec.revoked_at is None:
                rec = replace(rec, revoked_at=_now())
                self._tokens[key] = (rec, digest)
            return True

    def authenticate_digest(self, digest: bytes) -> TenantRecord | None:
        with self._lock:
            for key, (rec, stored_digest) in list(self._tokens.items()):
                if stored_digest == digest and rec.revoked_at is None:
                    tenant = self._tenants.get(rec.tenant_id)
                    if tenant is None:
                        return None
                    self._tokens[key] = (replace(rec, last_used_at=_now()), stored_digest)
                    return tenant
            return None

    def list_publications(self) -> list[MaasPublicationRecord]:
        with self._lock:
            return [
                self._publications[alias]
                for alias in sorted(self._publications)
            ]

    def publish_model(
        self,
        alias: str,
        *,
        model_id: str,
        instances: list[dict[str, Any]],
    ) -> MaasPublicationRecord:
        with self._lock:
            if self._model_lookup is not None and self._model_lookup(model_id) is None:
                raise TenantMaasNotFoundError("registered model not found")
            revision = self._next_revision
            self._next_revision += 1
            record = MaasPublicationRecord(
                alias=alias,
                model_id=model_id,
                revision=revision,
                instances=tuple(dict(item) for item in instances),
            )
            self._publications[alias] = record
            return record

    def unpublish_model(self, alias: str) -> None:
        with self._lock:
            self._publications.pop(alias, None)
            for grants in self._grants.values():
                grants.discard(alias)

    def delete_publications_for_model(self, model_id: str) -> None:
        with self._lock:
            removed = [
                alias
                for alias, pub in self._publications.items()
                if pub.model_id == model_id
            ]
            for alias in removed:
                self.unpublish_model(alias)

    def publications_for_tenant(
        self,
        tenant_id: str,
        *,
        is_admin: bool = False,
    ) -> dict[tuple[str, str], Publication]:
        with self._lock:
            tenant = self._tenants.get(tenant_id)
            tenant_active = bool(tenant and tenant.status == "active")
            admin_access = is_admin or bool(tenant and tenant.is_admin and tenant_active)
            granted_aliases = self._grants.get(tenant_id, set()) if tenant_active else set()
            candidates: dict[tuple[str, str], list[Publication]] = {}
            for alias in sorted(self._publications):
                pub = self._publications[alias]
                model = self._model_lookup(pub.model_id) if self._model_lookup else None
                if model is None:
                    continue
                granted = admin_access or (alias in granted_aliases)
                candidates.setdefault((model.provider, model.model), []).append(
                    Publication(alias=pub.alias, revision=pub.revision, granted=granted)
                )
            resolved: dict[tuple[str, str], Publication] = {}
            for key, items in candidates.items():
                items.sort(key=lambda item: (not item.granted, item.alias))
                resolved[key] = items[0]
            return resolved

    def granted_model_ids(
        self,
        tenant_id: str,
        *,
        is_admin: bool = False,
    ) -> set[str] | None:
        with self._lock:
            if is_admin:
                return None
            tenant = self._tenants.get(tenant_id)
            if tenant is None or tenant.status != "active":
                return set()
            if tenant.is_admin:
                return None
            granted_aliases = self._grants.get(tenant_id, set())
            return {
                self._publications[alias].model_id
                for alias in granted_aliases
                if alias in self._publications
            }

    def record_request_for_test(self, request: dict[str, Any]) -> None:
        with self._lock:
            self._requests[str(request["request_id"])] = dict(request)

    def tenant_usage(
        self,
        tenant_id: str,
        *,
        limit: int = 100,
        run_id: str | None = None,
        session_id: str | None = None,
        usage_status: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            tenant = self._tenants.get(tenant_id)
            base = [
                item
                for item in self._requests.values()
                if item.get("tenant_id") == tenant_id
                and (run_id is None or item.get("run_id") == run_id)
                and (session_id is None or item.get("session_id") == session_id)
            ]
            base.sort(
                key=lambda item: (item.get("created_at") or "", item.get("request_id") or ""),
                reverse=True,
            )
            summary = _summarize_dicts(base)
            if tenant is None and summary["total_requests"] == 0:
                raise TenantMaasNotFoundError("tenant not found")
            filtered = [
                item
                for item in base
                if usage_status is None or item.get("usage_status") == usage_status
            ][:limit]
            unknown = [
                item for item in base if item.get("usage_status") == "unknown"
            ][:limit]
            return {
                "tenant_id": tenant_id,
                "limits": {
                    "rpm_limit": tenant.rpm_limit if tenant else None,
                    "tpm_limit": tenant.tpm_limit if tenant else None,
                    "concurrency_limit": tenant.concurrency_limit if tenant else None,
                },
                "summary": summary,
                "unknown_usage_requests": unknown,
                "requests": filtered,
            }

    def get_request(self, request_id: str) -> dict[str, Any]:
        with self._lock:
            item = self._requests.get(request_id)
            if item is None:
                raise TenantMaasNotFoundError("request not found")
            return dict(item)

    def global_usage(self, *, limit: int = 100) -> dict[str, Any]:
        with self._lock:
            all_items = sorted(
                self._requests.values(),
                key=lambda item: (item.get("created_at") or "", item.get("request_id") or ""),
                reverse=True,
            )
            by_tenant: dict[str, list[dict[str, Any]]] = {}
            for item in all_items:
                by_tenant.setdefault(str(item["tenant_id"]), []).append(item)
            unknown = [
                item for item in all_items if item.get("usage_status") == "unknown"
            ][:limit]
            return {
                "summary": _summarize_dicts(all_items),
                "tenants": [
                    {"tenant_id": tid, **_summarize_dicts(by_tenant[tid])}
                    for tid in sorted(by_tenant)
                ],
                "unknown_usage_requests": unknown,
            }


def _attach_attempts(conn: Any, rows: list[tuple[Any, ...]]) -> list[dict[str, Any]]:
    if not rows:
        return []
    request_ids = [str(row[0]) for row in rows]
    attempt_rows = conn.execute(
        """
        SELECT request_id, attempt, instance_index, instance_id, upstream_host,
               status, http_status, error_code, started_at, completed_at
        FROM maas_request_attempts
        WHERE request_id = ANY(%s)
        ORDER BY request_id ASC, attempt ASC
        """,
        (request_ids,),
    ).fetchall()
    by_request: dict[str, list[dict[str, Any]]] = {}
    for row in attempt_rows:
        by_request.setdefault(str(row[0]), []).append(
            {
                "attempt": int(row[1]),
                "instance_index": int(row[2]),
                "instance_id": str(row[3]),
                "upstream_host": str(row[4]),
                "status": str(row[5]),
                "http_status": int(row[6]) if row[6] is not None else None,
                "error_code": str(row[7]) if row[7] is not None else None,
                "started_at": _iso(row[8]),
                "completed_at": _iso(row[9]),
            }
        )
    return [
        {
            "request_id": str(row[0]),
            "tenant_id": str(row[1]),
            "alias": str(row[2]),
            "model_id": str(row[3]) if row[3] is not None else None,
            "provider": str(row[4]) if row[4] is not None else None,
            "upstream_model": str(row[5]),
            "revision": int(row[6]),
            "gateway_id": str(row[7]),
            "stream": bool(row[8]),
            "run_id": str(row[9]) if row[9] is not None else None,
            "session_id": str(row[10]) if row[10] is not None else None,
            "workspace_id": str(row[11]) if row[11] is not None else None,
            "status": str(row[12]),
            "http_status": int(row[13]) if row[13] is not None else None,
            "error_code": str(row[14]) if row[14] is not None else None,
            "usage_status": str(row[15]),
            "estimated_input_tokens": int(row[16]),
            "reserved_tokens": int(row[17]),
            "prompt_tokens": int(row[18]) if row[18] is not None else None,
            "completion_tokens": int(row[19]) if row[19] is not None else None,
            "total_tokens": int(row[20]) if row[20] is not None else None,
            "created_at": _iso(row[21]),
            "completed_at": _iso(row[22]),
            "attempts": by_request.get(str(row[0]), []),
        }
        for row in rows
    ]


def _pg_tenant(row: tuple[Any, ...]) -> TenantRecord:
    return TenantRecord(
        id=str(row[0]),
        display_name=str(row[1]),
        status=str(row[2]),
        is_admin=bool(row[3]),
        rpm_limit=int(row[4]) if row[4] is not None else None,
        tpm_limit=int(row[5]) if row[5] is not None else None,
        concurrency_limit=int(row[6]) if row[6] is not None else None,
        created_at=row[7],
        updated_at=row[8],
    )


def _pg_token(row: tuple[Any, ...]) -> TenantTokenRecord:
    return TenantTokenRecord(
        id=str(row[0]),
        tenant_id=str(row[1]),
        name=str(row[2]),
        token_prefix=str(row[3]),
        created_at=row[4],
        last_used_at=row[5],
        revoked_at=row[6],
    )


class PostgresTenantMaasRepository:
    """PostgreSQL store shared with Go maas-gateway."""

    def __init__(self, *, database_url: str) -> None:
        self._database_url = database_url
        _require_psycopg()

    def _connect(self):
        psycopg = _require_psycopg()
        return psycopg.connect(self._database_url, connect_timeout=5)

    def bind_model_lookup(self, lookup: Callable[[str], Any]) -> None:
        del lookup

    def ensure_owner(self, owner_id: str = "owner") -> TenantRecord:
        with self._connect() as conn:
            row = conn.execute(
                """
                INSERT INTO tenants (id, display_name, status, is_admin)
                VALUES (%s, 'Local Owner', 'active', true)
                ON CONFLICT (id) DO UPDATE SET
                    is_admin = true,
                    updated_at = tenants.updated_at
                RETURNING id, display_name, status, is_admin,
                          rpm_limit, tpm_limit, concurrency_limit,
                          created_at, updated_at
                """,
                (owner_id,),
            ).fetchone()
        assert row is not None
        return _pg_tenant(row)

    def list_tenants(self) -> list[tuple[TenantRecord, list[str], int]]:
        with self._connect() as conn:
            tenant_rows = conn.execute(
                """
                SELECT id, display_name, status, is_admin,
                       rpm_limit, tpm_limit, concurrency_limit,
                       created_at, updated_at
                FROM tenants
                ORDER BY is_admin DESC, id ASC
                """
            ).fetchall()
            grant_rows = conn.execute(
                "SELECT tenant_id, alias FROM maas_grants ORDER BY tenant_id, alias"
            ).fetchall()
            token_rows = conn.execute(
                """
                SELECT tenant_id, COUNT(*)::int
                FROM tenant_tokens
                WHERE revoked_at IS NULL
                GROUP BY tenant_id
                """
            ).fetchall()
        grants_by_tenant: dict[str, list[str]] = {}
        for tid, alias in grant_rows:
            grants_by_tenant.setdefault(str(tid), []).append(str(alias))
        tokens_by_tenant = {str(tid): int(cnt) for tid, cnt in token_rows}
        return [
            (
                _pg_tenant(row),
                grants_by_tenant.get(str(row[0]), []),
                tokens_by_tenant.get(str(row[0]), 0),
            )
            for row in tenant_rows
        ]

    def get_tenant(self, tenant_id: str) -> tuple[TenantRecord, list[str]] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id, display_name, status, is_admin,
                       rpm_limit, tpm_limit, concurrency_limit,
                       created_at, updated_at
                FROM tenants
                WHERE id = %s
                """,
                (tenant_id,),
            ).fetchone()
            if row is None:
                return None
            aliases = [
                str(r[0])
                for r in conn.execute(
                    "SELECT alias FROM maas_grants WHERE tenant_id = %s ORDER BY alias",
                    (tenant_id,),
                ).fetchall()
            ]
        return _pg_tenant(row), aliases

    def upsert_tenant(
        self,
        tenant_id: str,
        *,
        display_name: str | None = None,
        status: str = "active",
        is_admin: bool | None = None,
        models: list[str],
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        concurrency_limit: int | None = None,
    ) -> tuple[TenantRecord, list[str]]:
        psycopg = _require_psycopg()
        aliases = sorted(set(models))
        resolved_name = display_name.strip() if display_name and display_name.strip() else None
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    INSERT INTO tenants (
                        id, display_name, status, is_admin,
                        rpm_limit, tpm_limit, concurrency_limit, updated_at
                    )
                    VALUES (
                        %s, COALESCE(%s, %s), %s, COALESCE(%s, false),
                        %s, %s, %s, now()
                    )
                    ON CONFLICT (id) DO UPDATE SET
                        display_name = COALESCE(%s, tenants.display_name),
                        status = EXCLUDED.status,
                        is_admin = COALESCE(%s, tenants.is_admin),
                        rpm_limit = EXCLUDED.rpm_limit,
                        tpm_limit = EXCLUDED.tpm_limit,
                        concurrency_limit = EXCLUDED.concurrency_limit,
                        updated_at = now()
                    RETURNING id, display_name, status, is_admin,
                              rpm_limit, tpm_limit, concurrency_limit,
                              created_at, updated_at
                    """,
                    (
                        tenant_id,
                        resolved_name,
                        tenant_id,
                        status,
                        is_admin,
                        rpm_limit,
                        tpm_limit,
                        concurrency_limit,
                        resolved_name,
                        is_admin,
                    ),
                ).fetchone()
                conn.execute("SELECT id FROM tenants WHERE id = %s FOR UPDATE", (tenant_id,))
                conn.execute("DELETE FROM maas_grants WHERE tenant_id = %s", (tenant_id,))
                if aliases:
                    conn.execute(
                        "INSERT INTO maas_grants SELECT %s, unnest(%s::text[])",
                        (tenant_id, aliases),
                    )
        except psycopg.errors.ForeignKeyViolation as exc:
            raise TenantMaasNotFoundError("published model not found") from exc
        assert row is not None
        return _pg_tenant(row), aliases

    def delete_tenant(self, tenant_id: str) -> bool:
        with self._connect() as conn:
            deleted = conn.execute("DELETE FROM tenants WHERE id = %s", (tenant_id,))
            return bool(deleted.rowcount)

    def create_token(
        self,
        tenant_id: str,
        *,
        token_id: UUID,
        name: str,
        token_prefix: str,
        digest: bytes,
    ) -> TenantTokenRecord:
        psycopg = _require_psycopg()
        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    INSERT INTO tenant_tokens (id, tenant_id, name, token_prefix, digest)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id, tenant_id, name, token_prefix, created_at, last_used_at, revoked_at
                    """,
                    (token_id, tenant_id, name, token_prefix, digest),
                ).fetchone()
        except psycopg.errors.ForeignKeyViolation as exc:
            raise TenantMaasNotFoundError("tenant not found") from exc
        assert row is not None
        return _pg_token(row)

    def list_tokens(self, tenant_id: str) -> list[TenantTokenRecord]:
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM tenants WHERE id = %s",
                (tenant_id,),
            ).fetchone()
            if exists is None:
                raise TenantMaasNotFoundError("tenant not found")
            rows = conn.execute(
                """
                SELECT id, tenant_id, name, token_prefix, created_at, last_used_at, revoked_at
                FROM tenant_tokens
                WHERE tenant_id = %s
                ORDER BY created_at DESC, id DESC
                """,
                (tenant_id,),
            ).fetchall()
        return [_pg_token(row) for row in rows]

    def revoke_token(self, tenant_id: str, token_id: UUID) -> bool:
        with self._connect() as conn:
            changed = conn.execute(
                """
                UPDATE tenant_tokens
                SET revoked_at = COALESCE(revoked_at, now())
                WHERE id = %s AND tenant_id = %s
                """,
                (token_id, tenant_id),
            )
            return bool(changed.rowcount)

    def authenticate_digest(self, digest: bytes) -> TenantRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                UPDATE tenant_tokens AS tk
                SET last_used_at = now()
                FROM tenants AS t
                WHERE tk.digest = %s
                  AND tk.revoked_at IS NULL
                  AND t.id = tk.tenant_id
                RETURNING t.id, t.display_name, t.status, t.is_admin,
                          t.rpm_limit, t.tpm_limit, t.concurrency_limit,
                          t.created_at, t.updated_at
                """,
                (digest,),
            ).fetchone()
        return _pg_tenant(row) if row is not None else None

    def list_publications(self) -> list[MaasPublicationRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT alias, model_id, revision, instances
                FROM maas_publications
                ORDER BY alias ASC
                """
            ).fetchall()
        return [
            MaasPublicationRecord(
                alias=str(row[0]),
                model_id=str(row[1]),
                revision=int(row[2]),
                instances=tuple(dict(item) for item in (row[3] or [])),
            )
            for row in rows
        ]

    def publish_model(
        self,
        alias: str,
        *,
        model_id: str,
        instances: list[dict[str, Any]],
    ) -> MaasPublicationRecord:
        psycopg = _require_psycopg()
        from psycopg.types.json import Jsonb

        try:
            with self._connect() as conn:
                row = conn.execute(
                    """
                    INSERT INTO maas_publications (alias, model_id, instances)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (alias) DO UPDATE SET
                        model_id = EXCLUDED.model_id,
                        instances = EXCLUDED.instances,
                        revision = EXCLUDED.revision
                    RETURNING revision
                    """,
                    (alias, model_id, Jsonb(instances)),
                ).fetchone()
        except psycopg.errors.ForeignKeyViolation as exc:
            raise TenantMaasNotFoundError("registered model not found") from exc
        assert row is not None
        return MaasPublicationRecord(
            alias=alias,
            model_id=model_id,
            revision=int(row[0]),
            instances=tuple(dict(item) for item in instances),
        )

    def unpublish_model(self, alias: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM maas_publications WHERE alias = %s", (alias,))

    def publications_for_tenant(
        self,
        tenant_id: str,
        *,
        is_admin: bool = False,
    ) -> dict[tuple[str, str], Publication]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT ON (m.provider, m.model)
                    m.provider,
                    m.model,
                    p.alias,
                    p.revision,
                    (
                        %s
                        OR EXISTS (
                            SELECT 1 FROM tenants adm
                            WHERE adm.id = %s AND adm.status = 'active' AND adm.is_admin
                        )
                        OR EXISTS (
                            SELECT 1
                            FROM maas_grants g
                            JOIN tenants t ON t.id = g.tenant_id AND t.status = 'active'
                            WHERE g.tenant_id = %s AND g.alias = p.alias
                        )
                    ) AS granted
                FROM maas_publications p
                JOIN registered_models m ON p.model_id = m.id
                ORDER BY m.provider, m.model, granted DESC, p.alias ASC
                """,
                (is_admin, tenant_id, tenant_id),
            ).fetchall()
        return {
            (str(provider), str(model)): Publication(
                alias=str(alias),
                revision=int(revision),
                granted=bool(granted),
            )
            for provider, model, alias, revision, granted in rows
        }

    def granted_model_ids(
        self,
        tenant_id: str,
        *,
        is_admin: bool = False,
    ) -> set[str] | None:
        if is_admin:
            return None
        with self._connect() as conn:
            tenant_row = conn.execute(
                "SELECT status, is_admin FROM tenants WHERE id = %s",
                (tenant_id,),
            ).fetchone()
            if tenant_row is None or str(tenant_row[0]) != "active":
                return set()
            if bool(tenant_row[1]):
                return None
            rows = conn.execute(
                """
                SELECT DISTINCT p.model_id
                FROM maas_grants g
                JOIN maas_publications p ON p.alias = g.alias
                WHERE g.tenant_id = %s
                """,
                (tenant_id,),
            ).fetchall()
        return {str(row[0]) for row in rows}

    def tenant_usage(
        self,
        tenant_id: str,
        *,
        limit: int = 100,
        run_id: str | None = None,
        session_id: str | None = None,
        usage_status: str | None = None,
    ) -> dict[str, Any]:
        clauses = ["tenant_id = %s"]
        params: list[Any] = [tenant_id]
        if run_id is not None:
            clauses.append("run_id = %s")
            params.append(run_id)
        if session_id is not None:
            clauses.append("session_id = %s")
            params.append(session_id)
        where_base = " AND ".join(clauses)
        list_clauses = list(clauses)
        list_params = list(params)
        if usage_status is not None:
            list_clauses.append("usage_status = %s")
            list_params.append(usage_status)
        where_list = " AND ".join(list_clauses)

        with self._connect() as conn:
            tenant_row = conn.execute(
                "SELECT rpm_limit, tpm_limit, concurrency_limit FROM tenants WHERE id = %s",
                (tenant_id,),
            ).fetchone()
            summary_row = conn.execute(
                f"SELECT {_SUMMARY_SELECT} FROM maas_requests WHERE {where_base}",
                params,
            ).fetchone()
            assert summary_row is not None
            summary = _summary_from_row(summary_row)
            if tenant_row is None and summary["total_requests"] == 0:
                raise TenantMaasNotFoundError("tenant not found")
            request_rows = conn.execute(
                f"""
                SELECT {_REQUEST_COLUMNS}
                FROM maas_requests
                WHERE {where_list}
                ORDER BY created_at DESC, request_id DESC
                LIMIT %s
                """,
                [*list_params, limit],
            ).fetchall()
            unknown_rows = conn.execute(
                f"""
                SELECT {_REQUEST_COLUMNS}
                FROM maas_requests
                WHERE {where_base} AND usage_status = 'unknown'
                ORDER BY created_at DESC, request_id DESC
                LIMIT %s
                """,
                [*params, limit],
            ).fetchall()
            requests = _attach_attempts(conn, request_rows)
            unknown_requests = _attach_attempts(conn, unknown_rows)

        return {
            "tenant_id": tenant_id,
            "limits": {
                "rpm_limit": tenant_row[0] if tenant_row else None,
                "tpm_limit": tenant_row[1] if tenant_row else None,
                "concurrency_limit": tenant_row[2] if tenant_row else None,
            },
            "summary": summary,
            "unknown_usage_requests": unknown_requests,
            "requests": requests,
        }

    def get_request(self, request_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_REQUEST_COLUMNS} FROM maas_requests WHERE request_id = %s",
                (request_id,),
            ).fetchall()
            if not rows:
                raise TenantMaasNotFoundError("request not found")
            return _attach_attempts(conn, rows)[0]

    def global_usage(self, *, limit: int = 100) -> dict[str, Any]:
        with self._connect() as conn:
            overall_row = conn.execute(
                f"SELECT {_SUMMARY_SELECT} FROM maas_requests"
            ).fetchone()
            assert overall_row is not None
            per_tenant_rows = conn.execute(
                f"""
                SELECT tenant_id, {_SUMMARY_SELECT}
                FROM maas_requests
                GROUP BY tenant_id
                ORDER BY tenant_id ASC
                """
            ).fetchall()
            unknown_rows = conn.execute(
                f"""
                SELECT {_REQUEST_COLUMNS}
                FROM maas_requests
                WHERE usage_status = 'unknown'
                ORDER BY created_at DESC, request_id DESC
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
            unknown_requests = _attach_attempts(conn, unknown_rows)

        return {
            "summary": _summary_from_row(overall_row),
            "tenants": [
                {"tenant_id": str(row[0]), **_summary_from_row(row[1:])}
                for row in per_tenant_rows
            ],
            "unknown_usage_requests": unknown_requests,
        }


__all__ = [
    "InMemoryTenantMaasRepository",
    "MaasPublicationRecord",
    "PostgresTenantMaasRepository",
    "TenantMaasConflictError",
    "TenantMaasNotFoundError",
    "TenantRecord",
    "TenantTokenRecord",
]
