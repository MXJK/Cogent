"""Request-scoped internal Chat Completions transport for published Cogent models."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
from threading import Lock
from typing import Callable

import httpx
import psycopg


@dataclass(frozen=True)
class GatewayRun:
    run_id: str
    cancelled: Callable[[], bool]
    trace: Callable[[dict], None]

    async def while_active(self, receive):
        if self.cancelled():
            raise GatewayRunCancelled
        request = asyncio.create_task(receive())
        try:
            while not request.done():
                await asyncio.wait({request}, timeout=0.25)
                if self.cancelled():
                    raise GatewayRunCancelled
            return await request
        finally:
            if not request.done():
                request.cancel()
            await asyncio.gather(request, return_exceptions=True)


class GatewayRunCancelled(Exception):
    """The persisted Run cancellation interrupted an in-flight model request."""


@dataclass(frozen=True)
class Publication:
    alias: str
    revision: int
    granted: bool


def _internal_chat_url(base_url: str) -> str:
    trimmed = base_url.rstrip("/")
    for suffix in ("/internal/v1", "/v1"):
        if trimmed.endswith(suffix):
            trimmed = trimmed[: -len(suffix)]
            break
    return f"{trimmed}/internal/v1/chat/completions"


def load_publications(
    database_url: str,
    tenant_id: str,
    *,
    is_admin: bool = False,
) -> dict[tuple[str, str], Publication]:
    from .llm import LLMProviderError

    # Keep an ungranted publication in the snapshot too. An ungranted tenant
    # must never cause a published model to fall through to a direct provider.
    try:
        with psycopg.connect(database_url, connect_timeout=5) as conn:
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
    except psycopg.Error as exc:
        raise LLMProviderError(
            "MaaS publication catalog unavailable",
            code="maas_catalog_unavailable",
        ) from exc
    return {
        (str(provider), str(model)): Publication(str(alias), int(revision), bool(granted))
        for provider, model, alias, revision, granted in rows
    }


_rr_lock = Lock()
_rr_counter = 0


def _ordered_gateway_urls(urls: tuple[str, ...]) -> list[str]:
    global _rr_counter
    if len(urls) <= 1:
        return list(urls)
    with _rr_lock:
        start = _rr_counter % len(urls)
        _rr_counter += 1
    return [urls[(start + offset) % len(urls)] for offset in range(len(urls))]


@dataclass
class GatewaySession:
    urls: tuple[str, ...]
    internal_secret: str = field(repr=False)
    tenant_id: str
    is_admin: bool
    publications: dict[tuple[str, str], Publication]
    timeout: float
    run: GatewayRun | None

    async def completion(
        self,
        publication: Publication,
        payload: dict,
        on_delta: Callable,
    ) -> dict:
        from .llm import LLMProviderError
        from .native_streaming import NativeStreamAccumulator
        from ai_agent_platform.usage_ledger import current_model_usage_context

        if not self.internal_secret:
            raise LLMProviderError(
                "MaaS internal gateway secret is missing",
                code="maas_secret_missing",
            )
        if not self.tenant_id:
            raise LLMProviderError(
                "MaaS tenant identity is missing",
                code="maas_tenant_missing",
            )
        headers = {
            "X-Maas-Internal-Secret": self.internal_secret,
            "X-Cogent-Tenant-ID": self.tenant_id,
            "X-Maas-Revision": str(publication.revision),
        }
        usage = current_model_usage_context()
        if self.run:
            headers["X-Cogent-Run-ID"] = self.run.run_id
        elif usage.operation.startswith("cogent_memory_") and usage.resource_id:
            headers["X-Cogent-Run-ID"] = usage.resource_id
        if usage.session_id:
            headers["X-Cogent-Session-ID"] = usage.session_id
        if usage.workspace_id:
            headers["X-Cogent-Workspace-ID"] = usage.workspace_id
        payload = {
            **payload,
            "model": publication.alias,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        candidates = _ordered_gateway_urls(self.urls)
        if not candidates:
            raise LLMProviderError(
                "MaaS gateway endpoint is not configured",
                code="maas_transport_error",
            )

        async def receive() -> dict:
            last_connect_exc: httpx.RequestError | None = None
            for idx, base_url in enumerate(candidates):
                endpoint = _internal_chat_url(base_url)
                accumulator = NativeStreamAccumulator("maas", on_delta)
                try:
                    async with httpx.AsyncClient(
                        timeout=self.timeout,
                        trust_env=False,
                    ) as client:
                        async with client.stream(
                            "POST",
                            endpoint,
                            headers=headers,
                            json=payload,
                        ) as response:
                            request_id = response.headers.get("X-Request-ID")
                            limit_reason = response.headers.get("X-Maas-Limit-Reason")
                            retry_after = response.headers.get("Retry-After")
                            error_code: str | None = None
                            if response.status_code != 200:
                                raw_err = await response.aread()
                                try:
                                    err_obj = json.loads(raw_err.decode(errors="replace"))
                                    if isinstance(err_obj, dict) and isinstance(err_obj.get("error"), dict):
                                        raw_code = err_obj["error"].get("code")
                                        if isinstance(raw_code, str) and raw_code:
                                            error_code = raw_code
                                except ValueError:
                                    pass
                            if self.run:
                                self.run.trace(
                                    {
                                        "alias": publication.alias,
                                        "revision": publication.revision,
                                        "tenant_id": self.tenant_id,
                                        "request_id": request_id,
                                        "gateway_id": response.headers.get("X-Maas-Gateway-ID"),
                                        "instance": response.headers.get("X-Maas-Instance"),
                                        "instance_id": response.headers.get("X-Maas-Instance-ID"),
                                        "attempt": response.headers.get("X-Maas-Attempt"),
                                        "status_code": response.status_code,
                                        "limit_reason": limit_reason,
                                        "retry_after": retry_after,
                                        "error_code": error_code,
                                    }
                                )
                            if response.status_code != 200:
                                code = (
                                    "maas_rate_limited"
                                    if response.status_code == 429
                                    else "maas_http_error"
                                )
                                reason_tag = limit_reason or error_code
                                detail = f"MaaS gateway returned HTTP {response.status_code}"
                                if reason_tag:
                                    detail = f"{detail} ({reason_tag})"
                                raise LLMProviderError(detail, code=code)
                            data: list[str] = []
                            async for line in response.aiter_lines():
                                if line.startswith("data:"):
                                    data.append(line[5:].lstrip(" "))
                                elif not line and data:
                                    event = "\n".join(data)
                                    data.clear()
                                    if event == "[DONE]":
                                        result = accumulator.result()
                                        if request_id:
                                            result["_maas_request_id"] = request_id
                                        return result
                                    accumulator.parse("", json.loads(event))
                    raise LLMProviderError(
                        "MaaS stream ended before [DONE]",
                        code="maas_stream_incomplete",
                    )
                except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                    last_connect_exc = exc
                    if idx + 1 < len(candidates):
                        continue
                    raise
            assert last_connect_exc is not None
            raise last_connect_exc

        try:
            return await self.run.while_active(receive) if self.run else await receive()
        except httpx.RequestError as exc:
            raise LLMProviderError(
                "MaaS gateway connection interrupted",
                code="maas_transport_error",
            ) from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise LLMProviderError(
                "invalid MaaS stream event",
                code="maas_invalid_response",
            ) from exc


_active_run: ContextVar[GatewayRun | None] = ContextVar("workbench_model_run", default=None)


def current_model_run():
    return _active_run.get()


_session: ContextVar[GatewaySession | None] = ContextVar(
    "maas_workbench_session",
    default=None,
)


@contextmanager
def workbench_session(settings, registry, run: GatewayRun | None):
    token = _active_run.set(run)
    try:
        with _publication_session(settings, registry, run):
            yield
    finally:
        _active_run.reset(token)


@contextmanager
def _publication_session(settings, registry, run):
    from ai_agent_platform.usage_ledger import current_model_usage_context

    urls = getattr(settings, "maas_gateway_urls", None)
    if urls is None:
        raw_url = getattr(settings, "maas_gateway_url", None)
        urls = (raw_url,) if raw_url else ()
    if not urls or registry is None:
        yield
        return
    usage = current_model_usage_context()
    owner_id = getattr(settings, "single_user_id", "owner").strip() or "owner"
    tenant_id = (usage.tenant_id or owner_id).strip()
    is_admin = bool(usage.is_admin)
    publications = registry.maas_publications(tenant_id, is_admin=is_admin)
    session = GatewaySession(
        urls=tuple(urls),
        internal_secret=getattr(settings, "maas_internal_secret", None) or "",
        tenant_id=tenant_id,
        is_admin=is_admin,
        publications=publications,
        timeout=settings.llm_timeout_seconds,
        run=run,
    )
    token = _session.set(session)
    try:
        yield
    finally:
        _session.reset(token)


def current_gateway_session() -> GatewaySession | None:
    return _session.get()


def gateway_for(provider: str, model: str) -> GatewaySession | None:
    session = _session.get()
    return session if session and (provider, model) in session.publications else None
