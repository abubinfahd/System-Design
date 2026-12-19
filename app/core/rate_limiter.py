"""
Rate limiting middleware.

Milestone 6: Uses Redis-based sliding window rate limiter that works
across multiple Gunicorn workers and horizontally scaled instances.

Falls back to in-memory rate limiting if Redis is unavailable.
"""

import time
import threading
import logging
from fastapi import Request
from app.core.errors import APIException
from app.core.cache import check_rate_limit

logger = logging.getLogger("url_shortener.rate_limiter")


# ── Fallback In-Memory Rate Limiter ────────────────────────
# Used when Redis is unavailable (per-worker only)

class InMemoryRateLimiter:
    """Per-worker sliding-window fallback limiter with bounded memory cleanup."""

    def __init__(self, cleanup_interval: int = 60, max_ips: int = 10_000):
        self.requests: dict[str, list[float]] = {}
        self.lock = threading.Lock()
        self.cleanup_interval = cleanup_interval
        self.max_ips = max_ips
        self._last_cleanup = time.time()

    def _cleanup_expired(self, now: float, window: int) -> None:
        """Prune expired timestamps and drop idle IP keys to prevent memory leaks."""
        window_start = now - window
        expired_keys = []
        for ip, timestamps in self.requests.items():
            fresh = [t for t in timestamps if t > window_start]
            if fresh:
                self.requests[ip] = fresh
            else:
                expired_keys.append(ip)
        for ip in expired_keys:
            del self.requests[ip]

        # Safety cap against IP-flooding DoS when Redis is down
        if len(self.requests) > self.max_ips:
            overflow = len(self.requests) - self.max_ips
            for ip in list(self.requests.keys())[:overflow]:
                del self.requests[ip]

        self._last_cleanup = now

    def is_rate_limited(self, ip: str, limit: int, window: int) -> bool:
        now = time.time()
        with self.lock:
            if (now - self._last_cleanup) >= self.cleanup_interval or len(self.requests) > self.max_ips:
                self._cleanup_expired(now, window)

            window_start = now - window
            fresh = [t for t in self.requests.get(ip, []) if t > window_start]

            if len(fresh) >= limit:
                self.requests[ip] = fresh
                return True

            fresh.append(now)
            self.requests[ip] = fresh
            return False


_fallback_limiter = InMemoryRateLimiter()


def _extract_client_ip(request: Request) -> str:
    """
    Extract client IP safely across reverse proxies.
    Uses the leftmost IP in X-Forwarded-For when present.
    """
    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        first_ip = forwarded_for.split(",")[0].strip()
        if first_ip:
            return first_ip
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


def rate_limit_create_url(request: Request):
    """
    Rate limit dependency for URL creation endpoints.
    Policy: 10 requests/min per IP.

    Uses atomic Redis Lua sliding window across workers.
    Falls back to bounded in-memory limiter ONLY when Redis is unavailable.
    """
    client_ip = _extract_client_ip(request)

    is_limited = check_rate_limit(
        key=f"create_url:{client_ip}",
        limit=10,
        window=60
    )

    if is_limited is True:
        logger.info("Rate limit exceeded (Redis) for IP: %s", client_ip)
        raise APIException(
            status_code=429,
            code="TOO_MANY_REQUESTS",
            message="Rate limit exceeded. Limit is 10 requests per minute."
        )

    # Invoke local fallback ONLY when Redis is unavailable (returns None)
    if is_limited is None:
        if _fallback_limiter.is_rate_limited(client_ip, limit=10, window=60):
            logger.info("Rate limit exceeded (in-memory fallback) for IP: %s", client_ip)
            raise APIException(
                status_code=429,
                code="TOO_MANY_REQUESTS",
                message="Rate limit exceeded. Limit is 10 requests per minute."
            )
