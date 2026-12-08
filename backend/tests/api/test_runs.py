"""Tests for run creation, synchronous run.queued ordering, 503 recovery, HITL input, cancellation, and artifacts."""

import asyncio
import json
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import ASGITransport

from app.redis.streams import RedisStreamPublisher, stream_key_for_run
from app.schemas.api import ApprovalRequiredPayload, PlanStepDTO
from app.schemas.sandbox import ArtifactDelta
from app.services.run_persistence import RunPersistenceService
from app.services.runner import RunExecutionContext, RunInputSignal
from tests.api.conftest import register_and_login


@pytest.mark.asyncio
async def test_run_queued_emitted_synchronously_before_runner_starts(
    make_test_app,
    redis_clients,
) -> None:
    """Verify run.queued is already in Redis Stream when runner.start_run is invoked."""
    redis_cmd, _ = redis_clients
    events_seen_at_start: list[str] = []

    class RecordingRunner:
        async def start_run(self, ctx: RunExecutionContext) -> None:
            entries = await redis_cmd.xrange(stream_key_for_run(ctx.run_id))
            for _, fields in entries:
                events_seen_at_start.append(fields["type"])

        async def cancel_run(self, run_id: UUID, reason: str = "Cancelled by user") -> bool:
            return False

        async def submit_input(self, run_id: UUID, signal: RunInputSignal) -> bool:
            return False

        async def teardown_chat(self, *args, **kwargs) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    app = make_test_app(agent_runner=RecordingRunner())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            user = await register_and_login(client, email="order@example.com")
            chat = (await client.post("/api/chats", json={}, headers=user["headers"])).json()

            resp = await client.post(
                f"/api/chats/{chat['id']}/runs",
                json={"prompt": "Hello world"},
                headers=user["headers"],
            )
            assert resp.status_code == 202
            assert events_seen_at_start == ["run.queued"]


@pytest.mark.asyncio
async def test_503_partial_failure_recovery_unlocks_chat(
    make_test_app,
    redis_clients,
) -> None:
    """Verify 503 when runner.start_run fails marks run failed, emits run.failed, and unlocks chat."""
    redis_cmd, _ = redis_clients
    should_fail = True

    class FlakyRunner:
        async def start_run(self, ctx: RunExecutionContext) -> None:
            if should_fail:
                raise RuntimeError("Temporal/worker unavailable")

        async def cancel_run(self, run_id: UUID, reason: str = "Cancelled by user") -> bool:
            return False

        async def submit_input(self, run_id: UUID, signal: RunInputSignal) -> bool:
            return False

        async def teardown_chat(self, *args, **kwargs) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    app = make_test_app(agent_runner=FlakyRunner())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            user = await register_and_login(client, email="flaky@example.com")
            chat = (await client.post("/api/chats", json={}, headers=user["headers"])).json()

            fail_resp = await client.post(
                f"/api/chats/{chat['id']}/runs",
                json={"prompt": "First attempt"},
                headers=user["headers"],
            )
            assert fail_resp.status_code == 503

            # Inspect chat detail to find the failed run_id
            detail = (await client.get(f"/api/chats/{chat['id']}", headers=user["headers"])).json()
            assert detail["active_run_id"] is None
            failed_run_id = detail["messages"][0]["run_id"]

            run_status = (await client.get(f"/api/runs/{failed_run_id}", headers=user["headers"])).json()
            assert run_status["status"] == "failed"
            assert run_status["finished_at"] is not None

            # Redis stream must have run.queued followed by run.failed
            entries = await redis_cmd.xrange(stream_key_for_run(failed_run_id))
            assert [f["type"] for _, f in entries] == ["run.queued", "run.failed"]

            # Subsequent run succeeds once runner recovers (chat not stuck in queued!)
            should_fail = False
            ok_resp = await client.post(
                f"/api/chats/{chat['id']}/runs",
                json={"prompt": "Retry attempt"},
                headers=user["headers"],
            )
            assert ok_resp.status_code == 202


