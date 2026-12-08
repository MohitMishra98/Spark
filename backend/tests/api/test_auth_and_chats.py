"""Tests for authentication, chat/workspace 1:1 lifecycle, and strict tenant AuthZ."""

import asyncio

import pytest

from app.db.session import session_scope
from app.models.db import Chat
from tests.api.conftest import register_and_login


@pytest.mark.asyncio
async def test_auth_register_login_refresh_and_me(client) -> None:
    """Verify full JWT registration, duplicate guard, login, refresh, and /me."""
    user_info = await register_and_login(client, email="AuthUser@Example.com", password="password123")
    assert user_info["user"]["email"] == "authuser@example.com"

    # Duplicate email -> 409
    dup = await client.post(
        "/api/auth/register",
        json={"email": "authuser@example.com", "password": "password123"},
    )
    assert dup.status_code == 409

    # Wrong password -> 401
    bad_login = await client.post(
        "/api/auth/login",
        json={"email": "authuser@example.com", "password": "wrong"},
    )
    assert bad_login.status_code == 401

    # Valid login
    login_resp = await client.post(
        "/api/auth/login",
        json={"email": "authuser@example.com", "password": "password123"},
    )
    assert login_resp.status_code == 200
    tokens = login_resp.json()

    # /me with access token
    me_resp = await client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert me_resp.status_code == 200
    assert me_resp.json()["email"] == "authuser@example.com"

    # Refresh token -> access token fails refresh endpoint, refresh token succeeds
    bad_refresh = await client.post(
        "/api/auth/refresh",
        json={"refresh_token": tokens["access_token"]},
    )
    assert bad_refresh.status_code == 401

    good_refresh = await client.post(
        "/api/auth/refresh",
        json={"refresh_token": tokens["refresh_token"]},
    )
    assert good_refresh.status_code == 200
    assert good_refresh.json()["access_token"]

    # Unauthenticated /api/chats -> 401
    unauth = await client.get("/api/chats")
    assert unauth.status_code == 401


@pytest.mark.asyncio
async def test_chat_lifecycle_and_tenant_isolation(client, db_session_factory) -> None:
    """Verify 1:1 chat/workspace creation, cross-tenant IDOR prevention, and Lock & Mark deletion."""
    alice = await register_and_login(client, email="alice@example.com")
    bob = await register_and_login(client, email="bob@example.com")

    # Alice creates a chat
    create_resp = await client.post(
        "/api/chats",
        json={"title": "Sales Analysis"},
        headers=alice["headers"],
    )
    assert create_resp.status_code == 201
    chat = create_resp.json()
    chat_id = chat["id"]
    workspace_id = chat["workspace_id"]
    assert chat["title"] == "Sales Analysis"
    assert chat["workspace_status"] == "active"

    # Alice sees it; Bob does not
    alice_list = await client.get("/api/chats", headers=alice["headers"])
    assert len(alice_list.json()) == 1
    bob_list = await client.get("/api/chats", headers=bob["headers"])
    assert bob_list.json() == []

    # Bob cannot access Alice's chat, files, workspace, or create runs on it
    assert (await client.get(f"/api/chats/{chat_id}", headers=bob["headers"])).status_code == 404
    assert (await client.get(f"/api/chats/{chat_id}/files", headers=bob["headers"])).status_code == 404
    assert (
        await client.get(f"/api/chats/{chat_id}/files/content?path=a.py", headers=bob["headers"])
    ).status_code == 404
    assert (
        await client.put(
            f"/api/chats/{chat_id}/files/content?path=a.py",
            json={"content": "x = 1"},
            headers=bob["headers"],
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/api/chats/{chat_id}/runs",
            json={"prompt": "steal"},
            headers=bob["headers"],
        )
    ).status_code == 404
    assert (
        await client.get(f"/api/workspaces/{workspace_id}", headers=bob["headers"])
    ).status_code == 404
    assert (
        await client.delete(f"/api/chats/{chat_id}", headers=bob["headers"])
    ).status_code == 404

    # Alice can inspect her workspace via /api/workspaces/{id}
    ws_resp = await client.get(f"/api/workspaces/{workspace_id}", headers=alice["headers"])
    assert ws_resp.status_code == 200
    assert ws_resp.json()["chat_id"] == chat_id

    # Alice deletes her chat -> 202 Accepted, immediately hidden, then DB row deleted
    del_resp = await client.delete(f"/api/chats/{chat_id}", headers=alice["headers"])
    assert del_resp.status_code == 202
    assert del_resp.json()["status"] == "deleting"

    assert (await client.get("/api/chats", headers=alice["headers"])).json() == []
    assert (await client.get(f"/api/chats/{chat_id}", headers=alice["headers"])).status_code == 404

    # Allow background teardown task to complete final DELETE FROM chats
    await asyncio.sleep(0.05)
    async with session_scope(db_session_factory) as db:
        from uuid import UUID

        assert await db.get(Chat, UUID(chat_id)) is None
