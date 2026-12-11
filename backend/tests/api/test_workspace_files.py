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


@pytest.mark.asyncio
async def test_read_image_file_returns_base64_via_api(
    db_session_factory,
    redis_clients,
    tmp_path,
) -> None:
    """Verify binary PNG files are served base64-encoded instead of mangled UTF-8 text."""
    import base64

    from app.main import create_app
    from app.sandbox.local_sandbox import LocalSandboxManager
    from app.sandbox.storage import create_workspace_storage

    adapter = create_workspace_storage(local_root=tmp_path)
    redis_cmd, redis_sse = redis_clients
    app = create_app(
        session_factory=db_session_factory,
        redis_cmd=redis_cmd,
        redis_sse=redis_sse,
        workspace_storage=adapter,
        auto_init_db=False,
    )

    png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xd8\xff\x00binary"

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            alice = await register_and_login(client, email="img@example.com")
            chat_resp = await client.post("/api/chats", headers=alice["headers"], json={"title": "Images"})
            assert chat_resp.status_code == 201
            chat_data = chat_resp.json()
            chat_id = chat_data["id"]
            ws_id = chat_data["workspace_id"]

            # Snapshot a real binary PNG into LocalWorkspaceStorage
            mgr = LocalSandboxManager(base_dir=tmp_path / "sbx", storage=adapter.backend_storage)
            sbx = await mgr.provision_or_resume_sandbox(chat_id, ws_id)
            (sbx.workspace_root / "plot.png").write_bytes(png_bytes)
            await mgr.pause_sandbox(chat_id, ws_id, sbx.sandbox_id)

            resp = await client.get(
                f"/api/chats/{chat_id}/files/content",
                params={"path": "plot.png"},
                headers=alice["headers"],
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["encoding"] == "base64"
            assert body["mime_type"] == "image/png"
            assert body["size_bytes"] == len(png_bytes)
            assert base64.b64decode(body["content"]) == png_bytes

            # ASCII-only PDF must still be returned as base64 with application/pdf
            pdf_bytes = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"
            (sbx.workspace_root / "questions.pdf").write_bytes(pdf_bytes)
            await mgr.pause_sandbox(chat_id, ws_id, sbx.sandbox_id)

            pdf_resp = await client.get(
                f"/api/chats/{chat_id}/files/content",
                params={"path": "questions.pdf"},
                headers=alice["headers"],
            )
            assert pdf_resp.status_code == 200, pdf_resp.text
            pdf_body = pdf_resp.json()
            assert pdf_body["encoding"] == "base64"
            assert pdf_body["mime_type"] == "application/pdf"
            assert base64.b64decode(pdf_body["content"]) == pdf_bytes
