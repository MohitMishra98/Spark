"""Tests for context window compaction and dangling tool-call reconciliation."""

from __future__ import annotations

import pytest
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from app.agent.compaction import (
    compact_message_history,
    deserialize_messages,
    estimate_history_tokens,
    find_unresolved_tool_calls,
    reconcile_dangling_tool_calls,
    serialize_messages,
)


def test_reconcile_dangling_tool_calls_and_roundtrip() -> None:
    history = [
        ModelRequest(parts=[UserPromptPart(content="Run tests")]),
        ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name="execute_command",
                    args={"command": "pytest"},
                    tool_call_id="tc-1",
                ),
                ToolCallPart(
                    tool_name="read_file",
                    args={"path": "app.py"},
                    tool_call_id="tc-2",
                ),
            ]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name="execute_command",
                    content={"exit_code": 0},
                    tool_call_id="tc-1",
                )
            ]
        ),
    ]

    unresolved = find_unresolved_tool_calls(history)
    assert [c.tool_call_id for c in unresolved] == ["tc-2"]

    reconciled = reconcile_dangling_tool_calls(history, reason="Cancelled by user.")
    assert find_unresolved_tool_calls(reconciled) == []
    assert len(reconciled) == 4
    last_part = reconciled[-1].parts[0]
    assert isinstance(last_part, ToolReturnPart)
    assert last_part.tool_call_id == "tc-2"
    assert last_part.content["status"] == "cancelled"

    # Calling reconcile again is a no-op
    assert len(reconcile_dangling_tool_calls(reconciled)) == 4

    # Serialization roundtrip
    raw = serialize_messages(reconciled)
    restored = deserialize_messages(raw)
    assert len(restored) == 4
    assert find_unresolved_tool_calls(restored) == []


@pytest.mark.asyncio
async def test_compact_message_history_skips_under_budget_and_preserves_tool_pairs() -> None:
    small = [
        ModelRequest(parts=[UserPromptPart(content="hello")]),
        ModelResponse(parts=[TextPart(content="hi there")]),
    ]
    unchanged = await compact_message_history(small, max_tokens_budget=128000)
    assert len(unchanged) == 2

    # Build a large history exceeding 70% of a tight budget (e.g. 500 tokens)
    large_history = [ModelRequest(parts=[UserPromptPart(content="Initial goal: build API")])]
    for i in range(6):
        large_history.append(
            ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="read_file",
                        args={"path": f"file_{i}.py"},
                        tool_call_id=f"tc-{i}",
                    )
                ]
            )
        )
        large_history.append(
            ModelRequest(
                parts=[
                    ToolReturnPart(
                        tool_name="read_file",
                        content="x" * 600,
                        tool_call_id=f"tc-{i}",
                    )
                ]
            )
        )
    large_history.append(ModelResponse(parts=[TextPart(content="Final step ready.")]))

    tokens_before = estimate_history_tokens(large_history)
    assert tokens_before > 350

    compacted = await compact_message_history(
        large_history,
        max_tokens_budget=500,
        trigger_ratio=0.70,
        keep_recent_messages=3,
    )
    assert len(compacted) < len(large_history)
    assert isinstance(compacted[0], ModelRequest)
    assert "[Context Compaction Summary]" in str(compacted[0].parts[0].content)
    # Must never orphan a ToolReturnPart without its preceding ToolCallPart
    assert find_unresolved_tool_calls(compacted) == []
    first_recent = compacted[1]
    assert not any(isinstance(p, ToolReturnPart) for p in first_recent.parts)
