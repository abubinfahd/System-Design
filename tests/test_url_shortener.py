"""
Unit and API tests for the URL Shortener covering core flows and Bug Fixes #1–#11.

Run with:
    pytest -v
"""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import BigInteger, create_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.core import cache, rate_limiter
from app.db.database import Base, get_db
from app.db.models import ClickEvent, URL
from app.main import app
from app.services import url_service


@compiles(BigInteger, "sqlite")
def _compile_big_integer_sqlite(element, compiler, **kw):
    return "INTEGER"


async def _noop_aggregation_loop():
    try:
        await asyncio.sleep(3600)
    except asyncio.CancelledError:
        return


@pytest.fixture()
def test_env(monkeypatch):
    """Provide an isolated SQLite DB, cleared L1 cache, and reset fallback rate limiter."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(url_service, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(main_module, "_init_database", lambda: None)
    monkeypatch.setattr(main_module, "init_redis", lambda: None)
    monkeypatch.setattr(main_module, "close_redis", lambda: None)
    monkeypatch.setattr(main_module, "run_aggregation_loop", _noop_aggregation_loop)
    monkeypatch.setattr(cache, "_redis_client", None)
    monkeypatch.setattr(cache, "_l1_cache", type(cache._l1_cache)())
    rate_limiter._fallback_limiter.requests.clear()

    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, TestingSessionLocal

    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def test_create_and_redirect_url(test_env):
    client, _ = test_env
    res = client.post("/v1/urls", json={"long_url": "https://example.com"})
    assert res.status_code == 201
    short_code = res.json()["short_code"]

    redirect = client.get(f"/{short_code}", follow_redirects=False)
    assert redirect.status_code == 302
    assert redirect.headers["location"].rstrip("/") == "https://example.com"


def test_idempotency_key_returns_same_short_url(test_env):
    client, _ = test_env
    headers = {"Idempotency-Key": "idem-123"}
    r1 = client.post("/v1/urls", json={"long_url": "https://example.com/a"}, headers=headers)
    r2 = client.post("/v1/urls", json={"long_url": "https://example.com/a"}, headers=headers)
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r1.json()["short_code"] == r2.json()["short_code"]


def test_expired_url_not_served_from_cache(test_env):
    """Bug #2: expired URLs must return 410 Gone even after cache population."""
    client, TestingSessionLocal = test_env
    past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    res = client.post("/v1/urls", json={"long_url": "https://example.com/exp", "expires_at": past})
    assert res.status_code == 201
    short_code = res.json()["short_code"]

    # Cache must refuse expired entry
    assert cache.get_cached_url(short_code) is None

    redirect = client.get(f"/{short_code}", follow_redirects=False)
    assert redirect.status_code == 410
    assert redirect.json()["error"]["code"] == "EXPIRED"


def test_custom_alias_max_length_and_collision_skip(test_env):
    """Bug #3: alias > 10 chars rejected with 400; base62 generator skips claimed aliases."""
    client, TestingSessionLocal = test_env

    bad = client.post(
        "/v1/urls",
        json={"long_url": "https://example.com", "custom_alias": "a" * 11},
    )
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "INVALID_ALIAS"

    # Pre-claim Base62("2") so row #2 must skip "2" and pick "3"
    first = client.post(
        "/v1/urls",
        json={"long_url": "https://example.com/one", "custom_alias": "2"},
    )
    assert first.status_code == 201
    assert first.json()["short_code"] == "2"

    second = client.post("/v1/urls", json={"long_url": "https://example.com/two"})
    assert second.status_code == 201
    assert second.json()["short_code"] != "2"


def test_legacy_shorten_is_rate_limited(test_env):
    """Bug #7: legacy POST /shorten enforces the same 10 req/min limit as /v1/urls."""
    client, _ = test_env
    for i in range(10):
        r = client.post("/shorten", json={"long_url": f"https://example.com/{i}"})
        assert r.status_code == 201

    blocked = client.post("/shorten", json={"long_url": "https://example.com/overflow"})
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "TOO_MANY_REQUESTS"


