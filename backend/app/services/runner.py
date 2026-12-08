"""Phase 1 AgentRunner protocol and background asyncio task runner."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Optional, Protocol
from uuid import UUID

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import TERMINAL_RUN_STATUSES, session_scope
from app.models.db import Chat
from app.redis.streams import RedisStreamPublisher
from app.services.run_persistence import RunPersistenceService
from app.services.workspace_files import WorkspaceStorageProtocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunExecutionContext:
    """Immutable metadata passed when initiating a Phase 1 background run."""

    run_id: UUID
    chat_id: UUID
    workspace_id: UUID
    user_id: UUID
    prompt: str
    model_name: str
    storage_ref: str
    sandbox_id: Optional[str] = None


@dataclass(frozen=True)
class RunInputSignal:
    """User HITL approval/rejection or live guidance delivered to an active run."""

    action: Literal["approve", "reject", "message"]
    approval_id: Optional[UUID] = None
    message: Optional[str] = None


class Phase1RunExecutor(Protocol):
    """
    Execution callback interface implemented by agent-sandbox for Phase 1.
    Runs inside a background asyncio.Task managed by BackgroundAgentRunner.
    """

    async def execute_run(
        self,
        ctx: RunExecutionContext,
        input_queue: asyncio.Queue[RunInputSignal],
        persistence: RunPersistenceService,
        publisher: RedisStreamPublisher,
    ) -> None:
        """Execute the full Phase 1 agent loop until completion, error, or cancellation."""
        ...


class AgentRunner(Protocol):
    """Runner protocol consumed by FastAPI route handlers."""

    async def start_run(self, ctx: RunExecutionContext) -> None:
        """Start background execution for an already-queued run."""
        ...

    async def cancel_run(self, run_id: UUID, reason: str = "Cancelled by user") -> bool:
        """Cancel an active run. Returns True if an active task was signalled."""
        ...

    async def submit_input(self, run_id: UUID, signal: RunInputSignal) -> bool:
        """Deliver HITL approval/rejection or guidance to a running task."""
        ...

    async def teardown_chat(
        self,
        chat_id: UUID,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        active_run_ids: list[UUID],
    ) -> None:
        """Cancel active runs, destroy cloud/storage resources, and delete the chat row."""
        ...

    async def shutdown(self) -> None:
        """Cancel and await all in-flight background tasks on app shutdown."""
        ...


class DefaultNoOpRunExecutor:
    """Minimal fallback executor when no agent-sandbox executor is registered."""

    async def execute_run(
        self,
        ctx: RunExecutionContext,
        input_queue: asyncio.Queue[RunInputSignal],
        persistence: RunPersistenceService,
        publisher: RedisStreamPublisher,
    ) -> None:
        await persistence.mark_run_status(ctx.run_id, "initializing")
        await publisher.publish(
            ctx.run_id,
            "agent.status",
            {"status": "initializing", "message": "Preparing workspace..."},
        )
        summary = "Run completed (no-op fallback executor)."
        await persistence.append_message(
            ctx.chat_id,
            "assistant",
            summary,
            run_id=ctx.run_id,
            turn_index=0,
            seq=0,
        )
        await persistence.mark_run_status(
            ctx.run_id,
            "completed",
            summary=summary,
            finished_at=datetime.now(timezone.utc),
        )
        await publisher.publish(ctx.run_id, "run.completed", {"summary": summary})


class BackgroundAgentRunner:
    """
    Phase 1 in-process asyncio runner implementing AgentRunner.
    Supports real asyncio.Task cancellation, HITL input queues, and safe
    Lock & Mark -> Teardown -> Delete chat cleanup.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        publisher: RedisStreamPublisher,
        workspace_storage: WorkspaceStorageProtocol,
        executor: Optional[Phase1RunExecutor] = None,
    ) -> None:
        self.session_factory = session_factory
        self.publisher = publisher
        self.workspace_storage = workspace_storage
        self.persistence = RunPersistenceService(session_factory)
        self.executor: Phase1RunExecutor = executor or DefaultNoOpRunExecutor()
        self._tasks: dict[UUID, asyncio.Task[None]] = {}
        self._input_queues: dict[UUID, asyncio.Queue[RunInputSignal]] = {}
        self._teardown_tasks: set[asyncio.Task[None]] = set()

    def set_executor(self, executor: Phase1RunExecutor) -> None:
        """Register or replace the Phase 1 run executor (used during app wiring)."""
        self.executor = executor

    async def start_run(self, ctx: RunExecutionContext) -> None:
        """Launch a background asyncio.Task for the queued run."""
        input_queue: asyncio.Queue[RunInputSignal] = asyncio.Queue()
        self._input_queues[ctx.run_id] = input_queue
        task = asyncio.create_task(
            self._run_wrapper(ctx, input_queue),
            name=f"spark-run-{ctx.run_id}",
        )
        self._tasks[ctx.run_id] = task

    async def _run_wrapper(
        self,
        ctx: RunExecutionContext,
        input_queue: asyncio.Queue[RunInputSignal],
    ) -> None:
        try:
            await self.executor.execute_run(ctx, input_queue, self.persistence, self.publisher)
        except asyncio.CancelledError:
            current_status = await self.persistence.get_run_status(ctx.run_id)
            if current_status not in TERMINAL_RUN_STATUSES:
                reason = "Cancelled by user"
                await self.persistence.mark_run_status(
                    ctx.run_id,
                    "cancelled",
                    summary=reason,
                    pending_approval=None,
                    finished_at=datetime.now(timezone.utc),
                )
                await self.publisher.publish(ctx.run_id, "run.cancelled", {"reason": reason})
            raise
        except Exception as exc:
            logger.exception("Unhandled error in background run %s", ctx.run_id)
            current_status = await self.persistence.get_run_status(ctx.run_id)
            if current_status not in TERMINAL_RUN_STATUSES:
                err_msg = str(exc) or exc.__class__.__name__
                await self.persistence.mark_run_status(
                    ctx.run_id,
                    "failed",
                    summary=err_msg,
                    pending_approval=None,
                    finished_at=datetime.now(timezone.utc),
                )
                await self.publisher.publish(ctx.run_id, "run.failed", {"error": err_msg})
        finally:
            self._tasks.pop(ctx.run_id, None)
            self._input_queues.pop(ctx.run_id, None)

    async def cancel_run(self, run_id: UUID, reason: str = "Cancelled by user") -> bool:
        """Cancel the background task for run_id if active."""
        task = self._tasks.get(run_id)
        if task is None or task.done():
            return False
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
        except (asyncio.CancelledError, asyncio.TimeoutError):
            pass
        except Exception:
            logger.exception("Error awaiting cancelled run %s", run_id)
        return True

    async def submit_input(self, run_id: UUID, signal: RunInputSignal) -> bool:
        """Enqueue HITL approval/rejection or guidance onto the run's input queue."""
        queue = self._input_queues.get(run_id)
        if queue is None:
            return False
        await queue.put(signal)
        return True

    async def teardown_chat(
        self,
        chat_id: UUID,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        active_run_ids: list[UUID],
    ) -> None:
        """Schedule ordered Lock & Mark -> Graceful Teardown -> Delete for a deleting chat."""
        task = asyncio.create_task(
            self._perform_teardown(chat_id, workspace_id, storage_ref, sandbox_id, active_run_ids),
            name=f"spark-teardown-{chat_id}",
        )
        self._teardown_tasks.add(task)
        task.add_done_callback(self._teardown_tasks.discard)

    async def _perform_teardown(
        self,
        chat_id: UUID,
        workspace_id: UUID,
        storage_ref: str,
        sandbox_id: Optional[str],
        active_run_ids: list[UUID],
    ) -> None:
        for run_id in active_run_ids:
            signalled = await self.cancel_run(run_id, reason="Chat deleted")
            if not signalled:
                current_status = await self.persistence.get_run_status(run_id)
                if current_status not in TERMINAL_RUN_STATUSES:
                    await self.persistence.mark_run_status(
                        run_id,
                        "cancelled",
                        summary="Chat deleted",
                        pending_approval=None,
                        finished_at=datetime.now(timezone.utc),
                    )
                    await self.publisher.publish(
                        run_id, "run.cancelled", {"reason": "Chat deleted"}
                    )

        try:
            await self.workspace_storage.delete_workspace(workspace_id, storage_ref, sandbox_id)
        except Exception:
            logger.exception("Failed deleting workspace storage %s during chat teardown", workspace_id)

        async with session_scope(self.session_factory) as db:
            await db.execute(delete(Chat).where(Chat.id == chat_id))
            await db.commit()

    async def shutdown(self) -> None:
        """Cancel all active run tasks and wait for teardown tasks cleanly."""
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._teardown_tasks:
            await asyncio.gather(*list(self._teardown_tasks), return_exceptions=True)
