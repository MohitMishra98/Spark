"""
Context window compaction, history serialization, and dangling tool-call reconciliation.

Ensures:
1. History exceeding 70% of max_tokens_budget is compacted into a structured
   summary while preserving recent verbatim turns and never splitting a
   ModelResponse(ToolCallPart) from its paired ModelRequest(ToolReturnPart).
2. Mid-loop cancellations or timeouts never leave unresolved ToolCallParts in
   chat_agent_state; reconcile_dangling_tool_calls() appends synthetic
   ToolReturnParts so subsequent runs remain LLM-protocol valid.
"""

from __future__ import annotations

import json
from typing import Any, Awaitable, Callable, Sequence

from pydantic_ai.messages import (
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

DEFAULT_COMPACTION_TRIGGER_RATIO = 0.70


def serialize_messages(messages: Sequence[ModelMessage]) -> list[dict[str, Any]]:
    """Serialize Pydantic AI ModelMessage sequence into JSON-compatible dicts."""
    return ModelMessagesTypeAdapter.dump_python(list(messages), mode="json")


def deserialize_messages(raw_messages: Sequence[dict[str, Any]] | None) -> list[ModelMessage]:
    """Deserialize JSON message dicts back into Pydantic AI ModelMessage instances."""
    if not raw_messages:
        return []
    return list(ModelMessagesTypeAdapter.validate_python(list(raw_messages)))


def _part_text_length(part: Any) -> int:
    if hasattr(part, "content"):
        content = getattr(part, "content")
        if isinstance(content, str):
            return len(content)
        try:
            return len(json.dumps(content, default=str))
        except Exception:
            return len(str(content))
    if hasattr(part, "args"):
        try:
            return len(json.dumps(getattr(part, "args"), default=str)) + len(
                str(getattr(part, "tool_name", ""))
            )
        except Exception:
            return len(str(getattr(part, "args")))
    return len(str(part))


def estimate_history_tokens(messages: Sequence[ModelMessage]) -> int:
    """
    Estimate token usage for a ModelMessage sequence (~4 chars per token + framing).
    """
    if not messages:
        return 0
    total_chars = 0
    for msg in messages:
        total_chars += 16  # per-message framing overhead
        for part in getattr(msg, "parts", ()):
            total_chars += _part_text_length(part)
    return max(1, total_chars // 4)


def find_unresolved_tool_calls(messages: Sequence[ModelMessage]) -> list[ToolCallPart]:
    """
    Return all ToolCallParts in messages that do not have a matching ToolReturnPart.
    """
    ordered_calls: list[ToolCallPart] = []
    returned_ids: set[str] = set()
    for msg in messages:
        for part in getattr(msg, "parts", ()):
            if isinstance(part, ToolCallPart):
                ordered_calls.append(part)
            elif isinstance(part, ToolReturnPart):
                returned_ids.add(part.tool_call_id)
    return [call for call in ordered_calls if call.tool_call_id not in returned_ids]


def reconcile_dangling_tool_calls(
    messages: Sequence[ModelMessage],
    reason: str = "Cancelled before execution.",
) -> list[ModelMessage]:
    """
    Ensure every ToolCallPart in message history has a matching ToolReturnPart.

    If mid-loop cancellation or timeout left dangling ToolCallParts, appends a
    synthetic ModelRequest containing ToolReturnParts so the LLM never rejects
    subsequent turns with a 400 validation error.
    """
    result = list(messages)
    unresolved = find_unresolved_tool_calls(result)
    if not unresolved:
        return result

    synthetic_returns = [
        ToolReturnPart(
            tool_name=call.tool_name,
            content={"status": "cancelled", "reason": reason},
            tool_call_id=call.tool_call_id,
        )
        for call in unresolved
    ]
    result.append(ModelRequest(parts=synthetic_returns))
    return result


def _has_tool_return_parts(msg: ModelMessage) -> bool:
    return isinstance(msg, ModelRequest) and any(
        isinstance(part, ToolReturnPart) for part in msg.parts
    )


def _has_tool_call_parts(msg: ModelMessage) -> bool:
    return isinstance(msg, ModelResponse) and any(
        isinstance(part, ToolCallPart) for part in msg.parts
    )


def _choose_safe_split_index(
    messages: Sequence[ModelMessage],
    keep_recent_messages: int,
) -> int:
    """
    Choose a split index `idx` separating `older = messages[:idx]` and
    `recent = messages[idx:]` without splitting a ToolCallPart response
    from its following ToolReturnPart request.
    """
    n = len(messages)
    if n <= keep_recent_messages:
        return 0
    idx = max(1, n - keep_recent_messages)
    # Move idx earlier if messages[idx] starts with ToolReturnPart (orphan return)
    # or if messages[idx - 1] is a ToolCallPart response whose return is in messages[idx].
    while idx > 0 and (
        _has_tool_return_parts(messages[idx]) or _has_tool_call_parts(messages[idx - 1])
    ):
        idx -= 1
    return idx


def build_deterministic_recap(older_messages: Sequence[ModelMessage]) -> str:
    """Summarize older conversation turns and tool calls into a compact structured recap."""
    lines: list[str] = [
        "[Context Compaction Summary]",
        f"Compacted {len(older_messages)} earlier messages to stay within token budget.",
    ]
    user_goals: list[str] = []
    tool_actions: list[str] = []
    assistant_notes: list[str] = []

    for msg in older_messages:
        for part in getattr(msg, "parts", ()):
            if isinstance(part, UserPromptPart):
                text = str(part.content).strip().replace("\n", " ")
                if text:
                    user_goals.append(text[:200])
            elif isinstance(part, ToolCallPart):
                args_str = str(part.args)
                if len(args_str) > 120:
                    args_str = args_str[:120] + "..."
                tool_actions.append(f"- {part.tool_name}({args_str})")
            elif isinstance(part, ToolReturnPart):
                content_str = str(part.content)
                if "is_error=True" in content_str or "'is_error': True" in content_str:
                    tool_actions.append(f"  -> error in {part.tool_name}: {content_str[:160]}")
            elif isinstance(part, TextPart):
                text = part.content.strip().replace("\n", " ")
                if text:
                    assistant_notes.append(text[:200])

    if user_goals:
        lines.append("Earlier user instructions:")
        for goal in user_goals[:5]:
            lines.append(f"- {goal}")
    if tool_actions:
        lines.append("Earlier tool actions:")
        for action in tool_actions[:15]:
            lines.append(action)
        if len(tool_actions) > 15:
            lines.append(f"... ({len(tool_actions) - 15} more tool calls)")
    if assistant_notes:
        lines.append("Earlier assistant progress:")
        for note in assistant_notes[-3:]:
            lines.append(f"- {note}")

    return "\n".join(lines)


async def compact_message_history(
    messages: Sequence[ModelMessage],
    *,
    max_tokens_budget: int = 128000,
    trigger_ratio: float = DEFAULT_COMPACTION_TRIGGER_RATIO,
    keep_recent_messages: int = 6,
    summarizer: Callable[[str], Awaitable[str]] | None = None,
) -> list[ModelMessage]:
    """
    Compact message history when estimated tokens exceed trigger_ratio * max_tokens_budget.

    Preserves recent verbatim turns cleanly without breaking ToolCallPart/ToolReturnPart
    pairing, and summarizes older turns into a single structured ModelRequest recap.
    """
    msg_list = list(messages)
    if len(msg_list) <= keep_recent_messages:
        return msg_list

    threshold = int(max_tokens_budget * trigger_ratio)
    if estimate_history_tokens(msg_list) <= threshold:
        return msg_list

    split_idx = _choose_safe_split_index(msg_list, keep_recent_messages=keep_recent_messages)
    if split_idx <= 0:
        return msg_list

    older = msg_list[:split_idx]
    recent = msg_list[split_idx:]
    recap_text = build_deterministic_recap(older)
    if summarizer is not None:
        recap_text = await summarizer(recap_text)

    summary_message = ModelRequest(parts=[UserPromptPart(content=recap_text)])
    return [summary_message, *recent]
