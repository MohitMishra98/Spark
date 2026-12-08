# Real-Time Event Streaming: Redis Streams & SSE Protocol

## 1. Overview & Architectural Motivation

In the Spark architecture, the user's browser observes high-level agent progress: structured task plans, concise tool execution milestones, batched file artifact updates, HITL approval prompts, status transitions, and retry-safe streaming responses.

However, the agent's execution is **completely decoupled** from the browser's HTTP connection:
- A run may last several minutes or hours.
- A user may close the laptop, switch networks, or experience intermittent disconnects.
- The worker running the agent has zero knowledge of whether the user is currently online.

To satisfy these requirements, Spark implements a **two-stage event streaming pipeline**:

```
┌──────────────────┐     Stream 1 (Internal)    ┌───────────────────┐       Stream 2 (HTTP)      ┌─────────────────┐
│ FastAPI / Worker │ ─────────────────────────► │   Redis Streams   │ ─────────────────────────► │  React Browser  │
│ (redis_cmd pool) │    XADD run:123:events     │ (Append-Only Log) │  FastAPI SSE (redis_sse)   │ (fetch SSE)     │
└──────────────────┘                            └───────────────────┘   Last-Event-ID + PG Fallb.└─────────────────┘
```

---

## 2. Why Redis Streams (Not Redis Pub/Sub)

| Architectural Metric | Redis Pub/Sub | Redis Streams |
| :--- | :--- | :--- |
| **Persistence** | None (Transient). Lost if no subscriber is active. | Persistent append-only log with configurable TTL / maxlen. |
| **Disconnection Tolerance** | Zero. Events emitted while browser is offline are gone forever. | **Total.** Missed events are replayed from the exact disconnect timestamp. |
| **Message Ordering** | Best-effort, unindexed. | Strict chronological IDs (`<unix_ms>-<sequence>`). |
| **Reconnection Replay** | Requires querying PostgreSQL manually for every event. | Native `XREAD` starting strictly after client's `Last-Event-ID`. |

---

## 3. Redis Stream Key Topology & Noise Control

### Stream Naming Convention
For every agent run, a dedicated user-facing Redis Stream is created:
```
run:<run_id>:events
```

### Stream Retention & Zero Raw Log / Install Flooding
1. **No `tool.output` on User SSE Stream:** Raw stdout/stderr chunks are never published to `run:<run_id>:events`. Full command logs live in `/workspace/.spark/logs/` and truncated excerpts in PostgreSQL `tool_executions`.
2. **Batched Artifact Sync (`workspace.artifacts_synced`):** Package installs (`npm install`, `uv venv`) ignore `DEFAULT_IGNORED_DIRS` (`node_modules`, `.venv`, `.git`, etc.) and emit a single batched `workspace.artifacts_synced` event (tracking `created`, `modified`, and `deleted` paths, capped at 50 paths + `overflow_count`) rather than flooding Redis with thousands of individual events.
3. **Retention:** `MAXLEN ~ 5000` with `EXPIRE 86400` (24 hours), backed by PostgreSQL fallback once expired.

```bash
# Publish event with timestamp, auto-trimming, and 24-hour TTL
XADD run:run_9f4c3a1e:events MAXLEN ~ 5000 * type "assistant.delta" timestamp "2026-12-08T07:30:00Z" payload '{"turn_index": 0, "attempt": 1, "text": "Hello"}'
EXPIRE run:run_9f4c3a1e:events 86400
```

---

## 4. Canonical Event Schema

Every event published to Redis and transmitted over SSE follows a standard JSON envelope:

```typescript
export interface SparkEvent<T = unknown> {
  id: string;           // Redis Stream ID, e.g. "1731751200000-0"
  run_id: string;       // Unique agent run identifier
  type: SparkEventType; // Strongly typed event discriminator
  timestamp: string;    // ISO-8601 UTC timestamp
  payload: T;           // Strongly typed event payload
}
```

### Event Catalog

