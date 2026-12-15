# 🔗 Mini URL Shortener with Analytics

[![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-15-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)

A **production-grade, horizontally scalable URL shortener** built incrementally across six milestones — evolving from a simple CRUD prototype into a multi-layer cached, write-optimized, fault-tolerant service with click analytics.

---

## Table of Contents

- [Architecture Overview](#architecture-overview)
- [Core Request Flows](#core-request-flows)
- [Design Decisions & Trade-offs](#design-decisions--trade-offs)
- [Milestone Progression](#milestone-progression)
- [Tech Stack](#tech-stack)
- [Project Structure](#project-structure)
- [Getting Started](#getting-started)
- [Configuration](#configuration)
- [API Reference](#api-reference)
- [Database Schema](#database-schema)
- [Load Testing & Benchmarks](#load-testing--benchmarks)
- [Production Readiness & Future Improvements](#production-readiness--future-improvements)
- [License](#license)

---

## Architecture Overview

```text
                  ┌──────────────────────────────────────────────────────────┐
                  │                    Docker Compose                        │
                  │                                                          │
  Client ──────► │  ┌───────────┐    ┌───────────┐    ┌──────────────────┐  │
  HTTP req        │  │  Gunicorn │    │   Redis   │    │   PostgreSQL     │  │
                  │  │  4 workers│◄──►│  (L2 cache│    │   (persistent    │  │
                  │  │  Uvicorn  │    │  + rate   │    │    storage)      │  │
                  │  └─────┬─────┘    │  limit +  │    └────────┬─────────┘  │
                  │        │          │  locks)   │             │            │
                  │        │          └───────────┘             │            │
                  │        └────────────────────────────────────┘            │
                  │           Background aggregation job (60s)               │
                  └──────────────────────────────────────────────────────────┘
```

### Key Capabilities

- **Deterministic Short Codes** — Auto-incrementing DB ID encoded as Base62 (zero collision checks on generated codes).
- **Custom Aliases & Expiration** — User-supplied short codes matching `[a-zA-Z0-9_-]` and optional `expires_at` (`410 Gone` after expiry).
- **Idempotent Writes** — `Idempotency-Key` header prevents duplicate URL creation on network retries.
- **Distributed Rate Limiting** — Redis-backed sliding window (10 req/min per IP) with automatic in-memory fallback.
- **Multi-Layer Caching & Stampede Protection** — L1 in-process cache (60s TTL) → L2 Redis cache-aside (24h TTL) → PostgreSQL, guarded by a distributed Redis lock to prevent thundering herds.
- **Write-Optimized Analytics** — Append-only `click_events` table decoupled from `urls` (no foreign-key lock contention), aggregated every 60 seconds.
- **Graceful Degradation** — Redirects, rate limiting, and health probes continue operating safely when Redis is unavailable.
- **Input Security** — Blocks dangerous URI schemes (`javascript:`, `data:`, `file:`) at the Pydantic schema layer and logs suspicious re-shortening domains.

---

## Core Request Flows

### 1. Redirect Hot Path (`GET /{short_code}`)
1. Check **L1 in-memory cache** (60s TTL) → return `302 Found` immediately on hit.
2. Check **L2 Redis cache** (24h TTL) → populate L1 and return `302 Found` on hit.
3. On cache miss, acquire a **distributed Redis lock** (single-flight / stampede protection) so only one request queries **PostgreSQL**, populates L2/L1, and releases the lock.
4. Record a row in `click_events` (`processed = false`) without blocking on a row lock in `urls`.

### 2. URL Creation (`POST /v1/urls`)
1. Enforce per-IP **sliding-window rate limit** (`429 Too Many Requests` on breach).
2. Validate URL scheme and optional `custom_alias` / `expires_at`.
3. If `Idempotency-Key` is provided and already exists in `idempotency_keys`, return the stored response immediately.
4. Persist to `urls`, encode `id` to Base62 (if no custom alias), store idempotency record, and return `201 Created`.

---

## Design Decisions & Trade-offs

| Decision | Choice Made | Trade-off / Rationale |
|---|---|---|
| **Short Code Generation** | Base62 on DB auto-increment ID | Guarantees uniqueness with zero collision retries; trades predictability of sequential IDs for O(1) generation. |
| **Analytics Storage** | Separate `click_events` table (no FK) + 60s batch job | Eliminates `UPDATE urls` row-lock contention on hot redirects; analytics are eventually consistent (up to ~60s lag for pre-computed totals, bridged by querying unprocessed events). |
| **Caching Strategy** | L1 in-process dict + L2 Redis + distributed lock | Absorbs viral hot keys in memory, protects PostgreSQL during Redis outages, and prevents cache stampedes on cold keys. |
| **Graceful Degradation** | In-memory rate-limit & DB fallback on Redis failure | Prioritizes **availability** of redirects over strict cross-instance rate-limit synchronization during Redis downtime. |

---

## Milestone Progression

| Milestone | Focus | Key Additions |
|---|---|---|
| **M1** | Core CRUD | URL creation, redirect, basic click tracking |
| **M2** | Persistence | PostgreSQL integration, SQLAlchemy ORM |
| **M3** | Production API | Versioned endpoints, Base62 encoding, custom aliases, expiration, idempotency keys, rate limiting, structured errors |
| **M4** | Write-Optimized DB | Separate `click_events` table, background aggregation job, pre-computed `click_count` |
| **M5** | Redis Caching | L1 in-process cache → L2 Redis cache-aside, stampede protection, distributed rate limiting, graceful degradation |
| **M6** | Horizontal Scaling | Multi-stage Dockerfile, Gunicorn + Uvicorn workers, stateless design, health checks |

---

## Tech Stack

| Layer | Technology |
|---|---|
| **API Framework** | FastAPI (Python 3.11) |
| **Database** | PostgreSQL 15 |
| **Cache & Rate Limiting** | Redis 7 |
| **ORM & Validation** | SQLAlchemy 2, Pydantic v2 |
| **App Server** | Gunicorn + Uvicorn workers |
| **Containerization** | Docker (multi-stage build) + Docker Compose |

---

## Project Structure

```text
.
├── app/
│   ├── main.py                 # FastAPI lifespan, Redis init, background aggregation loop
│   ├── api/
│   │   ├── routes.py           # Versioned endpoints (/v1/urls) + legacy aliases
│   │   └── health.py           # GET /health — DB & Redis readiness probe
│   ├── core/
│   │   ├── config.py           # Pydantic settings (DATABASE_URL, REDIS_URL, BASE_URL)
│   │   ├── errors.py           # APIException + unified error handlers
│   │   ├── rate_limiter.py     # Redis sliding window + in-memory fallback
│   │   └── cache.py            # L1/L2 cache-aside, stampede lock, invalidation
│   ├── db/
│   │   ├── database.py         # SQLAlchemy engine + session factory
│   │   └── models.py           # Tables: urls, click_events, idempotency_keys
│   ├── schemas/
│   │   └── schemas.py          # Pydantic request/response models + URL scheme validation
│   └── services/
│       ├── url_service.py      # Core business logic (create, redirect, analytics)
│       └── aggregation.py      # Background click aggregation (60s interval)
├── Dockerfile                  # Multi-stage build (builder → slim runtime)
├── docker-compose.yml          # web + db (Postgres 15) + redis (Redis 7)
├── requirements.txt            # Python dependencies
├── load_test.py                # Concurrent redirect load tester
├── load_test_result.txt        # Latest recorded load-test output
├── view_db.py                  # Quick DB inspection helper
├── .env.example                # Environment variable template
└── LICENSE                     # Project license
```

---

## Getting Started

### Prerequisites
- **Docker & Docker Compose** (recommended), or
- **Python 3.11+**, **PostgreSQL 15**, and **Redis 7** for local execution.

### Option 1 — Docker Compose (Recommended)

```bash
docker-compose up --build
```

Starts **PostgreSQL**, **Redis**, and the **API** on `http://localhost:8000` with health checks configured for all three services.

> **Note on Horizontal Scaling:** `docker-compose.yml` currently sets a fixed `container_name: shortener_web` and host port `8000:8000`. To run multiple `web` replicas (e.g., `docker-compose up --build --scale web=4`), remove `container_name`, expose a port range (`"8000-8003:8000"`) or place a reverse proxy (Nginx/Traefik) in front of `web`.

### Option 2 — Local Development

```bash
# 1. Create and activate a virtual environment
python -m venv venv
venv\Scripts\activate        # Windows (PowerShell / CMD)
# source venv/bin/activate   # macOS / Linux

# 2. Configure environment variables
cp .env.example .env         # Windows CMD: copy .env.example .env

# 3. Install dependencies
pip install -r requirements.txt

# 4. Start development server
uvicorn app.main:app --reload
```

Interactive Swagger UI is available at **[http://localhost:8000/docs](http://localhost:8000/docs)**.

---

## Configuration

| Variable | Description | Example (Local) | Docker Compose Default |
|---|---|---|---|
| `DATABASE_URL` | PostgreSQL connection string | `postgresql://postgres:postgres@localhost:5432/shortener` | `postgresql://postgres:postgres@db:5432/shortener` |
| `REDIS_URL` | Redis connection URL | `redis://localhost:6379/0` | `redis://redis:6379/0` |
| `BASE_URL` | Public base URL used in `short_url` | `http://localhost:8000` | `http://localhost:8000` |

---

## API Reference

### 1. Create Short URL
- **Endpoint:** `POST /v1/urls` *(legacy alias: `POST /shorten`)*
- **Rate Limit:** 10 requests/min per IP
- **Optional Header:** `Idempotency-Key: <uuid>`

```bash
curl -X POST http://localhost:8000/v1/urls \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: 550e8400-e29b-41d4-a716-446655440000" \
  -d '{
    "long_url": "https://www.google.com",
    "custom_alias": "my-google",
    "expires_at": "2026-12-31T23:59:59Z"
  }'
```

**Response (`201 Created`):**
```json
{
  "short_code": "my-google",
  "short_url": "http://localhost:8000/my-google",
  "created_at": "2026-06-19T11:06:21.257330Z"
}
```

### 2. Redirect (Hot Path)
- **Endpoint:** `GET /{short_code}`

```bash
curl -i http://localhost:8000/my-google
```

| Status | Meaning |
|---|---|
| `302` | Redirects to `long_url` and records a click event |
| `404` | Short code not found |
| `410` | URL has expired |

### 3. View Analytics
- **Endpoint:** `GET /v1/urls/{short_code}/analytics` *(legacy alias: `GET /analytics/{short_code}`)*

```bash
curl http://localhost:8000/v1/urls/my-google/analytics
```

**Response (`200 OK`):**
```json
{
  "short_code": "my-google",
  "total_clicks": 1000,
  "created_at": "2026-06-19T11:06:21.257330Z"
}
```
> `total_clicks` combines pre-computed `urls.click_count` with unprocessed rows in `click_events`.

### 4. Health Check
- **Endpoint:** `GET /health`

```bash
curl http://localhost:8000/health
```

| HTTP Status | `status` | Meaning |
|---|---|---|
| `200` | `healthy` | PostgreSQL and Redis are both operational |
| `200` | `degraded` | PostgreSQL is up, Redis is down (cache/distributed rate limit degraded) |
| `503` | `unhealthy` | PostgreSQL is down — remove instance from load balancer |

### Error Response Schema

All error responses use a unified JSON envelope:

```json
{
  "error": {
    "code": "NOT_FOUND",
    "message": "URL not found"
  }
}
```

| Error Code | HTTP Status | Description |
|---|---|---|
| `INVALID_URL` | `400` | Malformed URL or blocked scheme (`javascript:`, `data:`, `file:`) |
| `INVALID_ALIAS` | `400` | Custom alias does not match `[a-zA-Z0-9_-]` |
| `INVALID_INPUT` | `400` | General request validation failure |
| `NOT_FOUND` | `404` | Short code does not exist |
| `ALIAS_TAKEN` | `409` | Custom alias is already in use |
| `EXPIRED` | `410` | URL is past its `expires_at` timestamp |
| `TOO_MANY_REQUESTS` | `429` | Per-IP rate limit exceeded |
| `INTERNAL_SERVER_ERROR` | `500` | Unexpected server error |

---

## Database Schema

```text
┌─────────────────────────┐     ┌─────────────────────────┐
│         urls            │     │     click_events        │
├─────────────────────────┤     ├─────────────────────────┤
│ id (PK, BigInt, auto)   │     │ id (PK, BigInt, auto)   │
│ short_code (unique, idx)│     │ short_code (idx)        │
│ long_url                │     │ created_at (idx)        │
│ custom_alias (unique)   │     │ processed (idx, bool)   │
│ click_count (BigInt)    │     └─────────────────────────┘
│ expires_at              │         No FK — zero lock
│ created_at              │         contention on writes
└─────────────────────────┘

┌─────────────────────────┐
│   idempotency_keys      │
├─────────────────────────┤
│ key (PK, String)        │
│ response_body (JSON)    │
│ created_at              │
└─────────────────────────┘
```

Inspect stored records locally using:
```bash
python view_db.py
```

---

## Load Testing & Benchmarks

Run the concurrent redirect benchmark:
```bash
python load_test.py
```

Latest recorded run in [load_test_result.txt](load_test_result.txt):

| Metric | Value |
|---|---|
| **Total Requests** | 1,000 |
| **Concurrent Users** | 100 |
| **Success Rate** | 100.0% (0 failed) |
| **Throughput** | 43.31 req/s |
| **Latency (Min / Avg / Max)** | 2,035.77 ms / 2,194.79 ms / 4,040.90 ms |

---

## Production Readiness & Future Improvements

- **Database Migrations:** Introduce Alembic migrations for schema evolution instead of startup table creation.
- **Multi-Instance Scaling:** Add an Nginx/Traefik reverse proxy service in `docker-compose.yml` to load-balance across scaled `web` containers.
- **Observability:** Export Prometheus metrics (`/metrics`) for cache hit ratio, redirect p95/p99 latency, and background aggregation lag, plus structured JSON logging.
- **High-Throughput Analytics:** Offload `click_events` ingestion to Redis Streams / Kafka and partition `click_events` by time for multi-million daily clicks.
- **Automated Test Suite:** Add `pytest` unit & integration tests (covering idempotency, expiration, stampede lock, and Redis failover) in CI.

---

## License

This project is licensed under the terms in the [LICENSE](LICENSE) file.
