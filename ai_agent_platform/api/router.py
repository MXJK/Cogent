"""Composition root for the versioned HTTP API."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from ai_agent_platform.api.routes import (
    create_agent_runs_router,
    create_change_sets_router,
    create_evals_router,
    create_health_router,
    create_knowledge_bases_router,
    create_mcp_registry_router,
    create_memory_router,
    create_model_registry_router,
    create_sessions_router,
    create_skill_registry_router,
    create_workspaces_router,
)
from ai_agent_platform.api.routes.maas import create_maas_router
from ai_agent_platform.core import (
    MetricsRegistry,
    Settings,
    TaskQueue,
    request_principal,
)
from ai_agent_platform.integrations import (
    DirectoryPicker,
    LLMClient,
    MCPConnectionManager,
    MCPRegistryService,
)
from ai_agent_platform.model_registry import ModelRegistryService
from ai_agent_platform.services import (
    ChangeSetService,
    KnowledgeBaseService,
    QueryService,
    SessionService,
    TenantMaasService,
    WorkspaceService,
)
from ai_agent_platform.skills import SkillRegistryService


def create_api_router(
    session_service: SessionService,
    llm_client: LLMClient,
    knowledge_base_service: KnowledgeBaseService,
    query_service: QueryService,
    change_set_service: ChangeSetService,
    workspace_service: WorkspaceService,
    workspace_access_service,
    file_memory_service,
    settings: Settings,
    metrics: MetricsRegistry,
    task_queue: TaskQueue,
    model_registry: ModelRegistryService,
    directory_picker: DirectoryPicker,
    mcp_registry: MCPRegistryService,
    skill_registry: SkillRegistryService,
    mcp_connection_manager: MCPConnectionManager | None = None,
    eval_service: object | None = None,
    tenant_maas_service: TenantMaasService | None = None,
) -> APIRouter:
    router = APIRouter()
    router.include_router(
        create_health_router(
            metrics,
            service_name=settings.app_name,
            session_storage=settings.session_repository,
            mcp_connection_manager=mcp_connection_manager,
        )
    )

    def enforce_authenticated(request: Request) -> None:
        if settings.auth_mode == "tenant_token":
            request_principal(
                request,
                settings,
                tenant_service=tenant_maas_service,
            )

    protected = APIRouter(dependencies=[Depends(enforce_authenticated)])
    protected.include_router(
        create_maas_router(
            settings,
            model_registry,
            tenant_service=tenant_maas_service,
        )
    )
    protected.include_router(
        create_sessions_router(
            session_service,
            settings,
            workspace_service=workspace_service,
            memory_service=workspace_access_service,
            model_registry=model_registry,
            llm_client=llm_client,
            query_service=query_service,
        )
    )
    protected.include_router(
        create_model_registry_router(model_registry, session_service, settings)
    )
    protected.include_router(create_mcp_registry_router(mcp_registry, settings))
    protected.include_router(create_skill_registry_router(skill_registry, settings))
    protected.include_router(create_agent_runs_router(query_service, settings))
    protected.include_router(
        create_evals_router(eval_service, settings=settings)
    )
    protected.include_router(create_change_sets_router(change_set_service, settings))
    protected.include_router(
        create_workspaces_router(
            workspace_service,
            memory_service=workspace_access_service,
            session_service=session_service,
            settings=settings,
            directory_picker=directory_picker,
        )
    )
    protected.include_router(
        create_memory_router(
            session_service,
            file_memory_service,
            workspace_service,
            workspace_access_service,
            query_service,
            settings,
        )
    )
    protected.include_router(
        create_knowledge_bases_router(
            knowledge_base_service,
            llm_client,
            session_service=session_service,
            workspace_service=workspace_service,
            model_registry=model_registry,
            settings=settings,
        )
    )
    router.include_router(protected)
    return router