| Event Type | Description | Payload Schema |
| :--- | :--- | :--- |
| `run.queued` | Published **synchronously by FastAPI** on `POST /api/chats/{id}/runs` **before** calling `start_workflow(...)` so it always precedes worker `agent.status (initializing)`. | `{ queued_at: string }` |
| `run.started` | Worker picked up workflow and started. | `{ started_at: string, worker_id: string }` |
| `agent.status` | High-level status update for UI banners. | `{ status: string, message: string }` |
| `agent.plan` | Generated or dynamically revised task milestones. | `{ steps: PlanStepDTO[], revision: number }` |
| `assistant.turn_started` | Marks the start (or retry) of an assistant turn block. | `{ turn_index: number, attempt: number }` |
| `assistant.delta` | Incremental LLM markdown token chunk scoped to turn & attempt. | `{ turn_index: number, attempt: number, text: string }` |
| `assistant.turn_completed` | Marks completion of an assistant turn block. | `{ turn_index: number, attempt: number }` |
| `tool.started` | Concise start notice. | `{ tool: string, summary: string }` |
| `tool.completed` | Concise completion notice (`exit_code` is `null` for non-shell tools). | `{ tool: string, exit_code: number \| null, is_error: boolean }` |
| `workspace.artifacts_synced` | Single batched workspace file update (capped at 50 paths). | `{ created: string[], modified: string[], deleted: string[], overflow_count: number }` |
| `approval.required` | Paused waiting for user consent (`ApprovalRequiredPayload`). | `{ approval_id: string, step_id: number \| null, tool: string, command: string, reason: string }` |
| `approval.resolved` | Clears pending approval modal across live & replayed sessions. | `{ approval_id: string, decision: "approved" \| "rejected" \| "timed_out" \| "cancelled" }` |
| `run.completed` | Terminal event: run finished successfully. | `{ summary: string }` |
| `run.failed` | Terminal event: run terminated with error. | `{ error: string }` |
| `run.cancelled` | Terminal event: run cancelled by user, timeout, or teardown. | `{ reason: string }` |

---

## 5. FastAPI SSE Implementation (Dedicated Pools & Short-Lived DB Sessions)

FastAPI separates Redis into **two isolated pools** inside `lifespan`:
- **`app.state.redis_cmd` (`max_connections=100`):** Reserved strictly for fast non-blocking `XADD`, idempotency checks, and short reads.
- **`app.state.redis_sse` (`max_connections=2000`):** Dedicated exclusively to blocking `XREAD(..., block=5000)` SSE connections so hundreds of open browser tabs never starve `POST /api/chats/{id}/runs`.

Additionally, `stream_run_events` **never** holds a `Depends(get_db)` session across the lifetime of the SSE stream: it opens a short-lived DB session only for the initial ownership check (closed before returning `EventSourceResponse`) and opens a brief session inside the generator at most once every ~30 seconds (6 idle `XREAD` cycles) as a fallback check.

```python
"""
spark/core/lifespan.py & spark/api/routes/events.py
Isolated Redis pools (command vs blocking SSE), short-lived DB checks,
complete SparkEvent envelopes (with timestamp), and rich PostgreSQL fallbacks.
"""

import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncGenerator
from uuid import UUID
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from redis.asyncio import ConnectionPool, Redis
from sse_starlette.sse import EventSourceResponse, ServerSentEvent
from spark.api.deps import get_current_user, get_sse_redis
from spark.core.config import settings
from spark.db.session import async_session_factory
from spark.models.db import User

router = APIRouter(prefix="/api/runs", tags=["Events"])


@asynccontextmanager
async def lifespan(app):
    cmd_pool = ConnectionPool.from_url(settings.REDIS_URL, max_connections=100, decode_responses=True)
    sse_pool = ConnectionPool.from_url(settings.REDIS_URL, max_connections=2000, decode_responses=True)
    app.state.redis_cmd = Redis(connection_pool=cmd_pool)
    app.state.redis_sse = Redis(connection_pool=sse_pool)
    try:
        yield
    finally:
        await app.state.redis_cmd.aclose()
        await app.state.redis_sse.aclose()
        await cmd_pool.disconnect()
        await sse_pool.disconnect()


def _build_pg_fallback_event(run_id: UUID, status: str, summary: str | None, event_id: str) -> dict:
    terminal_type = f"run.{status}"
    payload = (
        {"summary": summary or ""}
        if status == "completed"
        else {"reason": summary or "Cancelled"}
        if status == "cancelled"
        else {"error": summary or "Run failed"}
    )
    return {
        "id": event_id,
        "run_id": str(run_id),
        "type": terminal_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "payload": payload,
    }


@router.get("/{run_id}/events")
async def stream_run_events(
    run_id: UUID,
    request: Request,
    last_event_id: str = Header(default="0", alias="Last-Event-ID"),
    current_user: User = Depends(get_current_user),
    redis_sse: Redis = Depends(get_sse_redis),
) -> EventSourceResponse:
    """
    Authorized SSE endpoint:
    - Uses short-lived DB session (closed before EventSourceResponse returns).
    - Uses dedicated redis_sse pool isolated from fast redis_cmd operations.
    - Emits complete SparkEvent JSON including timestamp.
    """
    async with async_session_factory() as db:
        run_record = await db.get_run_for_user(run_id=run_id, user_id=current_user.id)

    if run_record is None:
        raise HTTPException(status_code=404, detail="Run not found.")

    stream_key = f"run:{run_id}:events"
    stream_exists = await redis_sse.exists(stream_key)
    initial_status = run_record.status
    initial_summary = run_record.summary

    async def event_generator() -> AsyncGenerator[ServerSentEvent, None]:
        if not stream_exists and initial_status in ("completed", "failed", "cancelled"):
            synthetic = _build_pg_fallback_event(run_id, initial_status, initial_summary, "pg-fallback-0")
            yield ServerSentEvent(id="pg-fallback-0", event=synthetic["type"], data=json.dumps(synthetic))
            return

        current_last_id = last_event_id if last_event_id else "0"
        idle_cycles = 0

        while True:
            if await request.is_disconnected():
                break

            response = await redis_sse.xread(
                streams={stream_key: current_last_id},
                count=100,
                block=5000,
            )

            if not response:
                idle_cycles += 1
                # Check PostgreSQL only every ~30s (6 idle cycles) with an immediate close
                if idle_cycles >= 6:
                    idle_cycles = 0
                    async with async_session_factory() as db:
                        latest = await db.get_run_status(run_id=run_id)
                    if latest and latest.status in ("completed", "failed", "cancelled"):
                        fallback = _build_pg_fallback_event(
                            run_id, latest.status, latest.summary, "pg-fallback-poll"
                        )
                        yield ServerSentEvent(
                            id="pg-fallback-poll",
                            event=fallback["type"],
                            data=json.dumps(fallback),
                        )
                        return

                yield ServerSentEvent(comment="keepalive")
                continue

            idle_cycles = 0
            for _, messages in response:
                for msg_id, data in messages:
                    current_last_id = msg_id
                    event_type = data.get("type", "message")
                    payload_raw = data.get("payload", "{}")
                    timestamp = data.get("timestamp") or datetime.now(timezone.utc).isoformat()

                    event_data = {
                        "id": msg_id,
                        "run_id": str(run_id),
                        "type": event_type,
                        "timestamp": timestamp,
                        "payload": json.loads(payload_raw),
                    }

                    yield ServerSentEvent(
                        id=msg_id,
                        event=event_type,
                        data=json.dumps(event_data),
                    )

                    if event_type in ("run.completed", "run.failed", "run.cancelled"):
                        return

    return EventSourceResponse(
        event_generator(),
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
```

