"""End-to-end tests for Phase1AgentExecutor (runner, tool loops, HITL, cancellation)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Optional

import pytest
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel

from app.agent.compaction import find_unresolved_tool_calls, deserialize_messages
from app.agent.pydantic_agent import create_spark_agent
from app.agent.runner import Phase1AgentExecutor, create_phase1_executor
from app.sandbox.local_sandbox import LocalSandboxManager
from app.sandbox.storage import SparkWorkspaceStorageAdapter
from app.sandbox.workspace_storage import LocalWorkspaceStorage


@dataclass(frozen=True)
class FakeRunContext:
    run_id: uuid.UUID
    chat_id: uuid.UUID
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    prompt: str
    model_name: str
    storage_ref: str
    sandbox_id: Optional[str] = None


@dataclass(frozen=True)
class FakeInputSignal:
    action: Literal["approve", "reject", "message"]
    approval_id: Optional[uuid.UUID] = None
    message: Optional[str] = None


class FakePublisher:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def publish(
        self,
        run_id: uuid.UUID | str,
        event_type: str,
        payload: Any,
        timestamp: Optional[str] = None,
    ) -> str:
        data = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else dict(payload)
        self.events.append({"run_id": str(run_id), "type": event_type, "payload": data})
        return f"1-{len(self.events)}"


class FakePersistence:
    def __init__(self) -> None:
        self.statuses: list[str] = []
        self.plans: list[Any] = []
        self.telemetry: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []
        self.chat_agent_states: dict[uuid.UUID, dict[str, Any]] = {}
        self.tool_executions: list[dict[str, Any]] = []
        self.artifacts: dict[str, dict[str, Any]] = {}
        self.workspace_sandbox_updates: list[dict[str, Any]] = []

    async def mark_run_status(
        self,
        run_id: uuid.UUID,
        status: str,
        *,
        summary: Optional[str] = None,
        pending_approval: Any = None,
        finished_at: Optional[datetime] = None,
        history_ref: Any = None,
    ) -> None:
        self.statuses.append(status)

    async def update_run_plan(self, run_id: uuid.UUID, steps: list[Any]) -> None:
        self.plans.append(steps)

    async def update_run_telemetry(
        self,
        run_id: uuid.UUID,
        *,
        iteration_count: Optional[int] = None,
        prompt_tokens: Optional[int] = None,
        completion_tokens: Optional[int] = None,
        estimated_cost_usd: Optional[Decimal] = None,
    ) -> None:
        self.telemetry.append(
            {
                "iteration_count": iteration_count,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "estimated_cost_usd": estimated_cost_usd,
            }
        )

    async def append_message(
        self,
        chat_id: uuid.UUID,
        role: str,
        content: str,
        *,
        run_id: Optional[uuid.UUID] = None,
        turn_index: Optional[int] = None,
        seq: int = 0,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        self.messages.append({"role": role, "content": content, "turn_index": turn_index})

    async def load_chat_agent_state(self, chat_id: uuid.UUID) -> Optional[dict[str, Any]]:
        return self.chat_agent_states.get(chat_id)

    async def save_chat_agent_state(
        self,
        chat_id: uuid.UUID,
        *,
        last_run_id: Optional[uuid.UUID],
        messages_json: list[dict[str, Any]],
        deferred_results_json: Optional[dict[str, Any]] = None,
        storage_ref: Optional[str] = None,
    ) -> None:
        self.chat_agent_states[chat_id] = {
            "chat_id": chat_id,
            "last_run_id": last_run_id,
            "messages_json": messages_json,
            "deferred_results_json": deferred_results_json or {},
            "storage_ref": storage_ref,
        }

    async def record_tool_execution(
        self,
        run_id: uuid.UUID,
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
        self.tool_executions.append(
            {
                "turn_index": turn_index,
                "tool_call_id": tool_call_id,
                "tool_name": tool_name,
                "log_path": log_path,
                "exit_code": exit_code,
                "status": status,
            }
        )

    async def sync_artifacts(
        self,
        workspace_id: uuid.UUID,
        run_id: Optional[uuid.UUID],
        deltas: list[Any],
    ) -> None:
        for delta in deltas:
            if delta.action == "deleted":
                self.artifacts.pop(delta.path, None)
            else:
                self.artifacts[delta.path] = {
                    "action": delta.action,
                    "size_bytes": delta.size_bytes,
                }

    async def update_workspace_sandbox(
        self,
        workspace_id: uuid.UUID,
        *,
        sandbox_id: Any = None,
        status: Any = None,
    ) -> None:
        self.workspace_sandbox_updates.append({"sandbox_id": sandbox_id, "status": status})


def _make_ctx() -> FakeRunContext:
    return FakeRunContext(
        run_id=uuid.uuid4(),
        chat_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        prompt="Create and run calc.py",
        model_name="anthropic:claude-sonnet-4-5",
        storage_ref="local://test",
    )


@pytest.mark.asyncio
async def test_phase1_executor_full_loop_self_correction_and_snapshot(tmp_path: Path) -> None:
    storage = LocalWorkspaceStorage(tmp_path / "snapshots")
    mgr = LocalSandboxManager(tmp_path / "sandboxes", storage=storage)
    adapter = SparkWorkspaceStorageAdapter(backend_storage=storage, sandbox_manager=mgr)

    step = {"n": 0}

    async def stream_fn(
        messages: list[ModelMessage],
        info: AgentInfo,
    ) -> AsyncIterator[str | DeltaToolCalls]:
        step["n"] += 1
        n = step["n"]
        if n == 1:
            yield "Setting plan and reading missing file first."
            yield {
                0: DeltaToolCall(
                    name="update_plan",
                    json_args='{"steps": [{"id": 1, "description": "Create calc.py", "status": "executing"}]}',
                    tool_call_id="p1",
                )
            }
        elif n == 2:
            yield {
                0: DeltaToolCall(
                    name="read_file",
                    json_args='{"path": "missing.py"}',
                    tool_call_id="r-miss",
                )
            }
        elif n == 3:
            # Self-correct after recoverable FileNotFoundError
            yield {
                0: DeltaToolCall(
                    name="write_file",
                    json_args='{"path": "calc.py", "content": "print(6 * 7)\\n"}',
                    tool_call_id="w1",
                )
            }
        elif n == 4:
            yield {
                0: DeltaToolCall(
                    name="execute_command",
                    json_args='{"command": "python3 calc.py > out.txt"}',
                    tool_call_id="x1",
                )
            }
        else:
            yield "Created calc.py and verified output in out.txt."

    executor = create_phase1_executor(
        adapter,
        model_override=FunctionModel(stream_function=stream_fn),
    )
    ctx = _make_ctx()
    persistence = FakePersistence()
    publisher = FakePublisher()
    queue: asyncio.Queue[FakeInputSignal] = asyncio.Queue()

    await executor.execute_run(ctx, queue, persistence, publisher)

    assert persistence.statuses[-1] == "completed"
    assert set(persistence.artifacts.keys()) == {"calc.py", "out.txt"}
    assert persistence.tool_executions[0]["status"] == "error"  # missing.py recoverable error
    assert persistence.tool_executions[1]["status"] == "success"
    assert persistence.tool_executions[2]["status"] == "success"
    assert persistence.tool_executions[2]["log_path"] == f"/workspace/.spark/logs/{ctx.run_id}_t2_x1.log"

    event_types = [e["type"] for e in publisher.events]
    for required in (
        "run.started",
        "agent.status",
        "agent.plan",
        "assistant.turn_started",
        "assistant.delta",
        "assistant.turn_completed",
        "tool.started",
        "tool.completed",
        "workspace.artifacts_synced",
        "run.completed",
    ):
        assert required in event_types

    # Verify snapshot persisted to WorkspaceStorage (zero cold-boot read)
    assert await storage.read_file(str(ctx.workspace_id), "out.txt") == "42\n"


@pytest.mark.asyncio
async def test_phase1_executor_hitl_approval_rejection_and_cancellation(tmp_path: Path) -> None:
    storage = LocalWorkspaceStorage(tmp_path / "snapshots")
    mgr = LocalSandboxManager(tmp_path / "sandboxes", storage=storage)

    async def hitl_stream(
        messages: list[ModelMessage],
        info: AgentInfo,
    ) -> AsyncIterator[str | DeltaToolCalls]:
        if len(messages) <= 2:
            yield {
                0: DeltaToolCall(
                    name="execute_command",
                    json_args='{"command": "rm -rf /"}',
                    tool_call_id="danger-1",
                )
            }
        else:
            yield "Understood, skipping dangerous command."

    executor = Phase1AgentExecutor(
        workspace_storage=storage,
        sandbox_manager=mgr,
        model_override=FunctionModel(stream_function=hitl_stream),
    )
    ctx = _make_ctx()
    persistence = FakePersistence()
    publisher = FakePublisher()
    queue: asyncio.Queue[FakeInputSignal] = asyncio.Queue()

    async def reject_when_asked() -> None:
        while True:
            for ev in publisher.events:
                if ev["type"] == "approval.required":
                    await queue.put(
                        FakeInputSignal(
                            action="reject",
                            approval_id=uuid.UUID(ev["payload"]["approval_id"]),
                            message="Too dangerous",
                        )
                    )
                    return
            await asyncio.sleep(0.01)

    await asyncio.wait_for(
        asyncio.gather(
            executor.execute_run(ctx, queue, persistence, publisher),
            reject_when_asked(),
        ),
        timeout=10.0,
    )

    assert persistence.statuses[-1] == "completed"
    assert persistence.tool_executions[0]["status"] == "rejected"
    assert any(e["type"] == "approval.resolved" and e["payload"]["decision"] == "rejected" for e in publisher.events)

    # Now test mid-tool-loop cancellation reconciles dangling ToolCallParts
    async def slow_stream(
        messages: list[ModelMessage],
        info: AgentInfo,
    ) -> AsyncIterator[str | DeltaToolCalls]:
        yield {
            0: DeltaToolCall(
                name="execute_command",
                json_args='{"command": "sleep 20"}',
                tool_call_id="slow-1",
            )
        }

    cancel_executor = Phase1AgentExecutor(
        workspace_storage=storage,
        sandbox_manager=mgr,
        model_override=FunctionModel(stream_function=slow_stream),
    )
    ctx2 = _make_ctx()
    persistence2 = FakePersistence()
    publisher2 = FakePublisher()
    task = asyncio.create_task(
        cancel_executor.execute_run(ctx2, asyncio.Queue(), persistence2, publisher2)
    )
    async def wait_tool_started() -> None:
        while not any(e["type"] == "tool.started" for e in publisher2.events):
            await asyncio.sleep(0.01)

    await asyncio.wait_for(wait_tool_started(), timeout=5.0)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert persistence2.statuses[-1] == "cancelled"
    assert any(e["type"] == "run.cancelled" for e in publisher2.events)
    saved_state = persistence2.chat_agent_states[ctx2.chat_id]
    restored = deserialize_messages(saved_state["messages_json"])
    assert find_unresolved_tool_calls(restored) == []


def test_serialize_tool_result_for_model_caps_artifacts_changed() -> None:
    """Ensure model tool return payload caps artifacts_changed at 20 with omitted count."""
    from app.agent.runner import _MAX_MODEL_ARTIFACTS, _serialize_tool_result_for_model
    from app.sandbox.models import ArtifactDelta, SandboxToolResult

    deltas = [
        ArtifactDelta(path=f"out/file_{i}.py", action="created", size_bytes=10)
        for i in range(35)
    ]
    result = SandboxToolResult(
        output={"exit_code": 0},
        exit_code=0,
        artifacts_changed=deltas,
        is_error=False,
    )
    payload = _serialize_tool_result_for_model(result)
    assert len(payload["artifacts_changed"]) == _MAX_MODEL_ARTIFACTS
    assert payload["artifacts_omitted_count"] == 15
    # Original SandboxToolResult remains uncapped for DB/SSE persistence
    assert len(result.artifacts_changed) == 35
