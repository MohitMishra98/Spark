"""Tests for stateless create_spark_agent, ExternalToolset, update_plan, and stream_agent_turn."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from pydantic_ai import DeferredToolRequests, DeferredToolResults
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel

from app.agent.dependencies import PlanStepDTO, SparkAgentDeps
from app.agent.pydantic_agent import (
    SANDBOX_EXTERNAL_TOOLSET,
    create_spark_agent,
    stream_agent_turn,
)


class RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    async def publish(
        self,
        run_id: Any,
        event_type: str,
        payload: Any,
        timestamp: str | None = None,
    ) -> str:
        data = payload.model_dump(mode="json") if hasattr(payload, "model_dump") else dict(payload)
        self.events.append({"run_id": str(run_id), "type": event_type, "payload": data})
        return f"1-{len(self.events)}"


def test_create_spark_agent_registers_external_toolset_and_update_plan() -> None:
    agent = create_spark_agent("test")
    assert agent is not None
    tool_names = {td.name for td in SANDBOX_EXTERNAL_TOOLSET.tool_defs}
    assert tool_names == {
        "execute_command",
        "read_file",
        "write_file",
        "edit_file",
        "list_files",
        "grep",
        "find_files",
    }
    assert all(td.kind == "external" for td in SANDBOX_EXTERNAL_TOOLSET.tool_defs)


@pytest.mark.asyncio
async def test_stream_agent_turn_emits_deltas_inline_plan_and_deferred_requests() -> None:
    call_counter = {"n": 0}

    async def stream_fn(
        messages: list[ModelMessage],
        info: AgentInfo,
    ) -> AsyncIterator[str | DeltaToolCalls]:
        call_counter["n"] += 1
        step = call_counter["n"]
        if step == 1:
            yield "Planning the work..."
            yield {
                0: DeltaToolCall(
                    name="update_plan",
                    json_args=(
                        '{"steps": [{"id": 1, "description": "Write script", "status": "executing"}]}'
                    ),
                    tool_call_id="plan-call-1",
                )
            }
        elif step == 2:
            yield "Now creating app.py."
            yield {
                0: DeltaToolCall(
                    name="write_file",
                    json_args='{"path": "app.py", "content": "print(42)\\n"}',
                    tool_call_id="ext-write-1",
                )
            }
        else:
            yield "All done!"

    model = FunctionModel(stream_function=stream_fn)
    agent = create_spark_agent(model)
    pub = RecordingPublisher()
    deps = SparkAgentDeps(
        run_id="run-stream-1",
        chat_id="chat-1",
        workspace_id="ws-1",
        user_id="user-1",
        publisher=pub,
        turn_index=0,
        attempt=2,
    )

    output, history, usage = await stream_agent_turn(
        agent=agent,
        prompt="Create app.py",
        deps=deps,
    )

    assert isinstance(output, DeferredToolRequests)
    assert len(output.calls) == 1
    assert output.calls[0].tool_name == "write_file"
    assert deps.updated_plan is not None
    assert len(deps.updated_plan) == 1
    assert deps.updated_plan[0] == PlanStepDTO(id=1, description="Write script", status="executing")

    event_types = [e["type"] for e in pub.events]
    assert event_types[0] == "assistant.turn_started"
    assert event_types[-1] == "assistant.turn_completed"
    assert "agent.plan" in event_types

    # Verify turn_index and attempt tags on assistant.delta and separator between distinct TextParts
    deltas = [e for e in pub.events if e["type"] == "assistant.delta"]
    assert len(deltas) >= 2
    assert all(d["payload"]["turn_index"] == 0 and d["payload"]["attempt"] == 2 for d in deltas)
    combined_text = "".join(d["payload"]["text"] for d in deltas)
    assert "Planning the work...\n\nNow creating app.py." in combined_text

    plan_events = [e for e in pub.events if e["type"] == "agent.plan"]
    assert plan_events[0]["payload"]["revision"] == 1
    assert plan_events[0]["payload"]["steps"][0]["description"] == "Write script"

    # Resume turn 1 with DeferredToolResults
    deps_turn1 = SparkAgentDeps(
        run_id="run-stream-1",
        chat_id="chat-1",
        workspace_id="ws-1",
        user_id="user-1",
        publisher=pub,
        turn_index=1,
        attempt=1,
    )
    deferred = DeferredToolResults(calls={"ext-write-1": {"output": {"path": "app.py"}, "is_error": False}})
    output2, _, _ = await stream_agent_turn(
        agent=agent,
        prompt=None,
        deps=deps_turn1,
        message_history=history,
        deferred_results=deferred,
    )
    assert output2 == "All done!"
