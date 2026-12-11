"""Isolated Redis connection pools for fast command operations vs blocking SSE reads."""

import logging
from dataclasses import dataclass
from typing import Optional

from redis.asyncio import ConnectionPool, Redis
from redis.exceptions import RedisError

from app.config import settings

logger = logging.getLogger(__name__)

_DEFAULT_LOCAL_REDIS_URLS = {
    "redis://localhost:6379/0",
    "redis://127.0.0.1:6379/0",
}
_DEV_ENVIRONMENTS = {"dev", "development", "local"}


@dataclass
class RedisPools:
    """Container holding isolated command and SSE Redis clients and pools."""

    redis_cmd: Redis
    redis_sse: Redis
    cmd_pool: Optional[ConnectionPool] = None
    sse_pool: Optional[ConnectionPool] = None

    async def close(self) -> None:
        """Close both Redis clients and disconnect their pools."""
        await self.redis_cmd.aclose()
        await self.redis_sse.aclose()
        if self.cmd_pool is not None:
            await self.cmd_pool.disconnect()
        if self.sse_pool is not None:
            await self.sse_pool.disconnect()


def create_fakeredis_pools() -> RedisPools:
    """Create isolated in-memory fakeredis clients sharing one FakeServer."""
    import fakeredis

    server = fakeredis.FakeServer()
    return RedisPools(
        redis_cmd=fakeredis.FakeAsyncRedis(server=server, decode_responses=True),
        redis_sse=fakeredis.FakeAsyncRedis(server=server, decode_responses=True),
    )


def create_redis_pools(
    redis_url: Optional[str] = None,
    cmd_max_connections: Optional[int] = None,
    sse_max_connections: Optional[int] = None,
) -> RedisPools:
    """Create isolated redis_cmd and redis_sse pools per docs/EVENT_STREAMING.md."""
    url = redis_url or settings.REDIS_URL
    if url.startswith(("memory://", "fakeredis://")):
        return create_fakeredis_pools()

    cmd_pool = ConnectionPool.from_url(
        url,
        max_connections=cmd_max_connections or settings.REDIS_CMD_MAX_CONNECTIONS,
        decode_responses=True,
    )
    sse_pool = ConnectionPool.from_url(
        url,
        max_connections=sse_max_connections or settings.REDIS_SSE_MAX_CONNECTIONS,
        decode_responses=True,
    )
    return RedisPools(
        redis_cmd=Redis(connection_pool=cmd_pool),
        redis_sse=Redis(connection_pool=sse_pool),
        cmd_pool=cmd_pool,
        sse_pool=sse_pool,
    )


async def create_configured_redis_pools(
    *,
    redis_url: Optional[str] = None,
    environment: Optional[str] = None,
    use_fakeredis: Optional[bool] = None,
    cmd_max_connections: Optional[int] = None,
    sse_max_connections: Optional[int] = None,
) -> RedisPools:
    """
    Create Redis pools according to environment and settings.

    In development mode (when `USE_FAKEREDIS` is unset), uses in-memory
    `fakeredis` directly for default localhost/memory URLs and falls back to
    `fakeredis` if a custom Redis URL is unreachable.
    """
    url = redis_url if redis_url is not None else settings.REDIS_URL
    env = (environment if environment is not None else settings.ENVIRONMENT).lower()
    explicit_fake = use_fakeredis if use_fakeredis is not None else settings.USE_FAKEREDIS

    if explicit_fake is True or url.startswith(("memory://", "fakeredis://")):
        logger.info("Using in-memory fakeredis pools")
        return create_fakeredis_pools()

    is_dev = env in _DEV_ENVIRONMENTS
    if explicit_fake is None and is_dev and url in _DEFAULT_LOCAL_REDIS_URLS:
        logger.info("Using in-memory fakeredis pools in %s mode", env)
        return create_fakeredis_pools()

    pools = create_redis_pools(
        redis_url=url,
        cmd_max_connections=cmd_max_connections,
        sse_max_connections=sse_max_connections,
    )

    if explicit_fake is None and is_dev:
        try:
            await pools.redis_cmd.ping()
        except (OSError, RedisError) as exc:
            logger.warning(
                "Redis unavailable at %s (%s); falling back to fakeredis in %s mode",
                url,
                exc,
                env,
            )
            await pools.close()
            return create_fakeredis_pools()

    return pools
