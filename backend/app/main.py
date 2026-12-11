"""FastAPI application factory and lifespan management."""

import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.api.routes import auth, chats, runs, workspaces
from app.config import settings
from app.db.session import (
    close_db,
    configure_db,
    create_db_engine,
    init_db_models,
)
from app.redis.pools import RedisPools, create_configured_redis_pools
from app.redis.streams import RedisStreamPublisher
from app.services.runner import (
    AgentRunner,
    BackgroundAgentRunner,
    DefaultNoOpRunExecutor,
    Phase1RunExecutor,
)
from app.services.workspace_files import (
    InMemoryWorkspaceStorage,
    WorkspaceStorageProtocol,
)

logger = logging.getLogger(__name__)


def _discover_agent_sandbox_components(
    workspace_storage: Optional[WorkspaceStorageProtocol],
    run_executor: Optional[Phase1RunExecutor],
) -> tuple[WorkspaceStorageProtocol, Phase1RunExecutor]:
    """
    Attempt to wire Phase 1 agent-sandbox implementations if installed/present,
    falling back cleanly to in-memory storage and no-op executor.
    """
    resolved_storage = workspace_storage
    resolved_executor = run_executor

    if resolved_storage is None:
        try:
            from app.sandbox.storage import create_workspace_storage  # type: ignore[import-not-found]

            resolved_storage = create_workspace_storage()
        except ImportError:
            resolved_storage = InMemoryWorkspaceStorage()

    if resolved_executor is None:
        try:
            from app.agent.runner import create_phase1_executor  # type: ignore[import-not-found]

            resolved_executor = create_phase1_executor(resolved_storage)
        except ImportError:
            resolved_executor = DefaultNoOpRunExecutor()

    return resolved_storage, resolved_executor


def create_app(
    *,
    database_url: Optional[str] = None,
    db_engine: Optional[AsyncEngine] = None,
    session_factory: Optional[async_sessionmaker[AsyncSession]] = None,
    redis_cmd: Optional[Redis] = None,
    redis_sse: Optional[Redis] = None,
    workspace_storage: Optional[WorkspaceStorageProtocol] = None,
    run_executor: Optional[Phase1RunExecutor] = None,
    agent_runner: Optional[AgentRunner] = None,
    auto_init_db: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owns_db = False
        if session_factory is not None:
            app.state.session_factory = session_factory
            app.state.db_engine = db_engine
        else:
            engine = db_engine or create_db_engine(database_url)
            app.state.db_engine = engine
            app.state.session_factory = configure_db(engine=engine)
            owns_db = db_engine is None

        if auto_init_db and app.state.db_engine is not None:
            await init_db_models(app.state.db_engine)

        pools: Optional[RedisPools] = None
        if redis_cmd is not None and redis_sse is not None:
            app.state.redis_cmd = redis_cmd
            app.state.redis_sse = redis_sse
        else:
            pools = await create_configured_redis_pools()
            app.state.redis_cmd = redis_cmd or pools.redis_cmd
            app.state.redis_sse = redis_sse or pools.redis_sse

        app.state.publisher = RedisStreamPublisher(app.state.redis_cmd)

        resolved_storage, resolved_executor = _discover_agent_sandbox_components(
            workspace_storage, run_executor
        )
        app.state.workspace_storage = resolved_storage

        if agent_runner is not None:
            app.state.agent_runner = agent_runner
        else:
            app.state.agent_runner = BackgroundAgentRunner(
                session_factory=app.state.session_factory,
                publisher=app.state.publisher,
                workspace_storage=resolved_storage,
                executor=resolved_executor,
            )

        try:
            yield
        finally:
            await app.state.agent_runner.shutdown()
            if pools is not None:
                await pools.close()
            if owns_db:
                await close_db()

    app = FastAPI(
        title=settings.APP_NAME,
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/health", tags=["Health"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(auth.router)
    app.include_router(chats.router)
    app.include_router(runs.router)
    app.include_router(workspaces.router)

    return app


app = create_app()
