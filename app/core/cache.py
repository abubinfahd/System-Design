"""
Redis caching layer implementing:
- Cache-aside pattern (lazy loading)
- TTL strategy (24h for stable URL data)
- Cache stampede protection (distributed lock)
- Graceful degradation (fallback to Postgres when Redis is down)
- L1 in-process cache (60s TTL for hottest codes)
- Cache invalidation (delete on update)
"""

import json
import random
import threading
import time
import uuid
import logging
from collections import OrderedDict
from datetime import datetime, timezone
import redis
from app.core.config import settings

logger = logging.getLogger("url_shortener.cache")

# ── Redis Client ────────────────────────────────────────────
_redis_client: redis.Redis | None = None

CACHE_TTL = 86400       # 24 hours — URL data is stable
LOCK_TTL = 5            # 5 second distributed lock for stampede protection
L1_TTL = 60             # 60 second in-process cache
L1_MAX_SIZE = 1000      # Max entries in L1 cache


def init_redis() -> None:
    """Initialize Redis connection. Called on app startup."""
    global _redis_client
    try:
        _redis_client = redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=3,
            socket_timeout=2,
            retry_on_timeout=True,
        )
        _redis_client.ping()
        logger.info("✅ Redis connected successfully at %s", settings.REDIS_URL)
    except Exception as e:
        logger.warning("⚠️ Redis connection failed: %s — running without cache", e)
        _redis_client = None


def close_redis() -> None:
    """Close Redis connection. Called on app shutdown."""
    global _redis_client
    if _redis_client:
        try:
            _redis_client.close()
            logger.info("Redis connection closed")
        except Exception:
            pass
        _redis_client = None


# ── L1 In-Process Cache (Thread-Safe LRU) ──────────────────
_l1_cache: OrderedDict[str, dict] = OrderedDict()
_l1_lock = threading.Lock()


def _remaining_ttl(expires_at: datetime | None) -> int | None:
    """Return remaining seconds until expires_at (UTC), or None if no expiration."""
    if expires_at is None:
        return None
    if expires_at.tzinfo is None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
    else:
        now = datetime.now(timezone.utc)
    return int((expires_at - now).total_seconds())


def _parse_cached_payload(raw: str) -> tuple[str, datetime | None]:
    """Parse JSON cache payload; falls back gracefully for legacy plain-string entries."""
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and "url" in data:
            exp_str = data.get("expires_at")
            exp_dt = datetime.fromisoformat(exp_str) if exp_str else None
            return data["url"], exp_dt
    except (json.JSONDecodeError, TypeError, ValueError):
        pass
    return raw, None


def _l1_get(short_code: str) -> str | None:
    """Thread-safe L1 in-process LRU cache lookup. Returns URL or None."""
    with _l1_lock:
        entry = _l1_cache.get(short_code)
        if entry and time.time() < entry["expires"]:
            rem = _remaining_ttl(entry.get("expires_at"))
            if rem is None or rem > 0:
                _l1_cache.move_to_end(short_code)
                logger.debug("L1 cache HIT for %s", short_code)
                return entry["url"]
        if entry:
            # Expired — remove it
            _l1_cache.pop(short_code, None)
    return None


def _l1_set(short_code: str, url: str, expires_at: datetime | None = None) -> None:
    """Thread-safe L1 LRU store with TTL capped by expires_at."""
    rem = _remaining_ttl(expires_at)
    with _l1_lock:
        if rem is not None and rem <= 0:
            _l1_cache.pop(short_code, None)
            return
        ttl = min(L1_TTL, rem) if rem is not None else L1_TTL
        if short_code in _l1_cache:
            _l1_cache.move_to_end(short_code)
        elif len(_l1_cache) >= L1_MAX_SIZE:
            # Evict least-recently-used entry
            _l1_cache.popitem(last=False)
        _l1_cache[short_code] = {
            "url": url,
            "expires": time.time() + ttl,
            "expires_at": expires_at,
        }


def _l1_delete(short_code: str) -> None:
    """Thread-safe removal from L1 cache."""
    with _l1_lock:
        _l1_cache.pop(short_code, None)


