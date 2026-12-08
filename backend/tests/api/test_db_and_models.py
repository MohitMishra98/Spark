"""Tests for SQLAlchemy models, relational constraints, and RunPersistenceService."""

from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.session import session_scope
from app.models.db import (
    AgentRun,
    Artifact,
    Chat,
    ChatAgentState,
    Message,
    ToolExecution,
    User,
    Workspace,
)
from app.schemas.api import PlanStepDTO
from app.schemas.sandbox import ArtifactDelta
from app.services.auth import hash_password
from app.services.run_persistence import RunPersistenceService


@pytest.mark.asyncio
async def test_one_active_run_per_chat_index_and_cascade(db_session_factory) -> None:
    """Verify idx_one_active_run_per_chat allows only one non-terminal run per chat and cascades on delete."""
    user_id = uuid4()
    chat_id = uuid4()
    ws_id = uuid4()

    async with session_scope(db_session_factory) as db:
        db.add(User(id=user_id, email="dbtest@example.com", hashed_password=hash_password("pw123456")))
        db.add(Chat(id=chat_id, user_id=user_id, title="DB Test"))
        db.add(Workspace(id=ws_id, chat_id=chat_id, storage_ref=f"workspaces/{ws_id}"))
        await db.commit()

    run1_id = uuid4()
    async with session_scope(db_session_factory) as db:
        db.add(
            AgentRun(
                id=run1_id,
                chat_id=chat_id,
                temporal_workflow_id=f"wf_{run1_id}",
                status="queued",
                model_name="anthropic:claude-sonnet-4-5",
                prompt="Run 1",
            )
        )
        await db.commit()

    # Second active run on same chat violates idx_one_active_run_per_chat
    run2_id = uuid4()
    with pytest.raises(IntegrityError):
        async with session_scope(db_session_factory) as db:
            db.add(
                AgentRun(
                    id=run2_id,
                    chat_id=chat_id,
                    temporal_workflow_id=f"wf_{run2_id}",
                    status="executing",
                    model_name="anthropic:claude-sonnet-4-5",
                    prompt="Run 2",
                )
            )
            await db.commit()

    # Completing run1 allows a subsequent run on the same chat
    persistence = RunPersistenceService(db_session_factory)
    await persistence.mark_run_status(run1_id, "completed", summary="Done")

    run3_id = uuid4()
    async with session_scope(db_session_factory) as db:
        db.add(
            AgentRun(
                id=run3_id,
                chat_id=chat_id,
                temporal_workflow_id=f"wf_{run3_id}",
                status="queued",
                model_name="anthropic:claude-sonnet-4-5",
                prompt="Run 3",
            )
        )
        await db.commit()

    # Deleting chat cascades to workspace and runs
    async with session_scope(db_session_factory) as db:
        chat = await db.get(Chat, chat_id)
        assert chat is not None
        await db.delete(chat)
        await db.commit()

    async with session_scope(db_session_factory) as db:
        assert await db.get(Workspace, ws_id) is None
        assert await db.get(AgentRun, run1_id) is None
        assert await db.get(AgentRun, run3_id) is None


@pytest.mark.asyncio
async def test_run_persistence_idempotency_and_artifacts(db_session_factory) -> None:
    """Verify idempotent messages, tool executions, telemetry, agent state, and artifact sync."""
    user_id = uuid4()
    chat_id = uuid4()
    ws_id = uuid4()
    run_id = uuid4()

    async with session_scope(db_session_factory) as db:
        db.add(User(id=user_id, email="persist@example.com", hashed_password=hash_password("pw123456")))
        db.add(Chat(id=chat_id, user_id=user_id, title="Persist"))
        db.add(Workspace(id=ws_id, chat_id=chat_id, storage_ref=f"workspaces/{ws_id}"))
        db.add(
            AgentRun(
                id=run_id,
                chat_id=chat_id,
                temporal_workflow_id=f"wf_{run_id}",
                status="executing",
                model_name="anthropic:claude-sonnet-4-5",
                prompt="Build script",
            )
        )
        await db.commit()

    persistence = RunPersistenceService(db_session_factory)

    # Plan + telemetry
    await persistence.update_run_plan(
        run_id, [PlanStepDTO(id=1, description="Step 1", status="executing")]
    )
    await persistence.update_run_telemetry(
        run_id,
        iteration_count=2,
        prompt_tokens=1500,
        completion_tokens=400,
        estimated_cost_usd=Decimal("0.012500"),
    )

    # Idempotent assistant message upsert
    await persistence.append_message(
        chat_id, "assistant", "Draft 1", run_id=run_id, turn_index=0, seq=0
    )
    await persistence.append_message(
        chat_id, "assistant", "Final Turn 0", run_id=run_id, turn_index=0, seq=0
    )

    # Idempotent tool execution record
    await persistence.record_tool_execution(
        run_id,
        turn_index=0,
        tool_call_id="call_abc",
        tool_name="execute_command",
        input_params={"command": "pytest"},
        output_result="1 passed",
        log_path="/workspace/.spark/logs/log.txt",
        exit_code=0,
        status="success",
        duration_ms=240,
    )
    await persistence.record_tool_execution(
        run_id,
        turn_index=0,
        tool_call_id="call_abc",
        tool_name="execute_command",
        input_params={"command": "pytest"},
        output_result="2 passed",
        log_path="/workspace/.spark/logs/log.txt",
        exit_code=0,
        status="success",
        duration_ms=250,
    )

    # Chat agent state checkpoint resets deferred_results_json cleanly
    await persistence.save_chat_agent_state(
        chat_id,
        last_run_id=run_id,
        messages_json=[{"kind": "request", "parts": []}],
        deferred_results_json={"call_1": "pending"},
    )
    await persistence.save_chat_agent_state(
        chat_id,
        last_run_id=run_id,
        messages_json=[{"kind": "request", "parts": []}, {"kind": "response", "parts": []}],
    )

    # Artifact sync: create, modify, delete
    await persistence.sync_artifacts(
        ws_id,
        run_id,
        [
            ArtifactDelta(path="app.py", action="created", size_bytes=100, mime_type="text/x-python"),
            ArtifactDelta(path="temp.txt", action="created", size_bytes=12, mime_type="text/plain"),
        ],
    )
    await persistence.sync_artifacts(
        ws_id,
        run_id,
        [
            ArtifactDelta(path="app.py", action="modified", size_bytes=150, mime_type="text/x-python"),
            ArtifactDelta(path="temp.txt", action="deleted"),
        ],
    )

    async with session_scope(db_session_factory) as db:
        msgs = (await db.execute(select(Message).where(Message.chat_id == chat_id))).scalars().all()
        assert len(msgs) == 1
        assert msgs[0].content == "Final Turn 0"

        tools = (await db.execute(select(ToolExecution).where(ToolExecution.run_id == run_id))).scalars().all()
        assert len(tools) == 1
        assert tools[0].output_result == "2 passed"

        state = await db.get(ChatAgentState, chat_id)
        assert state is not None
        assert len(state.messages_json) == 2
        assert state.deferred_results_json == {}

        artifacts = (await db.execute(select(Artifact).where(Artifact.workspace_id == ws_id))).scalars().all()
        assert len(artifacts) == 1
        assert artifacts[0].file_path == "app.py"
        assert artifacts[0].file_size_bytes == 150
