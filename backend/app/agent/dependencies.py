"""
Per-turn runtime dependencies injected into Pydantic AI via RunContext[SparkAgentDeps].
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Protocol
from uuid import UUID

try:
    from app.schemas.api import PlanStepDTO  # type: ignore[import-not-found]
except ImportError:
    from typing import Literal
    from pydantic import BaseModel

    class PlanStepDTO(BaseModel):  # type: ignore[no-redef]
        id: int
        description: str
        status: Literal["pending", "executing", "completed", "failed"]


class EventPublisher(Protocol):
    """Minimal async publisher interface satisfied by RedisStreamPublisher and test fakes."""

    async def publish(
        self,
        run_id: UUID | str,
        event_type: Any,
        payload: Any,
        timestamp: Optional[str] = None,
    ) -> Any:
        ...


@dataclass
class SparkAgentDeps:
    """Per-turn runtime dependencies injected into Pydantic AI."""

    run_id: str
    chat_id: str
    workspace_id: str
    user_id: str
    publisher: EventPublisher
    turn_index: int = 0
    attempt: int = 1
    max_tokens_budget: int = 128000
    updated_plan: Optional[list[PlanStepDTO]] = None
    plan_revision: int = 0
    plan_emitted_in_turn: bool = False
