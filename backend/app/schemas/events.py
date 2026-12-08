"""Canonical SSE Event schemas matching docs/EVENT_STREAMING.md."""

from datetime import datetime, timezone
from typing import Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.api import ApprovalRequiredPayload, PlanStepDTO

SparkEventType = Literal[
    "run.queued",
    "run.started",
    "agent.status",
    "agent.plan",
    "assistant.turn_started",
    "assistant.delta",
    "assistant.turn_completed",
    "tool.started",
    "tool.completed",
    "workspace.artifacts_synced",
    "approval.required",
    "approval.resolved",
    "run.completed",
    "run.failed",
    "run.cancelled",
]


class RunQueuedPayload(BaseModel):
    queued_at: str


class RunStartedPayload(BaseModel):
    started_at: str
    worker_id: str


class AgentStatusPayload(BaseModel):
    status: str
    message: str


class AgentPlanPayload(BaseModel):
    steps: list[PlanStepDTO]
    revision: int


class AssistantTurnStartedPayload(BaseModel):
    turn_index: int
    attempt: int = 1


class AssistantDeltaPayload(BaseModel):
    turn_index: int
    attempt: int = 1
    text: str


class AssistantTurnCompletedPayload(BaseModel):
    turn_index: int
    attempt: int = 1


class ToolStartedPayload(BaseModel):
    tool: str
    summary: str


class ToolCompletedPayload(BaseModel):
    tool: str
    exit_code: Optional[int] = None
    is_error: bool = False


class WorkspaceArtifactsSyncedPayload(BaseModel):
    created: list[str] = Field(default_factory=list)
    modified: list[str] = Field(default_factory=list)
    deleted: list[str] = Field(default_factory=list)
    overflow_count: int = 0


class ApprovalResolvedPayload(BaseModel):
    approval_id: UUID
    decision: Literal["approved", "rejected", "timed_out", "cancelled"]


class RunCompletedPayload(BaseModel):
    summary: str


class RunFailedPayload(BaseModel):
    error: str


class RunCancelledPayload(BaseModel):
    reason: str


EVENT_PAYLOAD_MODELS: dict[str, type[BaseModel]] = {
    "run.queued": RunQueuedPayload,
    "run.started": RunStartedPayload,
    "agent.status": AgentStatusPayload,
    "agent.plan": AgentPlanPayload,
    "assistant.turn_started": AssistantTurnStartedPayload,
    "assistant.delta": AssistantDeltaPayload,
    "assistant.turn_completed": AssistantTurnCompletedPayload,
    "tool.started": ToolStartedPayload,
    "tool.completed": ToolCompletedPayload,
    "workspace.artifacts_synced": WorkspaceArtifactsSyncedPayload,
    "approval.required": ApprovalRequiredPayload,
    "approval.resolved": ApprovalResolvedPayload,
    "run.completed": RunCompletedPayload,
    "run.failed": RunFailedPayload,
    "run.cancelled": RunCancelledPayload,
}


class SparkEvent(BaseModel):
    """Standard JSON envelope transmitted over Redis Streams and SSE."""

    id: str
    run_id: str
    type: SparkEventType
    timestamp: str
    payload: dict[str, Any]

    @classmethod
    def build_payload(cls, event_type: SparkEventType, payload: BaseModel | dict[str, Any]) -> dict[str, Any]:
        """Validate and serialize an event payload against its canonical schema."""
        model_cls = EVENT_PAYLOAD_MODELS[event_type]
        if isinstance(payload, model_cls):
            return payload.model_dump(mode="json")
        if isinstance(payload, BaseModel):
            return model_cls.model_validate(payload.model_dump(mode="json")).model_dump(mode="json")
        return model_cls.model_validate(payload).model_dump(mode="json")

    @classmethod
    def create(
        cls,
        event_id: str,
        run_id: UUID | str,
        event_type: SparkEventType,
        payload: BaseModel | dict[str, Any],
        timestamp: Optional[str] = None,
    ) -> "SparkEvent":
        """Construct a validated SparkEvent envelope."""
        return cls(
            id=event_id,
            run_id=str(run_id),
            type=event_type,
            timestamp=timestamp or datetime.now(timezone.utc).isoformat(),
            payload=cls.build_payload(event_type, payload),
        )
