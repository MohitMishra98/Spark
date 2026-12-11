"""Agent run lifecycle, HITL input, cancellation, artifacts, and SSE endpoints."""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from app.api.deps import (
    get_current_user,
    get_db_session,
    get_publisher,
    get_redis_sse,
    get_runner,
)
from app.config import settings
from app.db.session import TERMINAL_RUN_STATUSES, session_scope
from app.models.db import AgentRun, Artifact, Chat, Message, User, Workspace
from app.redis.streams import RedisStreamPublisher, stream_run_events_generator
from app.schemas.api import (
    ApprovalRequiredPayload,
    ArtifactResponse,
    CancelRunResponse,
    CreateRunRequest,
    PlanStepDTO,
    RunResponse,
    RunStatusResponse,
    UserInputRequest,
    UserInputResponse,
)
from app.services.runner import AgentRunner, RunExecutionContext, RunInputSignal

router = APIRouter(tags=["Runs"])


async def _get_owned_run(
    db: AsyncSession,
    run_id: UUID,
    user_id: UUID,
) -> AgentRun:
    """Fetch an AgentRun verifying tenant ownership via chats.user_id."""
    stmt = (
        select(AgentRun)
        .join(Chat, Chat.id == AgentRun.chat_id)
        .where(AgentRun.id == run_id, Chat.user_id == user_id)
    )
    run = (await db.execute(stmt)).scalar_one_or_none()
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found.")
    return run


async def _mark_run_failed(request: Request, run_id: UUID, err_msg: str) -> None:
    """Persist terminal failed status on a run when dispatch/queueing fails."""
    async with session_scope(request.app.state.session_factory) as err_db:
        failed_run = await err_db.get(AgentRun, run_id)
        if failed_run is not None:
            failed_run.status = "failed"
            failed_run.summary = err_msg
            failed_run.finished_at = datetime.now(timezone.utc)
            await err_db.commit()


@router.post(
    "/api/chats/{chat_id}/runs",
    response_model=RunResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_run(
    chat_id: UUID,
    req: CreateRunRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    publisher: RedisStreamPublisher = Depends(get_publisher),
    runner: AgentRunner = Depends(get_runner),
) -> RunResponse:
    """
    Initiate a sequential agent run on a chat:
    1. SELECT ... FOR UPDATE on chats (checks user ownership & status == 'active')
    2. Reject active run with 409 Conflict (backed by idx_one_active_run_per_chat)
    3. Insert agent_runs (status='queued') + user message, commit
    4. Synchronously publish 'run.queued' to Redis before starting runner
    5. Wrap runner.start_run in try/except -> mark failed + publish run.failed + return 503
    """
    chat_stmt = (
        select(Chat)
        .where(Chat.id == chat_id, Chat.user_id == current_user.id)
        .with_for_update()
    )
    chat = (await db.execute(chat_stmt)).scalar_one_or_none()
    if chat is None or chat.status != "active":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat not found.")

    workspace = (
        await db.execute(select(Workspace).where(Workspace.chat_id == chat.id))
    ).scalar_one_or_none()
    if workspace is None or workspace.status == "deleting":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found.")

    active_run = (
        await db.execute(
            select(AgentRun.id).where(
                AgentRun.chat_id == chat.id,
                AgentRun.status.notin_(TERMINAL_RUN_STATUSES),
            )
        )
    ).scalar_one_or_none()
    if active_run is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An active run is already in progress for this chat.",
        )

    run_id = uuid4()
    workflow_id = f"workflow_{run_id}"
    model_name = settings.get_model_for_tier(current_user.tier, req.model_tier)

    run = AgentRun(
        id=run_id,
        chat_id=chat.id,
        temporal_workflow_id=workflow_id,
        status="queued",
        model_name=model_name,
        prompt=req.prompt,
        history_ref=f"pg://chat_agent_state/{chat.id}",
    )
    user_message = Message(
        chat_id=chat.id,
        run_id=run_id,
        role="user",
        content=req.prompt,
    )
    db.add(run)
    db.add(user_message)
    chat.updated_at = datetime.now(timezone.utc)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An active run is already in progress for this chat.",
        ) from exc

    await db.refresh(run)

    # Synchronously publish run.queued BEFORE launching background execution
    try:
        await publisher.publish(
            run_id=run.id,
            event_type="run.queued",
            payload={"queued_at": run.created_at.isoformat()},
        )
    except Exception as exc:
        err_msg = f"Failed to queue run event stream: {exc}"
        await _mark_run_failed(request, run.id, err_msg)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to queue agent run event stream.",
        ) from exc

    ctx = RunExecutionContext(
        run_id=run.id,
        chat_id=chat.id,
        workspace_id=workspace.id,
        user_id=current_user.id,
        prompt=req.prompt,
        model_name=model_name,
        storage_ref=workspace.storage_ref,
        sandbox_id=workspace.sandbox_id,
    )

    try:
        await runner.start_run(ctx)
    except Exception as exc:
        err_msg = f"Failed to start run execution: {exc}"
        await _mark_run_failed(request, run.id, err_msg)
        try:
            await publisher.publish(
                run_id=run.id,
                event_type="run.failed",
                payload={"error": err_msg},
            )
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to dispatch agent run.",
        ) from exc

    return RunResponse(
        run_id=run.id,
        chat_id=chat.id,
        temporal_workflow_id=run.temporal_workflow_id,
        status=run.status,
        model_name=run.model_name,
        stream_url=f"/api/runs/{run.id}/events",
        created_at=run.created_at,
    )


