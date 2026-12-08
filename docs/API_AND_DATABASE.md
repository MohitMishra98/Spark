# API Contracts & Database Schema Specification

## 1. Database Architecture (PostgreSQL)

Spark uses **PostgreSQL 16+** as its authoritative relational data store. It maintains user accounts, chats, chat-owned `1:1` workspace definitions, append-only UI conversation messages, overwriteable agent runtime checkpoints (`chat_agent_state`), run metadata (including token/cost telemetry and pending approvals), tool audit logs, and generated artifacts.

> [!IMPORTANT]
> **1:1 Chat-to-Workspace Ownership:** Workspaces do not exist independently of chats, and multiple chats can never share a single workspace. Every chat owns exactly one dedicated workspace (`workspaces.chat_id UNIQUE NOT NULL REFERENCES chats(id) ON DELETE CASCADE`). Deleting a chat transitions the chat/workspace to `deleting`, executes durable cloud cleanup (`ChatTeardownWorkflow`), and deletes the `chats` row as the final step.

### Entity-Relationship Diagram

```mermaid
erDiagram
    USERS ||--o{ CHATS : owns
    CHATS ||--|| WORKSPACES : "owns 1:1 (cascade delete)"
    CHATS ||--o| CHAT_AGENT_STATE : "checkpoints 1:1"
    CHATS ||--o{ MESSAGES : contains
    CHATS ||--o{ AGENT_RUNS : "executes sequentially"
    WORKSPACES ||--o{ ARTIFACTS : stores
    WORKSPACES ||--o{ WORKSPACE_SNAPSHOTS : versions
    AGENT_RUNS ||--o{ TOOL_EXECUTIONS : logs
    AGENT_RUNS ||--o{ ARTIFACTS : produces
    AGENT_RUNS ||--o{ MESSAGES : appends

    USERS {
        uuid id PK
        string email UK
        string hashed_password
        string tier
        timestamp created_at
    }

    CHATS {
        uuid id PK
        uuid user_id FK
        string title
        string status
        timestamp created_at
        timestamp updated_at
    }

    WORKSPACES {
        uuid id PK
        uuid chat_id FK "Unique 1:1"
        string storage_ref
        string sandbox_id
        string status
        timestamp created_at
        timestamp updated_at
    }

    MESSAGES {
        uuid id PK
        uuid chat_id FK
        uuid run_id FK
        int turn_index
        int seq
        string role
        text content
        jsonb metadata
        timestamp created_at
    }

    CHAT_AGENT_STATE {
        uuid chat_id PK "FK Unique 1:1"
        uuid last_run_id FK
        jsonb messages_json
        jsonb deferred_results_json
        string storage_ref
        timestamp updated_at
    }

    AGENT_RUNS {
        uuid id PK
        uuid chat_id FK
        string temporal_workflow_id UK
        string status
        string model_name
        text prompt
        jsonb plan
        jsonb pending_approval
        string history_ref
        int iteration_count
        int prompt_tokens
        int completion_tokens
        numeric estimated_cost_usd
        text summary
        timestamp created_at
        timestamp finished_at
    }

    TOOL_EXECUTIONS {
        uuid id PK
        uuid run_id FK
        int turn_index
        string tool_call_id
        string tool_name
        jsonb input_params
        text output_result
        string log_path
        int exit_code
        string status
        int duration_ms
        timestamp created_at
    }

    ARTIFACTS {
        uuid id PK
        uuid run_id FK
        uuid workspace_id FK
        string file_path
        bigint file_size_bytes
        string mime_type
        string storage_url
        timestamp created_at
        timestamp updated_at
    }

    WORKSPACE_SNAPSHOTS {
        uuid id PK
        uuid workspace_id FK
        int revision_number
        string storage_ref
        timestamp created_at
    }
```

---

## 2. PostgreSQL Relational DDL

