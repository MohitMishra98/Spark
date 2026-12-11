"""Chat and 1:1 bound workspace REST endpoints (/api/chats/*)."""

from datetime import datetime, timezone
from typing import Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_current_user,
    get_db_session,
    get_runner,
    get_workspace_storage,
)
from app.db.session import TERMINAL_RUN_STATUSES
from app.models.db import AgentRun, Artifact, Chat, Message, User, Workspace
from app.schemas.api import (
    ChatDeleteResponse,
    ChatDetailResponse,
    ChatResponse,
    CreateChatRequest,
    FileContentResponse,
    FileTreeResponse,
    MessageResponse,
    UpdateFileContentRequest,
)
from app.services.runner import AgentRunner
from app.services.workspace_files import (
    WorkspaceStorageProtocol,
    canonicalize_workspace_path,
)

router = APIRouter(prefix="/api/chats", tags=["Chats"])


async def _get_owned_active_chat(
    db: AsyncSession,
    chat_id: UUID,
    user_id: UUID,
    *,
    for_update: bool = False,
) -> tuple[Chat, Workspace]:
    """Fetch an active chat owned by user_id along with its 1:1 workspace."""
    stmt = select(Chat).where(Chat.id == chat_id, Chat.user_id == user_id)
    if for_update:
        stmt = stmt.with_for_update()
    chat = (await db.execute(stmt)).scalar_one_or_none()
    if chat is None or chat.status != "active":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat not found.")

    workspace = (
        await db.execute(select(Workspace).where(Workspace.chat_id == chat.id))
    ).scalar_one_or_none()
    if workspace is None or workspace.status == "deleting":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found.")
    return chat, workspace


async def _get_active_run_id(db: AsyncSession, chat_id: UUID) -> Optional[UUID]:
    """Return the ID of any non-terminal run for chat_id."""
    stmt = select(AgentRun.id).where(
        AgentRun.chat_id == chat_id,
        AgentRun.status.notin_(TERMINAL_RUN_STATUSES),
    )
    return (await db.execute(stmt)).scalar_one_or_none()


