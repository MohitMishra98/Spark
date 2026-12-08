"""Short-lived DB persistence service for Phase 1 run execution and tool syncing."""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import TERMINAL_RUN_STATUSES, session_scope
from app.models.db import (
    AgentRun,
    Artifact,
    ChatAgentState,
    Message,
    ToolExecution,
    Workspace,
)
from app.schemas.api import PlanStepDTO
from app.schemas.sandbox import ArtifactDelta

_UNSET = object()


class RunPersistenceService:
    """
    Provides short-lived DB transactions for updating run status, plans,
    telemetry, messages, agent state checkpoints, tool audits, and artifacts.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def mark_run_status(
        self,
        run_id: UUID,
        status: str,
        *,
        summary: Optional[str] = None,
        pending_approval: Any = _UNSET,
        finished_at: Any = _UNSET,
        history_ref: Any = _UNSET,
    ) -> None:
        """Update agent_runs status and optional fields in a short-lived transaction."""
        async with session_scope(self.session_factory) as db:
            run = await db.get(AgentRun, run_id)
            if run is None:
                return
            run.status = status
            if summary is not None:
                run.summary = summary
            if pending_approval is not _UNSET:
                run.pending_approval = pending_approval
            if history_ref is not _UNSET:
                run.history_ref = history_ref
            if finished_at is not _UNSET:
                run.finished_at = finished_at
            elif status in TERMINAL_RUN_STATUSES and run.finished_at is None:
                run.finished_at = datetime.now(timezone.utc)
            await db.commit()

    async def get_run_status(self, run_id: UUID) -> Optional[str]:
        """Fetch current status of a run."""
        async with session_scope(self.session_factory) as db:
            result = await db.execute(select(AgentRun.status).where(AgentRun.id == run_id))
            return result.scalar_one_or_none()

    async def update_run_plan(
        self,
        run_id: UUID,
        steps: list[PlanStepDTO | dict[str, Any]],
    ) -> None:
        """Persist updated task plan milestones on agent_runs."""
        serialized = [
            s.model_dump(mode="json") if isinstance(s, PlanStepDTO) else dict(s)
            for s in steps
        ]
        async with session_scope(self.session_factory) as db:
            run = await db.get(AgentRun, run_id)
            if run is None:
                return
            run.plan = serialized
            await db.commit()

    async def update_run_telemetry(
        self,
        run_id: UUID,
        *,
        iteration_count: Optional[int] = None,
        prompt_tokens: Optional[int] = None,
        completion_tokens: Optional[int] = None,
        estimated_cost_usd: Optional[Decimal] = None,
    ) -> None:
        """Idempotently set absolute cumulative telemetry totals for a run."""
        async with session_scope(self.session_factory) as db:
            run = await db.get(AgentRun, run_id)
            if run is None:
                return
            if iteration_count is not None:
                run.iteration_count = iteration_count
            if prompt_tokens is not None:
                run.prompt_tokens = prompt_tokens
            if completion_tokens is not None:
                run.completion_tokens = completion_tokens
            if estimated_cost_usd is not None:
                run.estimated_cost_usd = estimated_cost_usd
            await db.commit()

    async def append_message(
        self,
        chat_id: UUID,
        role: str,
        content: str,
        *,
        run_id: Optional[UUID] = None,
        turn_index: Optional[int] = None,
        seq: int = 0,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        """Append or idempotently upsert a UI-visible chat message."""
        async with session_scope(self.session_factory) as db:
            if run_id is not None and turn_index is not None:
                existing = (
                    await db.execute(
                        select(Message).where(
                            Message.run_id == run_id,
                            Message.turn_index == turn_index,
                            Message.role == role,
                            Message.seq == seq,
                        )
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    existing.content = content
                    if metadata is not None:
                        existing.metadata_ = metadata
                    await db.commit()
                    return

            msg = Message(
                chat_id=chat_id,
                run_id=run_id,
                turn_index=turn_index,
                seq=seq,
                role=role,
                content=content,
                metadata_=metadata or {},
            )
            db.add(msg)
            await db.commit()

    async def load_chat_agent_state(self, chat_id: UUID) -> Optional[dict[str, Any]]:
        """Load the overwriteable chat_agent_state checkpoint for a chat."""
        async with session_scope(self.session_factory) as db:
            state = await db.get(ChatAgentState, chat_id)
            if state is None:
                return None
            return {
                "chat_id": state.chat_id,
                "last_run_id": state.last_run_id,
                "messages_json": state.messages_json,
                "deferred_results_json": state.deferred_results_json,
                "storage_ref": state.storage_ref,
                "updated_at": state.updated_at,
            }

    async def save_chat_agent_state(
        self,
        chat_id: UUID,
        *,
        last_run_id: Optional[UUID],
        messages_json: list[dict[str, Any]],
        deferred_results_json: Optional[dict[str, Any]] = None,
        storage_ref: Optional[str] = None,
    ) -> None:
        """Overwrite chat_agent_state checkpoint (atomically resetting deferred_results_json by default)."""
        async with session_scope(self.session_factory) as db:
            state = await db.get(ChatAgentState, chat_id)
            deferred = deferred_results_json if deferred_results_json is not None else {}
            if state is None:
                state = ChatAgentState(
                    chat_id=chat_id,
                    last_run_id=last_run_id,
                    messages_json=messages_json,
                    deferred_results_json=deferred,
                    storage_ref=storage_ref,
                )
                db.add(state)
            else:
                state.last_run_id = last_run_id
                state.messages_json = messages_json
                state.deferred_results_json = deferred
                if storage_ref is not None:
                    state.storage_ref = storage_ref
                state.updated_at = datetime.now(timezone.utc)
            await db.commit()

    async def record_tool_execution(
        self,
        run_id: UUID,
        *,
        turn_index: int,
        tool_call_id: str,
        tool_name: str,
        input_params: dict[str, Any],
        output_result: Optional[str],
        log_path: Optional[str],
        exit_code: Optional[int],
        status: str,
        duration_ms: int,
    ) -> None:
        """Idempotently record a tool execution audit row."""
        async with session_scope(self.session_factory) as db:
            existing = (
                await db.execute(
                    select(ToolExecution).where(
                        ToolExecution.run_id == run_id,
                        ToolExecution.turn_index == turn_index,
                        ToolExecution.tool_call_id == tool_call_id,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                existing.output_result = output_result
                existing.log_path = log_path
                existing.exit_code = exit_code
                existing.status = status
                existing.duration_ms = duration_ms
                await db.commit()
                return

            record = ToolExecution(
                run_id=run_id,
                turn_index=turn_index,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                input_params=input_params,
                output_result=output_result,
                log_path=log_path,
                exit_code=exit_code,
                status=status,
                duration_ms=duration_ms,
            )
            db.add(record)
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()

    async def sync_artifacts(
        self,
        workspace_id: UUID,
        run_id: Optional[UUID],
        deltas: list[ArtifactDelta],
    ) -> None:
        """Upsert created/modified artifacts and remove deleted ones for a workspace."""
        if not deltas:
            return
        async with session_scope(self.session_factory) as db:
            for delta in deltas:
                if delta.action == "deleted":
                    await db.execute(
                        delete(Artifact).where(
                            Artifact.workspace_id == workspace_id,
                            Artifact.file_path == delta.path,
                        )
                    )
                else:
                    existing = (
                        await db.execute(
                            select(Artifact).where(
                                Artifact.workspace_id == workspace_id,
                                Artifact.file_path == delta.path,
                            )
                        )
                    ).scalar_one_or_none()
                    if existing is None:
                        db.add(
                            Artifact(
                                run_id=run_id,
                                workspace_id=workspace_id,
                                file_path=delta.path,
                                file_size_bytes=delta.size_bytes,
                                mime_type=delta.mime_type,
                            )
                        )
                    else:
                        existing.run_id = run_id
                        existing.file_size_bytes = delta.size_bytes
                        existing.mime_type = delta.mime_type
                        existing.updated_at = datetime.now(timezone.utc)
            await db.commit()

    async def update_workspace_sandbox(
        self,
        workspace_id: UUID,
        *,
        sandbox_id: Any = _UNSET,
        status: Any = _UNSET,
    ) -> None:
        """Update workspace sandbox_id or status."""
        async with session_scope(self.session_factory) as db:
            workspace = await db.get(Workspace, workspace_id)
            if workspace is None:
                return
            if sandbox_id is not _UNSET:
                workspace.sandbox_id = sandbox_id
            if status is not _UNSET:
                workspace.status = status
            workspace.updated_at = datetime.now(timezone.utc)
            await db.commit()
