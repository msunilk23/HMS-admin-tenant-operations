"""Fixed-window rate limiting in Redis for public endpoints (A-05, A-08).

Redis is only a counter store here. By default, if it is unreachable the request is
allowed (fail open) and a warning is logged, so a Redis outage cannot block patients
from e.g. opening a document link. Credential endpoints (OTP send/verify, field
login) pass ``fail_open=False``: without Redis they cannot be protected against
brute force, so they refuse with :class:`RateLimitUnavailable` (HTTP 503).
"""
from __future__ import annotations

import logging

from app.core.redis_client import get_redis

logger = logging.getLogger(__name__)

_LOCAL_PROXIES = {"127.0.0.1", "::1"}


def client_ip(request) -> str:
    """Caller IP. ``X-Real-IP`` is trusted only when the request comes from the local nginx."""
    host = request.client.host if getattr(request, "client", None) else ""
    if host in _LOCAL_PROXIES:
        forwarded = (request.headers.get("x-real-ip") or "").strip()
        if forwarded:
            return forwarded
    return host or "unknown"


class RateLimitUnavailable(RuntimeError):
    """The limiter could not be reached and the caller asked to fail closed."""


async def hit_rate_limit(scope: str, identity: str, *, limit: int, window_seconds: int,
                         fail_open: bool = True) -> bool:
    """Count one request for ``identity`` in ``scope``; False once ``limit`` is exceeded in the window.

    ``identity`` must not be raw personal data (hash phone numbers before passing them).
    """
    key = f"ratelimit:{scope}:{identity}"
    try:
        redis = get_redis()
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, window_seconds)
    except Exception:
        if not fail_open:
            logger.warning("rate limiter unavailable for scope=%s; refusing request", scope)
            raise RateLimitUnavailable(scope) from None
        logger.warning("rate limiter unavailable for scope=%s; allowing request", scope)
        return True
    return count <= limit
