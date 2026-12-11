"""Tests for isolated Redis pools, SSE streaming, Last-Event-ID replay, and PG fallback."""

import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport

from app.db.session import session_scope
from app.models.db import AgentRun, Chat, User, Workspace
from app.redis.pools import create_redis_pools
from app.redis.streams import (
    RedisStreamPublisher,
    normalize_last_event_id,
    stream_run_events_generator,
)
from app.services.auth import create_token, hash_password
from app.services.run_persistence import RunPersistenceService
from app.services.runner import RunExecutionContext, RunInputSignal
from tests.api.conftest import register_and_login


def _parse_sse_frames(raw_text: str) -> list[dict]:
    """Parse WHATWG SSE text stream into list of parsed event dicts."""
    frames: list[dict] = []
    normalized = raw_text.replace("\r\n", "\n")
    for block in normalized.split("\n\n"):
        if not block.strip() or block.lstrip().startswith(":"):
            continue
        data_lines: list[str] = []
        event_id = ""
        event_name = ""
        for line in block.split("\n"):
            if line.startswith("data:"):
                val = line[5:]
                data_lines.append(val[1:] if val.startswith(" ") else val)
            elif line.startswith("id:"):
                val = line[3:]
                event_id = (val[1:] if val.startswith(" ") else val).strip()
            elif line.startswith("event:"):
                val = line[6:]
                event_name = (val[1:] if val.startswith(" ") else val).strip()
        if data_lines:
            parsed = json.loads("\n".join(data_lines))
            frames.append({"id": event_id, "event": event_name, "data": parsed})
    return frames


def test_isolated_redis_pools_and_last_event_id_normalization() -> None:
    """Verify redis_cmd and redis_sse use distinct pools and synthetic IDs normalize to '0'."""
    pools = create_redis_pools("redis://localhost:6379/0")
    assert pools.redis_cmd is not pools.redis_sse
    assert pools.cmd_pool is not pools.sse_pool
    assert pools.cmd_pool.max_connections == 100
    assert pools.sse_pool.max_connections == 2000

    assert normalize_last_event_id(None) == "0"
    assert normalize_last_event_id("pg-fallback-0") == "0"
    assert normalize_last_event_id("1731751200000-0") == "1731751200000-0"