# ── Cache-Aside with Stampede Protection ───────────────────

def get_cached_url(short_code: str) -> str | None:
    """
    Multi-layer cache lookup:
      L1 (in-process dict) → L2 (Redis) → return None (caller hits DB)

    Implements cache stampede protection with distributed lock.
    """
    # Layer 1: In-process cache (no network hop, ~0.01ms)
    l1_result = _l1_get(short_code)
    if l1_result:
        return l1_result

    # Layer 2: Redis (network hop, ~1ms)
    if not _redis_client:
        logger.debug("Redis unavailable — skipping L2 cache for %s", short_code)
        return None

    try:
        cached = _redis_client.get(f"url:{short_code}")
        if cached:
            long_url, expires_at = _parse_cached_payload(cached)
            rem = _remaining_ttl(expires_at)
            if rem is not None and rem <= 0:
                _redis_client.delete(f"url:{short_code}")
                _l1_delete(short_code)
                return None
            logger.debug("Redis cache HIT for %s", short_code)
            _l1_set(short_code, long_url, expires_at)
            return long_url

        logger.debug("Redis cache MISS for %s", short_code)

        # Stampede protection: try to acquire lock
        lock_key = f"lock:{short_code}"
        lock_acquired = _redis_client.set(lock_key, "1", nx=True, ex=LOCK_TTL)

        if not lock_acquired:
            # Another request is fetching from DB — poll Redis briefly with jitter
            logger.debug("Stampede lock held for %s — waiting with backoff", short_code)
            for _ in range(3):
                time.sleep(random.uniform(0.03, 0.05))
                cached = _redis_client.get(f"url:{short_code}")
                if cached:
                    long_url, expires_at = _parse_cached_payload(cached)
                    rem = _remaining_ttl(expires_at)
                    if rem is not None and rem <= 0:
                        _redis_client.delete(f"url:{short_code}")
                        _l1_delete(short_code)
                        return None
                    _l1_set(short_code, long_url, expires_at)
                    return long_url

        # Return None — caller will fetch from DB and call set_cached_url()
        return None

    except Exception as e:
        logger.warning("Redis error during GET for %s: %s", short_code, e)
        return None


def set_cached_url(
    short_code: str,
    long_url: str,
    expires_at: datetime | None = None,
) -> None:
    """Store URL in Redis (L2) and L1 cache with TTL capped by expires_at."""
    rem = _remaining_ttl(expires_at)
    if rem is not None and rem <= 0:
        delete_cached_url(short_code)
        return

    # Always set L1
    _l1_set(short_code, long_url, expires_at)

    if not _redis_client:
        return

    ttl = min(CACHE_TTL, rem) if rem is not None else CACHE_TTL
    payload = json.dumps({
        "url": long_url,
        "expires_at": expires_at.isoformat() if expires_at else None,
    })

    try:
        _redis_client.set(f"url:{short_code}", payload, ex=ttl)

        # Release stampede lock if we hold it
        _redis_client.delete(f"lock:{short_code}")

        logger.debug("Cached %s in Redis (TTL=%ds)", short_code, ttl)
    except Exception as e:
        logger.warning("Redis error during SET for %s: %s", short_code, e)


def delete_cached_url(short_code: str) -> None:
    """
    Cache invalidation: delete from both L1 and L2.
    Called when a URL is updated or deleted.
    Always update DB first, then invalidate cache.
    """
    _l1_delete(short_code)

    if not _redis_client:
        return

    try:
        _redis_client.delete(f"url:{short_code}")
        logger.info("Cache invalidated for %s", short_code)
    except Exception as e:
        logger.warning("⚠️ Cache invalidation FAILED for %s: %s — stale data possible", short_code, e)


# ── Redis-based Rate Limiting ──────────────────────────────

_RATE_LIMIT_LUA = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]
local window_start = now - window

redis.call("ZREMRANGEBYSCORE", key, 0, window_start)
local current = redis.call("ZCARD", key)
if current >= limit then
    return 1
