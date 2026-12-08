"""Shared pytest fixtures using in-memory/tmp aiosqlite + fakeredis."""

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import fakeredis
import httpx
import pytest
from httpx import ASGITransport
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import configure_db, create_db_engine, init_db_models
from app.main import create_app
from app.services.runner import Phase1RunExecutor
from app.services.workspace_files import InMemoryWorkspaceStorage


@pytest.fixture
async def db_session_factory(
    tmp_path: Path,
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """Provide an isolated SQLite (aiosqlite) database per test."""
    db_file = tmp_path / "test_spark.db"
    engine = create_db_engine(f"sqlite+aiosqlite:///{db_file}")
    session_factory = configure_db(engine=engine)
    await init_db_models(engine)
    try:
        yield session_factory
    finally:
        await engine.dispose()


@pytest.fixture
async def redis_clients() -> AsyncGenerator[tuple[Any, Any], None]:
    """Provide isolated redis_cmd and redis_sse fakeredis clients sharing one FakeServer."""
    server = fakeredis.FakeServer()
    redis_cmd = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    redis_sse = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    try:
        yield redis_cmd, redis_sse
    finally:
        await redis_cmd.aclose()
        await redis_sse.aclose()


@pytest.fixture
def workspace_storage() -> InMemoryWorkspaceStorage:
    return InMemoryWorkspaceStorage()


@pytest.fixture
def make_test_app(
    db_session_factory: async_sessionmaker[AsyncSession],
    redis_clients: tuple[Any, Any],
    workspace_storage: InMemoryWorkspaceStorage,
):
    """Factory fixture to build a FastAPI app with custom executor or runner overrides."""

    def _factory(
        *,
        run_executor: Phase1RunExecutor | None = None,
        agent_runner: Any = None,
    ):
        redis_cmd, redis_sse = redis_clients
        return create_app(
            session_factory=db_session_factory,
            redis_cmd=redis_cmd,
            redis_sse=redis_sse,
            workspace_storage=workspace_storage,
            run_executor=run_executor,
            agent_runner=agent_runner,
            auto_init_db=False,
        )

    return _factory


@pytest.fixture
async def client(make_test_app) -> AsyncGenerator[httpx.AsyncClient, None]:
    """Default AsyncClient wired to a fresh app with lifespan active."""
    app = make_test_app()
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            yield ac


async def register_and_login(
    client: httpx.AsyncClient,
    email: str = "alice@example.com",
    password: str = "supersecret123",
    tier: str = "standard",
) -> dict[str, Any]:
    """Register a user and return {headers, user, access_token, refresh_token}."""
    resp = await client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "tier": tier},
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    return {
        "headers": {"Authorization": f"Bearer {data['access_token']}"},
        "user": data["user"],
        "access_token": data["access_token"],
        "refresh_token": data["refresh_token"],
    }
