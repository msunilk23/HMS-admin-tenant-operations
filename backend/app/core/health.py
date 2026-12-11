"""Readiness checks (A-40).

``/health`` is liveness: the process answers. ``/health/ready`` is readiness:
PostgreSQL answers ``SELECT 1``, Redis answers ``PING`` and the worker has
written its heartbeat key recently. Results name components only; error
details (which may hold connection strings) are logged, never returned.
"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import text

from app.core.config import settings
from app.core.redis_client import get_redis

logger = logging.getLogger(__name__)

WORKER_HEARTBEAT_KEY = "hms:worker:heartbeat"
CHECK_TIMEOUT_SECONDS = 2.0


def worker_heartbeat_ttl() -> int:
    """Heartbeat lifetime: a few poll intervals, at least 30 seconds."""
    return max(30, int(settings.WORKER_POLL_INTERVAL_SECONDS * 10))


async def write_worker_heartbeat() -> None:
    """Called by the worker every loop. Best-effort: a Redis outage must not stop the worker."""
    try:
        await get_redis().set(WORKER_HEARTBEAT_KEY, "1", ex=worker_heartbeat_ttl())
    except Exception as exc:
        logger.warning("worker heartbeat write failed: %s", type(exc).__name__)


async def _check_database() -> None:
    from app.db.engine import engine
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def _check_redis() -> None:
    await get_redis().ping()


async def _check_worker() -> None:
    if not await get_redis().exists(WORKER_HEARTBEAT_KEY):
        raise RuntimeError("worker heartbeat missing")


async def readiness() -> dict[str, str]:
    """Run every check; return ``{component: "ok" | "fail"}``."""
    checks = {"database": _check_database, "redis": _check_redis, "worker": _check_worker}
    results: dict[str, str] = {}
    for name, check in checks.items():
        try:
            await asyncio.wait_for(check(), timeout=CHECK_TIMEOUT_SECONDS)
            results[name] = "ok"
        except Exception as exc:
            logger.warning("readiness check failed component=%s error=%s", name, type(exc).__name__)
            results[name] = "fail"
    return results