```sql
-- Enable UUID extension
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- 1. Users Table
CREATE TABLE users (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    email VARCHAR(255) UNIQUE NOT NULL,
    hashed_password VARCHAR(255) NOT NULL,
    tier VARCHAR(50) NOT NULL DEFAULT 'standard', -- standard, pro, enterprise
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 2. Chats Table (Top-level user entity)
CREATE TABLE chats (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title VARCHAR(255) NOT NULL DEFAULT 'New Chat',
    status VARCHAR(50) NOT NULL DEFAULT 'active', -- active, deleting
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_chats_user_active ON chats(user_id) WHERE status = 'active';

-- 3. Workspaces Table (Strictly 1:1 bound to a single chat)
CREATE TABLE workspaces (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    chat_id UUID UNIQUE NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    storage_ref VARCHAR(512) NOT NULL,            -- S3 prefix (Phase 1) or CSI volume ID (Phase 2)
    sandbox_id VARCHAR(255),                      -- Current active or paused microVM ID
    status VARCHAR(50) NOT NULL DEFAULT 'active', -- active, suspended, deleting
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 4. Messages Table (Strictly append-only UI-visible chat turns; avoids O(N^2) history duplication)
CREATE TABLE messages (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    chat_id UUID NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    run_id UUID,                                  -- Populated when emitted during a run
    turn_index INT,                               -- Turn index within run_id for idempotent retry writes
    seq INT NOT NULL DEFAULT 0,                   -- Sequence within (run_id, turn_index, role)
    role VARCHAR(50) NOT NULL,                    -- user, assistant, system
    content TEXT NOT NULL,
    metadata JSONB DEFAULT '{}'::jsonb,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX idx_messages_chat ON messages(chat_id, created_at);
-- Enables retry-safe idempotent inserts (ON CONFLICT DO UPDATE / DO NOTHING) across Temporal activity attempts
CREATE UNIQUE INDEX uq_messages_run_turn_role_seq
    ON messages(run_id, turn_index, role, seq)
    WHERE run_id IS NOT NULL AND turn_index IS NOT NULL;

-- 5. Agent Runs Table (Authoritative state, telemetry, and cost tracking)
CREATE TABLE agent_runs (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    chat_id UUID NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    temporal_workflow_id VARCHAR(255) UNIQUE NOT NULL,
    status VARCHAR(50) NOT NULL DEFAULT 'queued', -- queued, initializing, executing, waiting_for_approval, completed, failed, cancelled
    model_name VARCHAR(120) NOT NULL,
    prompt TEXT NOT NULL,
    plan JSONB DEFAULT '[]'::jsonb,
    pending_approval JSONB,                       -- Serialized ApprovalRequiredPayload when waiting_for_approval
    history_ref VARCHAR(1024),                    -- Compact pointer (e.g. pg://chat_agent_state/{chat_id} or s3://...)
    iteration_count INT NOT NULL DEFAULT 0,
    prompt_tokens INT NOT NULL DEFAULT 0,
    completion_tokens INT NOT NULL DEFAULT 0,
    estimated_cost_usd NUMERIC(10, 6) NOT NULL DEFAULT 0.0,
    summary TEXT,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMP WITH TIME ZONE
);
CREATE INDEX idx_runs_chat ON agent_runs(chat_id);
CREATE INDEX idx_runs_status ON agent_runs(status);

-- Enforce at most ONE active run per chat (prevents concurrent runs on the chat's 1:1 workspace)
CREATE UNIQUE INDEX idx_one_active_run_per_chat
    ON agent_runs(chat_id)
    WHERE status NOT IN ('completed', 'failed', 'cancelled');

ALTER TABLE messages
    ADD CONSTRAINT fk_messages_run
    FOREIGN KEY (run_id) REFERENCES agent_runs(id) ON DELETE SET NULL;

-- 5b. Chat Agent State Table (Overwriteable 1:1 Pydantic AI ModelMessage + DeferredToolResults checkpoint)
CREATE TABLE chat_agent_state (
    chat_id UUID PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,
    last_run_id UUID REFERENCES agent_runs(id) ON DELETE SET NULL,
    messages_json JSONB NOT NULL DEFAULT '[]'::jsonb,        -- Overwritten per turn with full serialized ModelMessages
    deferred_results_json JSONB NOT NULL DEFAULT '{}'::jsonb, -- Pending DeferredToolResults.calls map (atomically reset to '{}' on save_agent_state)
    storage_ref VARCHAR(1024),                                -- Optional S3 object URI when checkpoint exceeds inline threshold
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);

-- 6. Tool Executions Table (Per-call audit log)
CREATE TABLE tool_executions (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    run_id UUID NOT NULL REFERENCES agent_runs(id) ON DELETE CASCADE,
    turn_index INT NOT NULL,
    tool_call_id VARCHAR(255) NOT NULL,
    tool_name VARCHAR(100) NOT NULL,
    input_params JSONB NOT NULL,
    output_result TEXT,                           -- Truncated excerpt; full logs in /workspace/.spark/logs/ or S3
    log_path VARCHAR(1024),
    exit_code INT,
    status VARCHAR(50) NOT NULL,                  -- success, error, timed_out, rejected, cancelled
    duration_ms INT NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_tool_call_identity UNIQUE (run_id, turn_index, tool_call_id)
);
CREATE INDEX idx_tool_executions_run ON tool_executions(run_id);

-- 7. Artifacts Table (Upserted on create/modify and deleted on removal per workspace file path)
CREATE TABLE artifacts (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    run_id UUID REFERENCES agent_runs(id) ON DELETE SET NULL,
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    file_path VARCHAR(1024) NOT NULL,
    file_size_bytes BIGINT NOT NULL,
    mime_type VARCHAR(100),
    storage_url VARCHAR(1024),
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_artifacts_workspace_path UNIQUE (workspace_id, file_path)
);
CREATE INDEX idx_artifacts_workspace ON artifacts(workspace_id);

-- 8. Workspace Snapshots Table
CREATE TABLE workspace_snapshots (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    revision_number INT NOT NULL,
    storage_ref VARCHAR(1024) NOT NULL,
    created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
);
```

