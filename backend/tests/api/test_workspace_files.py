"""Tests for workspace file tree, path canonicalization, active-run 409 lock, and paused-VM invalidation."""

import asyncio
from uuid import UUID

import httpx
import pytest
from httpx import ASGITransport

from app.db.session import session_scope
from app.models.db import Workspace
from app.redis.streams import RedisStreamPublisher
from app.services.run_persistence import RunPersistenceService
from app.services.runner import RunExecutionContext, RunInputSignal
from app.services.workspace_files import canonicalize_workspace_path
from tests.api.conftest import register_and_login


def test_canonicalize_workspace_path_blocks_traversal() -> None:
    """Verify path canonicalization accepts valid paths and rejects traversal/escapes."""
    assert canonicalize_workspace_path("src/main.py") == "src/main.py"
    assert canonicalize_workspace_path("/workspace/src/main.py") == "src/main.py"
    assert canonicalize_workspace_path(".", allow_root=True) == "."

    for bad in ("../../etc/passwd", "/etc/passwd", "src/../../outside.txt", "a\x00b.txt"):
        with pytest.raises(PermissionError):
            canonicalize_workspace_path(bad)


@pytest.mark.asyncio
async def test_workspace_files_and_active_run_edit_lock_409(
    make_test_app,
    db_session_factory,
    workspace_storage,
) -> None:
    """Verify file GET/PUT, path traversal 403, 409 lock during active run, and suspended VM invalidation."""
    started_event = asyncio.Event()
    release_event = asyncio.Event()

    class BlockingExecutor:
        async def execute_run(
            self,
            ctx: RunExecutionContext,
            input_queue: asyncio.Queue[RunInputSignal],
            persistence: RunPersistenceService,
            publisher: RedisStreamPublisher,
        ) -> None:
            await persistence.mark_run_status(ctx.run_id, "executing")
            started_event.set()
            await release_event.wait()
            await persistence.mark_run_status(ctx.run_id, "completed", summary="done")
            await publisher.publish(ctx.run_id, "run.completed", {"summary": "done"})

    app = make_test_app(run_executor=BlockingExecutor())
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            alice = await register_and_login(client, email="files@example.com")
            chat = (
                await client.post("/api/chats", json={"title": "Editor"}, headers=alice["headers"])
            ).json()
            chat_id = chat["id"]
            workspace_id = UUID(chat["workspace_id"])

            # Seed initial file
            workspace_storage.seed_file(workspace_id, "src/main.py", "print('hello')\n")

            # List tree
            tree_resp = await client.get(f"/api/chats/{chat_id}/files", headers=alice["headers"])
            assert tree_resp.status_code == 200
            files = tree_resp.json()["files"]
            assert files[0]["name"] == "src"
            assert files[0]["type"] == "directory"
            assert files[0]["children"][0]["path"] == "src/main.py"

            # Read file
            read_resp = await client.get(
                f"/api/chats/{chat_id}/files/content",
                params={"path": "src/main.py"},
                headers=alice["headers"],
            )
            assert read_resp.status_code == 200
            assert read_resp.json()["content"] == "print('hello')\n"

            # Path traversal blocked with 403
            trav_resp = await client.get(
                f"/api/chats/{chat_id}/files/content",
                params={"path": "../../etc/passwd"},
                headers=alice["headers"],
            )
            assert trav_resp.status_code == 403

            # Start an active run -> PUT /files/content must return 409 Conflict
            run_resp = await client.post(
                f"/api/chats/{chat_id}/runs",
                json={"prompt": "Edit code"},
                headers=alice["headers"],
            )
            assert run_resp.status_code == 202
            await asyncio.wait_for(started_event.wait(), timeout=2.0)

            locked_put = await client.put(
                f"/api/chats/{chat_id}/files/content",
                params={"path": "src/main.py"},
                json={"content": "print('blocked')\n"},
                headers=alice["headers"],
            )
            assert locked_put.status_code == 409

            # Let run finish, then PUT succeeds
            release_event.set()
            await asyncio.sleep(0.05)

            # Simulate suspended workspace with paused VM sandbox_id
            async with session_scope(db_session_factory) as db:
                ws = await db.get(Workspace, workspace_id)
                assert ws is not None
                ws.status = "suspended"
                ws.sandbox_id = "e2b-paused-123"
                await db.commit()

            put_resp = await client.put(
                f"/api/chats/{chat_id}/files/content",
                params={"path": "src/main.py"},
                json={"content": "print('updated')\n"},
                headers=alice["headers"],
            )
            assert put_resp.status_code == 200
            assert put_resp.json()["content"] == "print('updated')\n"

            # Verify paused VM sandbox_id was invalidated
            async with session_scope(db_session_factory) as db:
                ws = await db.get(Workspace, workspace_id)
                assert ws is not None
                assert ws.sandbox_id is None