@router.get("", response_model=list[ChatResponse])
async def list_chats(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> list[ChatResponse]:
    """List all active chats owned by the authenticated user."""
    rows = (
        await db.execute(
            select(Chat, Workspace)
            .join(Workspace, Workspace.chat_id == Chat.id)
            .where(Chat.user_id == current_user.id, Chat.status == "active")
            .order_by(Chat.updated_at.desc())
        )
    ).all()

    if not rows:
        return []

    chat_ids = [chat.id for chat, _ in rows]
    active_runs = (
        await db.execute(
            select(AgentRun.chat_id, AgentRun.id).where(
                AgentRun.chat_id.in_(chat_ids),
                AgentRun.status.notin_(TERMINAL_RUN_STATUSES),
            )
        )
    ).all()
    active_run_by_chat = {cid: rid for cid, rid in active_runs}

    return [
        ChatResponse(
            id=chat.id,
            title=chat.title,
            status=chat.status,
            workspace_id=workspace.id,
            workspace_status=workspace.status,
            active_run_id=active_run_by_chat.get(chat.id),
            created_at=chat.created_at,
            updated_at=chat.updated_at,
        )
        for chat, workspace in rows
    ]


@router.post("", response_model=ChatResponse, status_code=status.HTTP_201_CREATED)
async def create_chat(
    req: CreateChatRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> ChatResponse:
    """Create a new chat and automatically provision its dedicated 1:1 workspace."""
    chat_id = uuid4()
    workspace_id = uuid4()
    title = (req.title or "New Chat").strip() or "New Chat"

    chat = Chat(
        id=chat_id,
        user_id=current_user.id,
        title=title,
        status="active",
    )
    workspace = Workspace(
        id=workspace_id,
        chat_id=chat_id,
        storage_ref=f"workspaces/{workspace_id}",
        status="active",
    )
    db.add(chat)
    db.add(workspace)
    await db.commit()
    await db.refresh(chat)
    await db.refresh(workspace)

    return ChatResponse(
        id=chat.id,
        title=chat.title,
        status=chat.status,
        workspace_id=workspace.id,
        workspace_status=workspace.status,
        active_run_id=None,
        created_at=chat.created_at,
        updated_at=chat.updated_at,
    )


@router.get("/{chat_id}", response_model=ChatDetailResponse)
async def get_chat(
    chat_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> ChatDetailResponse:
    """Get chat metadata, append-only message history, active run, and bound workspace status."""
    chat, workspace = await _get_owned_active_chat(db, chat_id, current_user.id)
    active_run_id = await _get_active_run_id(db, chat.id)

    messages = (
        await db.execute(
            select(Message)
            .where(Message.chat_id == chat.id)
            .order_by(Message.created_at.asc(), Message.seq.asc())
        )
    ).scalars().all()

    return ChatDetailResponse(
        id=chat.id,
        title=chat.title,
        status=chat.status,
        workspace_id=workspace.id,
        workspace_status=workspace.status,
        active_run_id=active_run_id,
        created_at=chat.created_at,
        updated_at=chat.updated_at,
        messages=[
            MessageResponse(
                id=m.id,
                chat_id=m.chat_id,
                run_id=m.run_id,
                turn_index=m.turn_index,
                seq=m.seq,
                role=m.role,  # type: ignore[arg-type]
                content=m.content,
                metadata=m.metadata_,
                created_at=m.created_at,
            )
            for m in messages
        ],
    )


@router.delete("/{chat_id}", response_model=ChatDeleteResponse, status_code=status.HTTP_202_ACCEPTED)
async def delete_chat(
    chat_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    runner: AgentRunner = Depends(get_runner),
) -> ChatDeleteResponse:
    """
    Lock & Mark chat/workspace as 'deleting' via SELECT ... FOR UPDATE, then
    dispatch durable/async teardown (cancel active run -> delete storage -> delete DB row).
    """
    chat, workspace = await _get_owned_active_chat(
        db, chat_id, current_user.id, for_update=True
    )

    active_run_ids = list(
        (
            await db.execute(
                select(AgentRun.id).where(
                    AgentRun.chat_id == chat.id,
                    AgentRun.status.notin_(TERMINAL_RUN_STATUSES),
                )
            )
        ).scalars().all()
    )

    now = datetime.now(timezone.utc)
    chat.status = "deleting"
    chat.updated_at = now
    workspace.status = "deleting"
    workspace.updated_at = now
    workspace_id = workspace.id
    storage_ref = workspace.storage_ref
    sandbox_id = workspace.sandbox_id
    await db.commit()

    await runner.teardown_chat(
        chat_id=chat_id,
        workspace_id=workspace_id,
        storage_ref=storage_ref,
        sandbox_id=sandbox_id,
        active_run_ids=active_run_ids,
    )
    return ChatDeleteResponse(id=chat_id, status="deleting")


@router.get("/{chat_id}/files", response_model=FileTreeResponse)
async def list_chat_files(
    chat_id: UUID,
    path: str = Query(default="."),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    storage: WorkspaceStorageProtocol = Depends(get_workspace_storage),
) -> FileTreeResponse:
    """Retrieve hierarchical file tree of the chat's 1:1 /workspace."""
    chat, workspace = await _get_owned_active_chat(db, chat_id, current_user.id)
    try:
        rel_path = canonicalize_workspace_path(path, allow_root=True)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    files = await storage.list_files(
        workspace_id=workspace.id,
        storage_ref=workspace.storage_ref,
        sandbox_id=workspace.sandbox_id,
        workspace_status=workspace.status,
        path=rel_path,
    )
    return FileTreeResponse(
        chat_id=chat.id,
        workspace_id=workspace.id,
        workspace_status=workspace.status,
        files=files,
    )


@router.get("/{chat_id}/files/content", response_model=FileContentResponse)
async def read_chat_file_content(
    chat_id: UUID,
    path: str = Query(..., min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    storage: WorkspaceStorageProtocol = Depends(get_workspace_storage),
) -> FileContentResponse:
    """Read file content for Monaco editor with strict /workspace path canonicalization."""
    chat, workspace = await _get_owned_active_chat(db, chat_id, current_user.id)
    try:
        rel_path = canonicalize_workspace_path(path)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    try:
        if hasattr(storage, "read_file_with_encoding"):
            content, size_bytes, mime_type, encoding = await storage.read_file_with_encoding(
                workspace_id=workspace.id,
                storage_ref=workspace.storage_ref,
                sandbox_id=workspace.sandbox_id,
                workspace_status=workspace.status,
                path=rel_path,
            )
        else:
            content, size_bytes, mime_type = await storage.read_file(
                workspace_id=workspace.id,
                storage_ref=workspace.storage_ref,
                sandbox_id=workspace.sandbox_id,
                workspace_status=workspace.status,
                path=rel_path,
            )
            encoding = "utf-8"
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    return FileContentResponse(
        chat_id=chat.id,
        workspace_id=workspace.id,
        path=rel_path,
        content=content,
        encoding=encoding,
        size_bytes=size_bytes,
        mime_type=mime_type,
    )


@router.put("/{chat_id}/files/content", response_model=FileContentResponse)
async def update_chat_file_content(
    chat_id: UUID,
    req: UpdateFileContentRequest,
    path: str = Query(..., min_length=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    storage: WorkspaceStorageProtocol = Depends(get_workspace_storage),
) -> FileContentResponse:
    """
    Save user edits to /workspace.
    - Returns 409 Conflict if an active run is executing for this chat.
    - Enforces strict /workspace path canonicalization.
    - Invalidates paused VM sandbox_id if workspace was suspended.
    """
    try:
        rel_path = canonicalize_workspace_path(path)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    chat, workspace = await _get_owned_active_chat(
        db, chat_id, current_user.id, for_update=True
    )

    active_run_id = await _get_active_run_id(db, chat.id)
    if active_run_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Workspace files are read-only while an agent run is active.",
        )

    try:
        size_bytes, mime_type, invalidate_sandbox = await storage.write_file(
            workspace_id=workspace.id,
            storage_ref=workspace.storage_ref,
            sandbox_id=workspace.sandbox_id,
            workspace_status=workspace.status,
            path=rel_path,
            content=req.content,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    now = datetime.now(timezone.utc)
    if invalidate_sandbox:
        workspace.sandbox_id = None
        workspace.updated_at = now

    artifact = (
        await db.execute(
            select(Artifact).where(
                Artifact.workspace_id == workspace.id,
                Artifact.file_path == rel_path,
            )
        )
    ).scalar_one_or_none()
    if artifact is None:
        db.add(
            Artifact(
                workspace_id=workspace.id,
                file_path=rel_path,
                file_size_bytes=size_bytes,
                mime_type=mime_type,
            )
        )
    else:
        artifact.file_size_bytes = size_bytes
        artifact.mime_type = mime_type
        artifact.updated_at = now

    chat.updated_at = now
    await db.commit()

    return FileContentResponse(
        chat_id=chat.id,
        workspace_id=workspace.id,
        path=rel_path,
        content=req.content,
        size_bytes=size_bytes,
        mime_type=mime_type,
    )
