"""Workspace inspection routes (/api/workspaces/*) bound to tenant ownership."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db_session
from app.models.db import Artifact, Chat, User, Workspace
from app.schemas.api import ArtifactResponse, WorkspaceResponse

router = APIRouter(prefix="/api/workspaces", tags=["Workspaces"])


async def _get_owned_workspace(
    db: AsyncSession,
    workspace_id: UUID,
    user_id: UUID,
) -> Workspace:
    stmt = (
        select(Workspace)
        .join(Chat, Chat.id == Workspace.chat_id)
        .where(
            Workspace.id == workspace_id,
            Chat.user_id == user_id,
            Chat.status == "active",
        )
    )
    workspace = (await db.execute(stmt)).scalar_one_or_none()
    if workspace is None or workspace.status == "deleting":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found.")
    return workspace


@router.get("/{workspace_id}", response_model=WorkspaceResponse)
async def get_workspace(
    workspace_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> WorkspaceResponse:
    """Return metadata for a chat-bound 1:1 workspace owned by the caller."""
    workspace = await _get_owned_workspace(db, workspace_id, current_user.id)
    return WorkspaceResponse.model_validate(workspace)


@router.get("/{workspace_id}/artifacts", response_model=list[ArtifactResponse])
async def list_workspace_artifacts(
    workspace_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> list[ArtifactResponse]:
    """List all tracked artifacts in a workspace owned by the caller."""
    workspace = await _get_owned_workspace(db, workspace_id, current_user.id)
    artifacts = (
        await db.execute(
            select(Artifact)
            .where(Artifact.workspace_id == workspace.id)
            .order_by(Artifact.file_path.asc())
        )
    ).scalars().all()
    return [ArtifactResponse.model_validate(a) for a in artifacts]