@router.get("/api/runs/{run_id}", response_model=RunStatusResponse)
async def get_run_status(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> RunStatusResponse:
    """Return authoritative PostgreSQL run status, plan, pending approval, and cost telemetry."""
    run = await _get_owned_run(db, run_id, current_user.id)
    plan_steps = [PlanStepDTO.model_validate(step) for step in (run.plan or [])]
    pending = (
        ApprovalRequiredPayload.model_validate(run.pending_approval)
        if run.pending_approval
        else None
    )
    return RunStatusResponse(
        run_id=run.id,
        chat_id=run.chat_id,
        status=run.status,
        model_name=run.model_name,
        prompt=run.prompt,
        plan=plan_steps,
        pending_approval=pending,
        iteration_count=run.iteration_count,
        prompt_tokens=run.prompt_tokens,
        completion_tokens=run.completion_tokens,
        estimated_cost_usd=Decimal(run.estimated_cost_usd),
        summary=run.summary,
        created_at=run.created_at,
        finished_at=run.finished_at,
    )


@router.get("/api/runs/{run_id}/events")
async def stream_run_events(
    run_id: UUID,
    request: Request,
    last_event_id: str = Header(default="0", alias="Last-Event-ID"),
    current_user: User = Depends(get_current_user),
    redis_sse: Redis = Depends(get_redis_sse),
) -> EventSourceResponse:
    """
    Authorized SSE endpoint:
    - Uses short-lived DB session for ownership check (closed before returning stream).
    - Reads exclusively from isolated redis_sse pool.
    - Supports Last-Event-ID replay and periodic PG fallback.
    """
    session_factory = request.app.state.session_factory
    async with session_scope(session_factory) as db:
        run = await _get_owned_run(db, run_id, current_user.id)
        initial_status = run.status
        initial_summary = run.summary

    return EventSourceResponse(
        stream_run_events_generator(
            run_id=run_id,
            request=request,
            redis_sse=redis_sse,
            session_factory=session_factory,
            initial_status=initial_status,
            initial_summary=initial_summary,
            last_event_id=last_event_id,
        ),
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/runs/{run_id}/input", response_model=UserInputResponse)
async def submit_run_input(
    run_id: UUID,
    req: UserInputRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    runner: AgentRunner = Depends(get_runner),
) -> UserInputResponse:
    """Deliver HITL approval/rejection or live guidance to an active run."""
    run = await _get_owned_run(db, run_id, current_user.id)
    if run.status in TERMINAL_RUN_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot send input to a finished run.",
        )

    if req.action in ("approve", "reject") and run.pending_approval and req.approval_id:
        expected_id = str(run.pending_approval.get("approval_id", ""))
        if expected_id and str(req.approval_id) != expected_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="approval_id does not match pending approval.",
            )

    accepted = await runner.submit_input(
        run_id,
        RunInputSignal(
            action=req.action,
            approval_id=req.approval_id,
            message=req.message,
        ),
    )
    return UserInputResponse(run_id=run_id, status=run.status, accepted=accepted)


@router.post("/api/runs/{run_id}/cancel", response_model=CancelRunResponse)
async def cancel_run(
    run_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
    publisher: RedisStreamPublisher = Depends(get_publisher),
    runner: AgentRunner = Depends(get_runner),
) -> CancelRunResponse:
    """Cancel an active agent run and emit run.cancelled if not already terminal."""
    run = await _get_owned_run(db, run_id, current_user.id)
    if run.status in TERMINAL_RUN_STATUSES:
        return CancelRunResponse(run_id=run.id, status=run.status)

    await runner.cancel_run(run.id, reason="Cancelled by user")

    async with session_scope(request.app.state.session_factory) as check_db:
        refreshed = await check_db.get(AgentRun, run.id)
        if refreshed is not None and refreshed.status not in TERMINAL_RUN_STATUSES:
            refreshed.status = "cancelled"
            refreshed.summary = "Cancelled by user"
            refreshed.pending_approval = None
            refreshed.finished_at = datetime.now(timezone.utc)
            await check_db.commit()
            await publisher.publish(
                run.id,
                "run.cancelled",
                {"reason": "Cancelled by user"},
            )
            return CancelRunResponse(run_id=run.id, status="cancelled")
        final_status = refreshed.status if refreshed is not None else "cancelled"
        return CancelRunResponse(run_id=run.id, status=final_status)


@router.get("/api/runs/{run_id}/artifacts", response_model=list[ArtifactResponse])
async def list_run_artifacts(
    run_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> list[ArtifactResponse]:
    """List artifacts recorded for a specific run (with tenant ownership check)."""
    await _get_owned_run(db, run_id, current_user.id)
    artifacts = (
        await db.execute(
            select(Artifact)
            .where(Artifact.run_id == run_id)
            .order_by(Artifact.file_path.asc())
        )
    ).scalars().all()
    return [ArtifactResponse.model_validate(a) for a in artifacts]