---

## 3. FastAPI REST & Streaming API Endpoints

> [!CAUTION]
> **Mandatory Tenant Authorization (IDOR Prevention):** Every endpoint below—including **all** `/api/chats/{chat_id}*` and `/api/runs/{run_id}*` routes—must authenticate the caller and verify ownership in PostgreSQL (`chats.user_id == current_user.id`, joined via `agent_runs.chat_id` for run routes). Unauthorized or cross-tenant requests return `404 Not Found` or `403 Forbidden`.

### Run Management

#### 1. Initiate Agent Run
- **Route:** `POST /api/chats/{chat_id}/runs`
- **Status:** `202 Accepted` (`409 Conflict` if an active run is already in progress for this chat; `404 Not Found` if missing/unauthorized/`deleting`; `503 Service Unavailable` if Temporal dispatch fails)
- **Description:**
  1. Acquires a row-level lock (`SELECT ... FROM chats WHERE id = :chat_id AND user_id = :user_id FOR UPDATE`) inside a DB transaction and verifies `chat.status == 'active'` (preventing races with concurrent `DELETE /api/chats/{chat_id}`).
  2. Resolves the chat's bound `1:1` workspace and model tier config (`settings.get_model_for_tier(user.tier, req.model_tier)`).
  3. Inserts `agent_runs` (`status='queued'`) and appends the user prompt to `messages`, then commits (`idx_one_active_run_per_chat` atomically rejects concurrent runs with `409 Conflict`).
  4. **Synchronously publishes `run.queued`** (using `app.state.redis_cmd`) **before** calling `start_workflow(...)`—guaranteeing `run.queued` always precedes any worker-emitted `agent.status (initializing)` event in the Redis Stream.
  5. **Wraps Temporal `start_workflow(...)` in `try/except`:** if workflow initiation fails, immediately marks `agent_runs.status = 'failed'`, `finished_at = NOW()`, publishes `run.failed` to Redis, and returns `503 Service Unavailable` (never leaving the chat locked in `queued`).

