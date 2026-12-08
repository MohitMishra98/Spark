"""FastAPI dependencies for auth, short-lived DB sessions, Redis pools, and services."""

from collections.abc import AsyncGenerator
from typing import Optional

from fastapi import Depends, HTTPException, Query, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import session_scope
from app.models.db import User
from app.redis.streams import RedisStreamPublisher
from app.services.auth import decode_token
from app.services.runner import AgentRunner
from app.services.workspace_files import WorkspaceStorageProtocol

_bearer_scheme = HTTPBearer(auto_error=False)


async def get_db_session(request: Request) -> AsyncGenerator[AsyncSession, None]:
    """Yield a short-lived DB session bound to app.state.session_factory."""
    async with session_scope(request.app.state.session_factory) as session:
        yield session


async def get_current_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_scheme),
    token_param: Optional[str] = Query(default=None, alias="token"),
) -> User:
    """
    Authenticate caller via Bearer JWT (or fallback ?token= query param)
    using a short-lived DB session that closes immediately before route logic/SSE.
    """
    raw_token: Optional[str] = None
    if credentials and credentials.scheme.lower() == "bearer":
        raw_token = credentials.credentials
    elif token_param:
        raw_token = token_param

    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication credentials were not provided.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_id = decode_token(raw_token, expected_type="access")
    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired access token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    async with session_scope(request.app.state.session_factory) as db:
        user = await db.get(User, user_id)

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authenticated user does not exist.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


def get_redis_cmd(request: Request) -> Redis:
    """Return the non-blocking command Redis client."""
    return request.app.state.redis_cmd


def get_redis_sse(request: Request) -> Redis:
    """Return the isolated blocking SSE Redis client."""
    return request.app.state.redis_sse


def get_publisher(request: Request) -> RedisStreamPublisher:
    """Return the RedisStreamPublisher backed by redis_cmd."""
    return request.app.state.publisher


def get_runner(request: Request) -> AgentRunner:
    """Return the active Phase 1 AgentRunner."""
    return request.app.state.agent_runner


def get_workspace_storage(request: Request) -> WorkspaceStorageProtocol:
    """Return the configured WorkspaceStorageProtocol implementation."""
    return request.app.state.workspace_storage
