"""Redis Streams event publisher and SSE consumer with PostgreSQL fallback."""

import json
import re
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sse_starlette.sse import ServerSentEvent

from app.config import settings
from app.db.session import TERMINAL_RUN_STATUSES, session_scope
from app.models.db import AgentRun
from app.schemas.events import SparkEvent, SparkEventType

REDIS_STREAM_ID_RE = re.compile(r"^\d+-\d+$")
TERMINAL_EVENT_TYPES = frozenset({"run.completed", "run.failed", "run.cancelled"})


def stream_key_for_run(run_id: UUID | str) -> str:
    """Return the canonical Redis Stream key for a run."""
    return f"run:{run_id}:events"


def normalize_last_event_id(last_event_id: Optional[str]) -> str:
    """Validate Last-Event-ID so synthetic fallback IDs never hit Redis XREAD."""
    if not last_event_id:
        return "0"
    cleaned = last_event_id.strip()
    if cleaned in ("0", "0-0"):
        return "0"
    if REDIS_STREAM_ID_RE.match(cleaned):
        return cleaned
    return "0"


def build_pg_fallback_event(
    run_id: UUID | str,
    status: str,
    summary: Optional[str],
    event_id: str = "pg-fallback-0",
) -> SparkEvent:
    """Construct a synthetic terminal SparkEvent from PostgreSQL state."""
    if status == "completed":
        event_type: SparkEventType = "run.completed"
        payload: dict[str, Any] = {"summary": summary or ""}
    elif status == "cancelled":
        event_type = "run.cancelled"
        payload = {"reason": summary or "Cancelled"}
    else:
        event_type = "run.failed"
        payload = {"error": summary or "Run failed"}

    return SparkEvent.create(
        event_id=event_id,
        run_id=run_id,
        event_type=event_type,
        payload=payload,
    )


class RedisStreamPublisher:
    """Publishes validated SparkEvent envelopes to Redis Streams via redis_cmd."""

    def __init__(
        self,
        redis_cmd: Redis,
        maxlen: Optional[int] = None,
        ttl_seconds: Optional[int] = None,
    ) -> None:
        self.redis = redis_cmd
        self.maxlen = maxlen if maxlen is not None else settings.REDIS_STREAM_MAXLEN
        self.ttl_seconds = ttl_seconds if ttl_seconds is not None else settings.REDIS_STREAM_TTL_SECONDS

    async def publish(
        self,
        run_id: UUID | str,
        event_type: SparkEventType,
        payload: BaseModel | dict[str, Any],
        timestamp: Optional[str] = None,
    ) -> str:
        """Validate payload, XADD to run:<run_id>:events, and refresh TTL."""
        validated = SparkEvent.build_payload(event_type, payload)
        ts = timestamp or datetime.now(timezone.utc).isoformat()
        key = stream_key_for_run(run_id)
        entry_id = await self.redis.xadd(
            name=key,
            fields={
                "type": event_type,
                "timestamp": ts,
                "payload": json.dumps(validated),
            },
            maxlen=self.maxlen,
            approximate=True,
        )
        await self.redis.expire(key, self.ttl_seconds)
        return str(entry_id)


async def stream_run_events_generator(
    run_id: UUID,
    request: Request,
    redis_sse: Redis,
    session_factory: async_sessionmaker[AsyncSession],
    initial_status: str,
    initial_summary: Optional[str],
    last_event_id: Optional[str] = None,
    block_ms: Optional[int] = None,
    fallback_idle_cycles: Optional[int] = None,
) -> AsyncGenerator[ServerSentEvent, None]:
    """
    Yield ServerSentEvent frames from Redis Streams via redis_sse with:
    - Last-Event-ID replay
    - Zero long-held DB connections (short-lived PG fallback checks on idle cycles)
    - Synthetic terminal fallback when Redis Stream has expired or never existed
    """
    stream_key = stream_key_for_run(run_id)
    stream_exists = await redis_sse.exists(stream_key)

    if not stream_exists and initial_status in TERMINAL_RUN_STATUSES:
        synthetic = build_pg_fallback_event(run_id, initial_status, initial_summary, "pg-fallback-0")
        yield ServerSentEvent(
            id=synthetic.id,
            event=synthetic.type,
            data=synthetic.model_dump_json(),
        )
        return

    current_last_id = normalize_last_event_id(last_event_id)
    idle_cycles = 0
    xread_block_ms = block_ms if block_ms is not None else settings.SSE_XREAD_BLOCK_MS
    max_idle_cycles = (
        fallback_idle_cycles if fallback_idle_cycles is not None else settings.SSE_PG_FALLBACK_IDLE_CYCLES
    )

    while True:
        if await request.is_disconnected():
            break

        response = await redis_sse.xread(
            streams={stream_key: current_last_id},
            count=100,
            block=xread_block_ms,
        )

        if not response:
            idle_cycles += 1
            if idle_cycles >= max_idle_cycles:
                idle_cycles = 0
                async with session_scope(session_factory) as db:
                    row = (
                        await db.execute(
                            select(AgentRun.status, AgentRun.summary).where(AgentRun.id == run_id)
                        )
                    ).first()
                if row and row.status in TERMINAL_RUN_STATUSES:
                    fallback = build_pg_fallback_event(
                        run_id, row.status, row.summary, "pg-fallback-poll"
                    )
                    yield ServerSentEvent(
                        id=fallback.id,
                        event=fallback.type,
                        data=fallback.model_dump_json(),
                    )
                    return

            yield ServerSentEvent(comment="keepalive")
            continue

        idle_cycles = 0
        for _, messages in response:
            for msg_id, data in messages:
                msg_id_str = msg_id.decode() if isinstance(msg_id, bytes) else str(msg_id)
                current_last_id = msg_id_str

                decoded = {
                    (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
                    for k, v in data.items()
                }
                event_type = decoded.get("type", "agent.status")
                payload_raw = decoded.get("payload", "{}")
                timestamp = decoded.get("timestamp") or datetime.now(timezone.utc).isoformat()

                try:
                    parsed_payload = json.loads(payload_raw)
                except json.JSONDecodeError:
                    parsed_payload = {"raw": payload_raw}

                event_data = {
                    "id": msg_id_str,
                    "run_id": str(run_id),
                    "type": event_type,
                    "timestamp": timestamp,
                    "payload": parsed_payload,
                }

                yield ServerSentEvent(
                    id=msg_id_str,
                    event=event_type,
                    data=json.dumps(event_data),
                )

                if event_type in TERMINAL_EVENT_TYPES:
                    return