end
redis.call("ZADD", key, now, member)
redis.call("EXPIRE", key, window)
return 0
"""


def check_rate_limit(key: str, limit: int, window: int) -> bool | None:
    """
    Atomic Redis-based sliding window rate limiter (Lua script).

    Returns:
        True  -> rate limit exceeded (request NOT recorded in window)
        False -> request allowed (atomically recorded with unique member)
        None  -> Redis unavailable or error (caller should use local fallback)
    """
    if not _redis_client:
        return None

    try:
        now = time.time()
        redis_key = f"ratelimit:{key}"
        member = f"{now:.6f}:{uuid.uuid4().hex}"

        result = _redis_client.eval(
            _RATE_LIMIT_LUA,
            1,
            redis_key,
            str(now),
            str(window),
            str(limit),
            member,
        )

        if result == 1:
            logger.info("Rate limit exceeded for %s (limit=%d/%ds)", key, limit, window)
            return True

        return False

    except Exception as e:
        logger.warning("Redis rate limit check failed: %s — using fallback", e)
        return None


def is_redis_available() -> bool:
    """Health check for Redis connectivity."""
    if not _redis_client:
        return False
    try:
        _redis_client.ping()
        return True
    except Exception:
        return False


_RELEASE_LOCK_LUA = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""


def acquire_distributed_lock(key: str, token: str, ttl: int = 55) -> bool:
    """
    Acquire a Redis distributed lock with an owner token.
    Returns True if acquired or if Redis is unavailable (caller relies on DB-level locking).
    """
    if not _redis_client:
        return True
    try:
        return bool(_redis_client.set(key, token, nx=True, ex=ttl))
    except Exception as e:
        logger.warning("Redis lock acquire failed for %s: %s", key, e)
        return True


def release_distributed_lock(key: str, token: str) -> None:
    """Safely release a Redis distributed lock only if we still own it."""
    if not _redis_client:
        return
    try:
        _redis_client.eval(_RELEASE_LOCK_LUA, 1, key, token)
    except Exception as e:
        logger.warning("Redis lock release failed for %s: %s", key, e)


# ── Buffered Click Counter (Off-Hot-Path Analytics) ─────────
CLICK_BUFFER_KEY = "clicks:buffer"


def buffer_click(short_code: str) -> bool:
    """
    Increment click counter in Redis hash (~0.3ms) instead of writing to Postgres
    on the hot redirect path. Returns False if Redis is unavailable.
    """
    if not _redis_client:
        return False
    try:
        _redis_client.hincrby(CLICK_BUFFER_KEY, short_code, 1)
        return True
    except Exception as e:
        logger.warning("Redis click buffer failed for %s: %s", short_code, e)
        return False


def get_buffered_clicks(short_code: str) -> int:
    """Return un-flushed click count for a short_code from Redis."""
    if not _redis_client:
        return 0
    try:
        val = _redis_client.hget(CLICK_BUFFER_KEY, short_code)
        return int(val) if val else 0
    except Exception:
        return 0


def pop_buffered_clicks() -> tuple[str | None, dict[str, int]]:
    """
    Atomically rename the Redis click buffer to a temporary key and read all counts.
    Returns (temp_key, {short_code: count}). Caller must call delete_buffered_key(temp_key)
    after committing to DB.
    """
    if not _redis_client:
        return None, {}
    temp_key = f"clicks:flushing:{int(time.time() * 1000)}"
    try:
        if not _redis_client.exists(CLICK_BUFFER_KEY):
            return None, {}
        _redis_client.rename(CLICK_BUFFER_KEY, temp_key)
        raw = _redis_client.hgetall(temp_key)
        return temp_key, {k: int(v) for k, v in raw.items() if int(v) > 0}
    except Exception as e:
        logger.warning("Failed to pop Redis click buffer: %s", e)
        return None, {}


def delete_buffered_key(temp_key: str | None) -> None:
    """Delete temporary flushing key after DB commit succeeds."""
    if not _redis_client or not temp_key:
        return
    try:
        _redis_client.delete(temp_key)
    except Exception as e:
        logger.warning("Failed to delete temp click buffer %s: %s", temp_key, e)
