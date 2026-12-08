"""Spark Phase 1 Pydantic AI agent core package."""

from app.agent.approval_policy import requires_human_approval
from app.agent.compaction import (
    build_deterministic_recap,
    compact_message_history,
    deserialize_messages,
    estimate_history_tokens,
    find_unresolved_tool_calls,
    reconcile_dangling_tool_calls,
    serialize_messages,
)
from app.agent.dependencies import EventPublisher, PlanStepDTO, SparkAgentDeps
from app.agent.pricing import estimate_cost_usd
from app.agent.pydantic_agent import (
    SANDBOX_EXTERNAL_TOOLSET,
    SYSTEM_PROMPT,
    create_spark_agent,
    stream_agent_turn,
    update_plan,
)
from app.agent.runner import Phase1AgentExecutor, create_phase1_executor

__all__ = [
    "EventPublisher",
    "Phase1AgentExecutor",
    "PlanStepDTO",
    "SANDBOX_EXTERNAL_TOOLSET",
    "SYSTEM_PROMPT",
    "SparkAgentDeps",
    "build_deterministic_recap",
    "compact_message_history",
    "create_phase1_executor",
    "create_spark_agent",
    "deserialize_messages",
    "estimate_cost_usd",
    "estimate_history_tokens",
    "find_unresolved_tool_calls",
    "reconcile_dangling_tool_calls",
    "requires_human_approval",
    "serialize_messages",
    "stream_agent_turn",
    "update_plan",
]