@pytest.mark.asyncio
async def test_hitl_approval_telemetry_artifacts_and_concurrent_409(make_test_app) -> None:
    """Verify concurrent 409 lock, HITL approval delivery, run status telemetry, and artifacts."""
    approval_id = uuid4()
    waiting_event = asyncio.Event()

    class HitlExecutor:
        async def execute_run(
            self,
            ctx: RunExecutionContext,
            input_queue: asyncio.Queue[RunInputSignal],
            persistence: RunPersistenceService,
            publisher: RedisStreamPublisher,
        ) -> None:
            await persistence.update_run_plan(
                ctx.run_id,
                [PlanStepDTO(id=1, description="Run migration", status="executing")],
            )
            pending = ApprovalRequiredPayload(
                approval_id=approval_id,
                step_id=1,
                tool="execute_command",
                command="rm -rf tmp/",
                reason="Destructive command",
            )
            await persistence.mark_run_status(
                ctx.run_id,
                "waiting_for_approval",
                pending_approval=pending.model_dump(mode="json"),
            )
            await publisher.publish(ctx.run_id, "approval.required", pending)
            waiting_event.set()

            signal = await input_queue.get()
            await persistence.mark_run_status(ctx.run_id, "executing", pending_approval=None)
            await publisher.publish(
                ctx.run_id,
                "approval.resolved",
                {
                    "approval_id": str(approval_id),
                    "decision": "approved" if signal.action == "approve" else "rejected",
                },
            )
            await persistence.sync_artifacts(
                ctx.workspace_id,
                ctx.run_id,
                [ArtifactDelta(path="report.md", action="created", size_bytes=42, mime_type="text/markdown")],
            )
            await persistence.update_run_telemetry(
                ctx.run_id,
                iteration_count=3,
                prompt_tokens=200,
                completion_tokens=80,
                estimated_cost_usd=Decimal("0.004200"),
            )
            await persistence.mark_run_status(ctx.run_id, "completed", summary="Approved and finished")
            await publisher.publish(ctx.run_id, "run.completed", {"summary": "Approved and finished"})

    app = make_test_app(run_executor=HitlExecutor())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            alice = await register_and_login(client, email="hitl@example.com")
            bob = await register_and_login(client, email="bob-hitl@example.com")
            chat = (await client.post("/api/chats", json={}, headers=alice["headers"])).json()

            run_resp = await client.post(
                f"/api/chats/{chat['id']}/runs",
                json={"prompt": "Clean up"},
                headers=alice["headers"],
            )
            assert run_resp.status_code == 202
            run_id = run_resp.json()["run_id"]
            await asyncio.wait_for(waiting_event.wait(), timeout=2.0)

            # Concurrent run on same chat -> 409 Conflict
            dup_run = await client.post(
                f"/api/chats/{chat['id']}/runs",
                json={"prompt": "Concurrent"},
                headers=alice["headers"],
            )
            assert dup_run.status_code == 409

            # Bob cannot view or send input to Alice's run
            assert (await client.get(f"/api/runs/{run_id}", headers=bob["headers"])).status_code == 404
            assert (
                await client.post(
                    f"/api/runs/{run_id}/input",
                    json={"action": "approve"},
                    headers=bob["headers"],
                )
            ).status_code == 404

            # Mismatched approval_id -> 400
            bad_input = await client.post(
                f"/api/runs/{run_id}/input",
                json={"action": "approve", "approval_id": str(uuid4())},
                headers=alice["headers"],
            )
            assert bad_input.status_code == 400

            # Correct approval_id -> 200 and run completes
            ok_input = await client.post(
                f"/api/runs/{run_id}/input",
                json={"action": "approve", "approval_id": str(approval_id)},
                headers=alice["headers"],
            )
            assert ok_input.status_code == 200
            assert ok_input.json()["accepted"] is True

            await asyncio.sleep(0.05)
            status_resp = (await client.get(f"/api/runs/{run_id}", headers=alice["headers"])).json()
            assert status_resp["status"] == "completed"
            assert status_resp["iteration_count"] == 3
            assert status_resp["prompt_tokens"] == 200
            assert Decimal(str(status_resp["estimated_cost_usd"])) == Decimal("0.004200")
            assert status_resp["plan"][0]["description"] == "Run migration"

            artifacts = (
                await client.get(f"/api/runs/{run_id}/artifacts", headers=alice["headers"])
            ).json()
            assert len(artifacts) == 1
            assert artifacts[0]["file_path"] == "report.md"


@pytest.mark.asyncio
async def test_cancel_running_task(make_test_app, redis_clients) -> None:
    """Verify POST /api/runs/{id}/cancel cancels the asyncio.Task and emits run.cancelled."""
    redis_cmd, _ = redis_clients
    running_event = asyncio.Event()

    class LongRunningExecutor:
        async def execute_run(
            self,
            ctx: RunExecutionContext,
            input_queue: asyncio.Queue[RunInputSignal],
            persistence: RunPersistenceService,
            publisher: RedisStreamPublisher,
        ) -> None:
            await persistence.mark_run_status(ctx.run_id, "executing")
            running_event.set()
            await asyncio.sleep(60)

    app = make_test_app(run_executor=LongRunningExecutor())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            user = await register_and_login(client, email="cancel@example.com")
            chat = (await client.post("/api/chats", json={}, headers=user["headers"])).json()
            run_id = (
                await client.post(
                    f"/api/chats/{chat['id']}/runs",
                    json={"prompt": "Long task"},
                    headers=user["headers"],
                )
            ).json()["run_id"]

            await asyncio.wait_for(running_event.wait(), timeout=2.0)

            cancel_resp = await client.post(
                f"/api/runs/{run_id}/cancel", headers=user["headers"]
            )
            assert cancel_resp.status_code == 200
            assert cancel_resp.json()["status"] == "cancelled"

            status_resp = (await client.get(f"/api/runs/{run_id}", headers=user["headers"])).json()
            assert status_resp["status"] == "cancelled"

            entries = await redis_cmd.xrange(stream_key_for_run(run_id))
            types = [f["type"] for _, f in entries]
            assert types == ["run.queued", "run.cancelled"]
