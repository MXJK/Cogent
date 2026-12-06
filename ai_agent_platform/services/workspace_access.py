from __future__ import annotations

from typing import Any

from ai_agent_platform.domain import WORKSPACE_ROLE_RANK


class WorkspaceAccessDeniedError(PermissionError):
    pass


class WorkspaceAccessValidationError(ValueError):
    pass


class WorkspaceAccessService:
    """Workspace membership and role checks, independent of memory storage."""

    def __init__(self, *, repository: Any, workspace_service: Any) -> None:
        self._repository = repository
        self._workspace_service = workspace_service

    def ensure_workspace_admin(
        self, *, workspace_id: str, actor_user_id: str
    ) -> None:
        self._repository.ensure_member(
            workspace_id=workspace_id,
            user_id=actor_user_id,
            role="admin",
        )

    def authorize(
        self,
        *,
        workspace_id: str,
        actor_user_id: str,
        required_role: str = "viewer",
    ) -> None:
        if required_role not in WORKSPACE_ROLE_RANK:
            raise WorkspaceAccessValidationError(
                f"unsupported workspace role: {required_role}"
            )
        member = self._repository.get_member(
            workspace_id=workspace_id,
            user_id=actor_user_id,
        )
        if (
            member is None
            or WORKSPACE_ROLE_RANK.get(member.role, 0)
            < WORKSPACE_ROLE_RANK[required_role]
        ):
            raise WorkspaceAccessDeniedError(
                f"workspace role {required_role} is required"
            )

    def role_for(self, *, workspace_id: str, actor_user_id: str) -> str | None:
        member = self._repository.get_member(
            workspace_id=workspace_id,
            user_id=actor_user_id,
        )
        return member.role if member is not None else None

    def set_user_workspaces(
        self, *, actor_user_id: str, grants: list[tuple[str, str]]
    ) -> list[dict[str, str]]:
        validated: dict[str, str] = {}
        for workspace_id, role in grants:
            if role not in WORKSPACE_ROLE_RANK:
                raise WorkspaceAccessValidationError(
                    f"unsupported workspace role: {role}"
                )
            validated[workspace_id] = role
        list_for_user = getattr(self._repository, "list_members_for_user", None)
        set_member = getattr(self._repository, "set_member", None)
        remove_member = getattr(self._repository, "remove_member", None)
        if callable(list_for_user) and callable(remove_member):
            for existing in list_for_user(user_id=actor_user_id):
                if existing.workspace_id not in validated:
                    remove_member(
                        workspace_id=existing.workspace_id,
                        user_id=actor_user_id,
                    )
        if callable(set_member):
            for workspace_id, role in sorted(validated.items()):
                set_member(
                    workspace_id=workspace_id,
                    user_id=actor_user_id,
                    role=role,
                )
        return [
            {"workspace_id": wid, "role": role}
            for wid, role in sorted(validated.items())
        ]

    def list_user_workspaces(self, *, actor_user_id: str) -> list[dict[str, str]]:
        list_for_user = getattr(self._repository, "list_members_for_user", None)
        if not callable(list_for_user):
            return []
        return [
            {"workspace_id": item.workspace_id, "role": item.role}
            for item in list_for_user(user_id=actor_user_id)
        ]

    def delete_user_access(self, *, actor_user_id: str) -> None:
        list_for_user = getattr(self._repository, "list_members_for_user", None)
        remove_member = getattr(self._repository, "remove_member", None)
        if callable(list_for_user) and callable(remove_member):
            for item in list_for_user(user_id=actor_user_id):
                remove_member(
                    workspace_id=item.workspace_id,
                    user_id=actor_user_id,
                )

    def delete_workspace_state(self, *, workspace_id: str) -> None:
        delete_access = getattr(self._repository, "delete_workspace_access", None)
        if callable(delete_access):
            delete_access(workspace_id=workspace_id)


__all__ = [
    "WorkspaceAccessDeniedError",
    "WorkspaceAccessService",
    "WorkspaceAccessValidationError",
]