@pytest.mark.asyncio
async def test_sse_stream_and_last_event_id_replay(make_test_app) -> None:
    """Verify full SparkEvent SSE stream and exact Last-Event-ID replay."""

    class StreamingExecutor:
        async def execute_run(
            self,
            ctx: RunExecutionContext,
            input_queue: asyncio.Queue[RunInputSignal],
            persistence: RunPersistenceService,
            publisher: RedisStreamPublisher,
        ) -> None:
            await persistence.mark_run_status(ctx.run_id, "executing")
            await publisher.publish(
                ctx.run_id, "agent.status", {"status": "executing", "message": "Working..."}
            )
            await publisher.publish(
                ctx.run_id,
                "agent.plan",
                {
                    "steps": [{"id": 1, "description": "Inspect data", "status": "completed"}],
                    "revision": 1,
                },
            )
            await publisher.publish(
                ctx.run_id, "assistant.turn_started", {"turn_index": 0, "attempt": 1}
            )
            await publisher.publish(
                ctx.run_id, "assistant.delta", {"turn_index": 0, "attempt": 1, "text": "Hello!"}
            )
            await publisher.publish(
                ctx.run_id, "assistant.turn_completed", {"turn_index": 0, "attempt": 1}
            )
            await publisher.publish(
                ctx.run_id, "tool.started", {"tool": "read_file", "summary": "Reading main.py"}
            )
            await publisher.publish(
                ctx.run_id,
                "tool.completed",
                {"tool": "read_file", "exit_code": None, "is_error": False},
            )
            await publisher.publish(
                ctx.run_id,
                "workspace.artifacts_synced",
                {"created": ["out.txt"], "modified": [], "deleted": [], "overflow_count": 0},
            )
            await persistence.mark_run_status(ctx.run_id, "completed", summary="All done")
            await publisher.publish(ctx.run_id, "run.completed", {"summary": "All done"})

    app = make_test_app(run_executor=StreamingExecutor())
    async with app.router.lifespan_context(app):
        assert app.state.redis_cmd is not app.state.redis_sse
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            alice = await register_and_login(client, email="sse@example.com")
            bob = await register_and_login(client, email="bob-sse@example.com")
            chat = (await client.post("/api/chats", json={}, headers=alice["headers"])).json()

            run_resp = await client.post(
                f"/api/chats/{chat['id']}/runs",
                json={"prompt": "Stream events"},
                headers=alice["headers"],
            )
            run_id = run_resp.json()["run_id"]
            await asyncio.sleep(0.05)

            # Bob cannot stream Alice's run
            bob_sse = await client.get(f"/api/runs/{run_id}/events", headers=bob["headers"])
            assert bob_sse.status_code == 404

            # Alice streams from beginning
            sse_resp = await client.get(f"/api/runs/{run_id}/events", headers=alice["headers"])
            assert sse_resp.status_code == 200
            frames = _parse_sse_frames(sse_resp.text)
            types = [f["data"]["type"] for f in frames]
            assert types == [
                "run.queued",
                "agent.status",
                "agent.plan",
                "assistant.turn_started",
                "assistant.delta",
                "assistant.turn_completed",
                "tool.started",
                "tool.completed",
                "workspace.artifacts_synced",
                "run.completed",
            ]
            for f in frames:
                assert f["data"]["run_id"] == run_id
                assert f["data"]["timestamp"]

            # Replay strictly AFTER assistant.delta (index 4)
            resume_id = frames[4]["id"]
            replay_resp = await client.get(
                f"/api/runs/{run_id}/events",
                headers={**alice["headers"], "Last-Event-ID": resume_id},
            )
            assert replay_resp.status_code == 200
            replayed_frames = _parse_sse_frames(replay_resp.text)
            assert [f["data"]["type"] for f in replayed_frames] == [
                "assistant.turn_completed",
                "tool.started",
                "tool.completed",
                "workspace.artifacts_synced",
                "run.completed",
            ]


