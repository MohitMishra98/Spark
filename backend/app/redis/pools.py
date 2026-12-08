"""Isolated Redis connection pools for fast command operations vs blocking SSE reads."""

from dataclasses import dataclass
from typing import Optional

from redis.asyncio import ConnectionPool, Redis

from app.config import settings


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


def create_redis_pools(
    redis_url: Optional[str] = None,
    cmd_max_connections: Optional[int] = None,
    sse_max_connections: Optional[int] = None,
) -> RedisPools:
    """Create isolated redis_cmd and redis_sse pools per docs/EVENT_STREAMING.md."""
    url = redis_url or settings.REDIS_URL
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