**Request Body:**
```json
{
  "prompt": "Analyze sales_data.csv, clean missing rows, and output summary statistics."
}
```

**Response Body:**
```json
{
  "run_id": "c71a39f0-d5a2-4a0e-953e-56e6d5bf2a80",
  "chat_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "temporal_workflow_id": "workflow_c71a39f0-d5a2-4a0e-953e-56e6d5bf2a80",
  "status": "queued",
  "model_name": "anthropic:claude-sonnet-4-5",
  "stream_url": "/api/runs/c71a39f0-d5a2-4a0e-953e-56e6d5bf2a80/events",
  "created_at": "2026-11-16T10:00:00Z"
}
```

---

#### 2. Get Run Status, Plan & Cost Telemetry
- **Route:** `GET /api/runs/{run_id}`
- **AuthZ:** Requires `agent_runs.chat_id -> chats.user_id == current_user.id`.
- **Description:** Reads authoritative state from PostgreSQL (synchronized continuously by workflow activities), returning current status, dynamic plan milestones, pending HITL approval details (if `waiting_for_approval`), token usage, estimated cost, and final summary.

**Response Body:**
```json
{
  "run_id": "c71a39f0-d5a2-4a0e-953e-56e6d5bf2a80",
  "chat_id": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
  "status": "executing",
  "model_name": "anthropic:claude-sonnet-4-5",
  "prompt": "Analyze sales_data.csv...",
  "plan": [
    { "id": 1, "description": "Inspect sales_data.csv structure", "status": "completed" },
    { "id": 2, "description": "Write cleaning script clean.py", "status": "executing" },
    { "id": 3, "description": "Execute script and generate report", "status": "pending" }
  ],
  "pending_approval": null,
  "iteration_count": 4,
  "prompt_tokens": 12450,
  "completion_tokens": 1820,
  "estimated_cost_usd": 0.06465,
  "summary": null,
  "created_at": "2026-11-16T10:00:00Z",
  "finished_at": null
}
```

---

#### 3. Real-Time Event Stream (SSE)
- **Route:** `GET /api/runs/{run_id}/events`
- **AuthZ:** Requires `agent_runs.chat_id -> chats.user_id == current_user.id`.
- **Headers:** `Last-Event-ID: <optional_stream_id>`
- **Response Content-Type:** `text/event-stream`
- **Description:** Validates ownership using a short-lived DB session (closed before opening the stream), then streams real-time events from the dedicated blocking `app.state.redis_sse` pool (`XREAD`). Periodically checks PostgreSQL (~30s on idle polls) with short-lived sessions and terminates cleanly upon `run.completed`, `run.failed`, or `run.cancelled`.

---

#### 4. Human-in-the-Loop Input / Approval
- **Route:** `POST /api/runs/{run_id}/input`
- **AuthZ:** Requires `agent_runs.chat_id -> chats.user_id == current_user.id`.
- **Status:** `200 OK`
- **Description:** Delivers a Temporal signal to approve/reject a pending tool call (matching `approval_id`) or inject live user guidance into the running agent loop.

**Request Body:**
```json
{
  "action": "approve",
  "approval_id": "7f92b3a1-6c30-4c9d-9f4e-2e5d4b18c102",
  "message": "Approved. Proceed with cleanup."
}
```

---