@pytest.mark.asyncio
async def test_sse_pg_fallback_when_stream_missing(
    make_test_app,
    db_session_factory,
) -> None:
    """Verify SSE returns synthetic pg-fallback-0 terminal event if Redis stream is absent."""
    user_id = uuid4()
    chat_id = uuid4()
    ws_id = uuid4()
    run_id = uuid4()

    async with session_scope(db_session_factory) as db:
        db.add(User(id=user_id, email="pgfb@example.com", hashed_password=hash_password("pw123456")))
        db.add(Chat(id=chat_id, user_id=user_id, title="PG Fallback"))
        db.add(Workspace(id=ws_id, chat_id=chat_id, storage_ref=f"workspaces/{ws_id}"))
        db.add(
            AgentRun(
                id=run_id,
                chat_id=chat_id,
                temporal_workflow_id=f"wf_{run_id}",
                status="completed",
                model_name="anthropic:claude-sonnet-4-5",
                prompt="Old run",
                summary="Expired stream summary",
            )
        )
        await db.commit()

    token = create_token(user_id, token_type="access")
    app = make_test_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get(
                f"/api/runs/{run_id}/events",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200
            frames = _parse_sse_frames(resp.text)
            assert len(frames) == 1
            assert frames[0]["id"] == "pg-fallback-0"
            assert frames[0]["data"]["type"] == "run.completed"
            assert frames[0]["data"]["payload"] == {"summary": "Expired stream summary"}


@pytest.mark.asyncio
async def test_sse_pg_fallback_during_idle_xread_cycles(
    db_session_factory,
    redis_clients,
) -> None:
    """Verify periodic PG fallback check during idle XREAD cycles terminates cleanly."""
    redis_cmd, redis_sse = redis_clients
    user_id = uuid4()
    chat_id = uuid4()
    ws_id = uuid4()
    run_id = uuid4()

    async with session_scope(db_session_factory) as db:
        db.add(User(id=user_id, email="idle@example.com", hashed_password=hash_password("pw123456")))
        db.add(Chat(id=chat_id, user_id=user_id, title="Idle Poll"))
        db.add(Workspace(id=ws_id, chat_id=chat_id, storage_ref=f"workspaces/{ws_id}"))
        db.add(
            AgentRun(
                id=run_id,
                chat_id=chat_id,
                temporal_workflow_id=f"wf_{run_id}",
                status="completed",
                model_name="anthropic:claude-sonnet-4-5",
                prompt="Idle check",
                summary="Completed in DB",
            )
        )
        await db.commit()

    publisher = RedisStreamPublisher(redis_cmd)
    await publisher.publish(run_id, "run.queued", {"queued_at": "2026-12-08T00:00:00Z"})

    class FakeRequest:
        async def is_disconnected(self) -> bool:
            return False

    events = []
    async for sse in stream_run_events_generator(
        run_id=run_id,
        request=FakeRequest(),  # type: ignore[arg-type]
        redis_sse=redis_sse,
        session_factory=db_session_factory,
        initial_status="executing",
        initial_summary=None,
        last_event_id="0",
        block_ms=10,
        fallback_idle_cycles=2,
    ):
        if sse.data:
            events.append((sse.id, json.loads(sse.data)))

    assert len(events) == 2
    assert events[0][1]["type"] == "run.queued"
    assert events[1][0] == "pg-fallback-poll"
    assert events[1][1]["type"] == "run.completed"
    assert events[1][1]["payload"] == {"summary": "Completed in DB"}


@pytest.mark.asyncio
async def test_development_mode_uses_fakeredis_pools() -> None:
    """Verify development mode resolves to isolated fakeredis pools sharing a FakeServer."""
    import fakeredis

    from app.redis.pools import create_configured_redis_pools

    pools = await create_configured_redis_pools(
        redis_url="redis://localhost:6379/0",
        environment="development",
        use_fakeredis=None,
    )
    try:
        assert isinstance(pools.redis_cmd, fakeredis.FakeAsyncRedis)
        assert isinstance(pools.redis_sse, fakeredis.FakeAsyncRedis)
        assert pools.redis_cmd is not pools.redis_sse

        entry_id = await pools.redis_cmd.xadd("run:dev-test:events", {"type": "run.queued"})
        read_res = await pools.redis_sse.xread({"run:dev-test:events": "0-0"})
        assert len(read_res) == 1
        assert read_res[0][1][0][0] == entry_id
    finally:
        await pools.close()


@pytest.mark.asyncio
async def test_create_run_marks_failed_and_returns_503_on_publish_error(
    make_test_app,
    monkeypatch,
) -> None:
    """Verify initial run.queued publish failure returns 503 and does not leave a stuck queued row."""
    app = make_test_app()
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            auth = await register_and_login(ac, email="pubfail@example.com")
            chat_resp = await ac.post(
                "/api/chats",
                headers=auth["headers"],
                json={"title": "Publish Fail Chat"},
            )
            assert chat_resp.status_code == 201
            chat_id = chat_resp.json()["id"]

            async def _boom(*args, **kwargs):
                raise ConnectionError("redis unreachable")

            with monkeypatch.context() as mp:
                mp.setattr(RedisStreamPublisher, "publish", _boom)
                run_resp = await ac.post(
                    f"/api/chats/{chat_id}/runs",
                    headers=auth["headers"],
                    json={"prompt": "trigger publish failure"},
                )
                assert run_resp.status_code == 503

            retry_resp = await ac.post(
                f"/api/chats/{chat_id}/runs",
                headers=auth["headers"],
                json={"prompt": "succeeds now"},
            )
            assert retry_resp.status_code == 202