def test_rate_limiter_proxy_ip_and_no_double_check(test_env, monkeypatch):
    """Bug #8: X-Forwarded-For isolates clients; fallback runs only when Redis returns None."""
    client, _ = test_env

    for i in range(10):
        r = client.post(
            "/v1/urls",
            json={"long_url": f"https://example.com/a/{i}"},
            headers={"X-Forwarded-For": "203.0.113.10, 10.0.0.1"},
        )
        assert r.status_code == 201

    # Different client IP should still be allowed
    other = client.post(
        "/v1/urls",
        json={"long_url": "https://example.com/b/0"},
        headers={"X-Forwarded-For": "203.0.113.20"},
    )
    assert other.status_code == 201

    # When Redis returns False (allowed), fallback limiter must NOT be invoked
    monkeypatch.setattr(rate_limiter, "check_rate_limit", lambda key, limit, window: False)
    with patch.object(rate_limiter._fallback_limiter, "is_rate_limited") as mock_fallback:
        res = client.post("/v1/urls", json={"long_url": "https://example.com/redis-ok"})
        assert res.status_code == 201
        mock_fallback.assert_not_called()


def test_reserved_alias_blocked_and_500_sanitized(test_env, monkeypatch):
    """Bug #9: reserved routes cannot be hijacked and internal errors don't leak internals."""
    client, _ = test_env

    for reserved in ("health", "DOCS", "v1", "shorten", "analytics"):
        r = client.post(
            "/v1/urls",
            json={"long_url": "https://example.com", "custom_alias": reserved},
        )
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "RESERVED_ALIAS"

    # Simulate unexpected internal DB error during commit
    def boom(*args, **kwargs):
        raise RuntimeError("SECRET_DB_PASSWORD_LEAK")

    monkeypatch.setattr(url_service, "encode_base62", boom)
    res = client.post("/v1/urls", json={"long_url": "https://example.com/fail"})
    assert res.status_code == 500
    assert "SECRET_DB_PASSWORD_LEAK" not in res.text
    assert res.json()["error"]["code"] == "INTERNAL_SERVER_ERROR"


def test_in_memory_limiter_prunes_expired_entries():
    """Bug #8: idle IP keys are evicted during cleanup to prevent memory leaks."""
    limiter = rate_limiter.InMemoryRateLimiter(cleanup_interval=0, max_ips=10)
    limiter.requests["198.51.100.1"] = [0.0]
    assert limiter.is_rate_limited("198.51.100.2", limit=10, window=60) is False
    assert "198.51.100.1" not in limiter.requests


def test_l1_cache_lru_eviction(monkeypatch):
    """Bug #6: L1 cache evicts least-recently-used entry when full."""
    monkeypatch.setattr(cache, "L1_MAX_SIZE", 2)
    monkeypatch.setattr(cache, "_l1_cache", type(cache._l1_cache)())

    cache._l1_set("a", "https://a.example")
    cache._l1_set("b", "https://b.example")
    # Touch "a" so "b" becomes LRU
    assert cache._l1_get("a") == "https://a.example"
    cache._l1_set("c", "https://c.example")

    assert cache._l1_get("b") is None
    assert cache._l1_get("a") == "https://a.example"
    assert cache._l1_get("c") == "https://c.example"


def test_load_test_cleanup_uses_click_event_model(test_env, monkeypatch):
    """Bug #11: load_test.cleanup_db deletes URL and ClickEvent rows without error."""
    import load_test

    _, TestingSessionLocal = test_env
    import app.db.database as db_module

    monkeypatch.setattr(db_module, "SessionLocal", TestingSessionLocal)

    db = TestingSessionLocal()
    url = URL(short_code="lt01", long_url="https://example.com", click_count=0)
    db.add(url)
    db.add(ClickEvent(short_code="lt01"))
    db.add(ClickEvent(short_code="lt01"))
    db.commit()
    db.close()

    load_test.cleanup_db("lt01")

    db = TestingSessionLocal()
    assert db.query(URL).filter(URL.short_code == "lt01").first() is None
    assert db.query(ClickEvent).filter(ClickEvent.short_code == "lt01").count() == 0
    db.close()