---

## 6. Disconnection & Replay Protocol

```mermaid
sequenceDiagram
    autonumber
    actor Browser as React Frontend
    participant FastAPI as FastAPI (redis_cmd / redis_sse)
    participant PG as PostgreSQL
    participant Redis as Redis Streams

    Note over Browser,Redis: Synchronous Run Creation & Initial Stream
    Browser->>FastAPI: POST /api/chats/{chat_id}/runs
    FastAPI->>PG: SELECT ... FOR UPDATE + INSERT agent_runs (queued)
    FastAPI->>Redis: XADD run:123:events {type: "run.queued"} (before start_workflow)
    Note over FastAPI: StartWorkflow(AgentWorkflow) [on failure: mark failed + XADD run.failed]
    FastAPI-->>Browser: 202 Accepted { run_id: "123" }

    Browser->>FastAPI: GET /api/runs/123/events (Last-Event-ID: 0)
    FastAPI->>PG: Short-lived AuthZ check (closes immediately)
    FastAPI->>Redis: Blocking XREAD on redis_sse pool
    Redis-->>FastAPI: run.queued, agent.plan, assistant.delta...
    FastAPI-->>Browser: SSE frames with timestamp & id

    Note over Browser: Browser closed / WiFi drops
    Note over Redis: Worker emits approval.required -> approval.resolved -> assistant.delta

    Note over Browser,Redis: Reconnection Session (10 minutes later)
    Browser->>FastAPI: GET /api/runs/123/events (Last-Event-ID: 1003)
    FastAPI->>Redis: XREAD STREAMS run:123:events 1003
    Redis-->>FastAPI: Replay missed events including approval.resolved
    FastAPI-->>Browser: Replay stream resumes seamlessly
```

---

## 7. Transparent Sandboxing: Zero Terminal Exposure

- **Zero Terminal in UI:** Users never see or interact with a terminal. All shell operations occur transparently inside the isolated sandbox.
- **High-Signal UI Streaming:** The frontend renders dynamic task plan milestones (`agent.plan`), retry-safe per-turn markdown responses (`assistant.turn_started`, `assistant.delta`, `assistant.turn_completed`), batched artifact updates (`workspace.artifacts_synced`), and HITL approval dialogs (`approval.required` / `approval.resolved`).
- **Offloaded Command Telemetry:** Full command stdout/stderr lives in `/workspace/.spark/logs/` and truncated audit excerpts in PostgreSQL (`tool_executions`).