#### 5. Cancel Run
- **Route:** `POST /api/runs/{run_id}/cancel`
- **AuthZ:** Requires `agent_runs.chat_id -> chats.user_id == current_user.id`.
- **Status:** `200 OK`
- **Description:** Sends the `cancel_run` signal to `AgentWorkflow`, which immediately cancels `self._active_task` (`asyncio.Task.cancel()`), propagating cancellation to any running sandbox activity (`WAIT_CANCELLATION_COMPLETED`), killing the running sandbox process, reconciling unresolved tool calls in `chat_agent_state`, persisting `status='cancelled'` to PostgreSQL, and publishing `run.cancelled`.

---

### Chat & Bound Workspace Endpoints

Workspaces are managed exclusively through their parent chat (`1:1`). There are no standalone `/api/workspaces` endpoints.

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/chats` | List all active chats (`status = 'active'`) owned by the authenticated user. |
| `POST` | `/api/chats` | Create a new chat and automatically register its dedicated `1:1` workspace (`storage_ref`). |
| `GET` | `/api/chats/{chat_id}` | Get chat metadata, append-only message history, active run status, and bound workspace status. |
| `DELETE` | `/api/chats/{chat_id}` | Acquires `SELECT ... FOR UPDATE` on `chats`, marks `chats.status = 'deleting'` & `workspaces.status = 'deleting'`, and dispatches durable `ChatTeardownWorkflow` (which signals `cancel_run` and waits 15–30s before falling back to `terminate()`, re-reads authoritative `sandbox_id`/`storage_ref` from PostgreSQL, tears down cloud resources, and runs final `DELETE FROM chats`). |
| `GET` | `/api/chats/{chat_id}/files` | Retrieve hierarchical file tree of `/workspace`. When the sandbox is suspended/terminated, reads directly from `WorkspaceStorage` snapshots without cold-booting a microVM. Enforces path canonicalization. |
| `GET` | `/api/chats/{chat_id}/files/content` | Read file text for Monaco editor (`?path=main.py`). Enforces strict `realpath` verification inside `/workspace`; reads from snapshot when suspended. |
| `PUT` | `/api/chats/{chat_id}/files/content` | Save direct user edits to `/workspace`. **Returns `409 Conflict` if an active run is executing**, enforces `realpath` verification, and avoids paused VM divergence: writes to live VM + snapshots if `WarmReady`, or updates S3 snapshot and invalidates/discards paused VM (`sandbox_id = NULL`) if `suspended`. |
| `GET` | `/api/runs/{run_id}/artifacts` | List all files tracked in `artifacts` for a specific run (with tenant ownership check). |

> [!IMPORTANT]
> **Direct Command Execution Prohibited:** The API exposes **no endpoints for direct shell execution, terminal input, or interactive PTY sessions**. Users cannot execute commands directly via the API or UI. All commands inside `/workspace` are executed exclusively by the Pydantic AI agent within isolated Temporal activities.

---

## 4. Shared Pydantic DTO & Event Schemas (`spark/models/`)

All API handlers, Temporal workflows, Redis publishers, and SSE formatters share a single canonical set of Pydantic V2 models to eliminate schema drift:

```python
"""
spark/models/api_schemas.py
Shared Pydantic V2 DTOs and Event Payloads across FastAPI, Temporal, and Redis.
"""

from datetime import datetime
from decimal import Decimal
from typing import List, Literal, Optional
from uuid import UUID
from pydantic import BaseModel, Field


class ApprovalRequiredPayload(BaseModel):
    """Canonical payload emitted for 'approval.required' SSE events and stored in agent_runs."""
    approval_id: UUID
    step_id: Optional[int] = None
    tool: str
    command: str
    reason: str


class PlanStepDTO(BaseModel):
    id: int
    description: str
    status: Literal["pending", "executing", "completed", "failed"]


class CreateChatRequest(BaseModel):
    title: Optional[str] = Field(default="New Chat", max_length=255)


class ChatResponse(BaseModel):
    id: UUID
    title: str
    workspace_id: UUID
    workspace_status: str
    active_run_id: Optional[UUID] = None
    created_at: datetime
    updated_at: datetime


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
    plan: List[PlanStepDTO]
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
```
