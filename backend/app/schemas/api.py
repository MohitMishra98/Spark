"""Shared Pydantic V2 REST API DTOs matching docs/API_AND_DATABASE.md."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ApprovalRequiredPayload(BaseModel):
    """Canonical payload emitted for 'approval.required' SSE events and stored in agent_runs."""

    approval_id: UUID
    step_id: Optional[int] = None
    tool: str
    command: str
    reason: str


class PlanStepDTO(BaseModel):
    """Single task milestone step in agent.plan and RunStatusResponse."""

    id: int
    description: str
    status: Literal["pending", "executing", "completed", "failed"]


# --- Auth DTOs ---


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=6, max_length=255)
    tier: Literal["standard", "pro", "enterprise"] = "standard"


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=255)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=1)


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    tier: str
    created_at: datetime


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: UserResponse


# --- Chat & Message DTOs ---


class CreateChatRequest(BaseModel):
    title: Optional[str] = Field(default="New Chat", max_length=255)


class MessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    chat_id: UUID
    run_id: Optional[UUID] = None
    turn_index: Optional[int] = None
    seq: int = 0
    role: Literal["user", "assistant", "system"]
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class ChatResponse(BaseModel):
    id: UUID
    title: str
    status: str = "active"
    workspace_id: UUID
    workspace_status: str
    active_run_id: Optional[UUID] = None
    created_at: datetime
    updated_at: datetime


class ChatDetailResponse(ChatResponse):
    messages: list[MessageResponse] = Field(default_factory=list)


class ChatDeleteResponse(BaseModel):
    id: UUID
    status: str


# --- Run DTOs ---


class CreateRunRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=10000)
    model_tier: Optional[Literal["default", "reasoning", "fast"]] = "default"


class RunResponse(BaseModel):
    run_id: UUID
    chat_id: UUID
    temporal_workflow_id: str
    status: str
    model_name: str
    stream_url: str
    created_at: datetime


class RunStatusResponse(BaseModel):
    run_id: UUID
    chat_id: UUID
    status: str
    model_name: str
    prompt: str
    plan: list[PlanStepDTO] = Field(default_factory=list)
    pending_approval: Optional[ApprovalRequiredPayload] = None
    iteration_count: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    estimated_cost_usd: Decimal = Decimal("0.0")
    summary: Optional[str] = None
    created_at: datetime
    finished_at: Optional[datetime] = None


class UserInputRequest(BaseModel):
    action: Literal["approve", "reject", "message"]
    approval_id: Optional[UUID] = None
    message: Optional[str] = None


class UserInputResponse(BaseModel):
    run_id: UUID
    status: str
    accepted: bool = True


class CancelRunResponse(BaseModel):
    run_id: UUID
    status: str


# --- Workspace, File & Artifact DTOs ---


class WorkspaceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    chat_id: UUID
    status: str
    storage_ref: str
    sandbox_id: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class FileNodeDTO(BaseModel):
    name: str
    path: str
    type: Literal["file", "directory"]
    size_bytes: Optional[int] = None
    mime_type: Optional[str] = None
    children: list["FileNodeDTO"] = Field(default_factory=list)


class FileTreeResponse(BaseModel):
    chat_id: UUID
    workspace_id: UUID
    workspace_status: str
    files: list[FileNodeDTO] = Field(default_factory=list)


class FileContentResponse(BaseModel):
    chat_id: UUID
    workspace_id: UUID
    path: str
    content: str
    encoding: Literal["utf-8", "base64"] = "utf-8"
    size_bytes: int
    mime_type: Optional[str] = None


class UpdateFileContentRequest(BaseModel):
    content: str


class ArtifactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    run_id: Optional[UUID] = None
    workspace_id: UUID
    file_path: str
    file_size_bytes: int
    mime_type: Optional[str] = None
    storage_url: Optional[str] = None
    created_at: datetime
    updated_at: datetime
