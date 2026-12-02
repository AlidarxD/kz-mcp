"""Per-client rate limiting for the HTTP transport.

Fixed one-minute windows counted with an atomic `INCR` + `EXPIRE` in Redis, so the limit holds
across replicas behind a load balancer; an in-process counter is used when Redis is not
configured or is unreachable (fail-open on the shared store, never on the limit itself).

The middleware runs *before* authentication: the client key is the SHA-256 fingerprint of the
bearer token when one is sent and the remote address otherwise. Requests with invalid tokens
are therefore limited too, which also slows down token guessing.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from typing import Protocol

import anyio
from redis.asyncio import Redis
from redis.exceptions import RedisError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from kz_mcp.auth import token_fingerprint

log = logging.getLogger(__name__)

WINDOW_S = 60


class Counter(Protocol):
    async def hit(self, key: str, window_s: int) -> int:
        """Increment the counter for `key` in the current window and return the new count."""


class MemoryCounter:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._counts: dict[str, tuple[int, int]] = {}
        self._lock = anyio.Lock()

    async def hit(self, key: str, window_s: int) -> int:
        window = int(self._clock() // window_s)
        async with self._lock:
            start, count = self._counts.get(key, (window, 0))
            count = count + 1 if start == window else 1
            self._counts[key] = (window, count)
            if len(self._counts) > 10_000:  # drop finished windows
                self._counts = {k: v for k, v in self._counts.items() if v[0] == window}
            return count


class RedisCounter:
    def __init__(
        self,
        redis: Redis,
        prefix: str,
        fallback: MemoryCounter | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = redis
        self._prefix = prefix
        self._fallback = fallback or MemoryCounter(clock)
        self._clock = clock

    async def hit(self, key: str, window_s: int) -> int:
        window = int(self._clock() // window_s)
        rkey = f"{self._prefix}rl:{key}:{window}"
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.incr(rkey)
                pipe.expire(rkey, window_s + 5)
                count, _ = await pipe.execute()
            return int(count)
        except (RedisError, OSError) as exc:
            log.warning("rate limit store unavailable, counting in process: %s", exc)
            return await self._fallback.hit(key, window_s)


def client_key(scope: Scope) -> str:
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            scheme, _, token = value.decode("latin-1").partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return "t:" + token_fingerprint(token.strip())
    client = scope.get("client")
    return "ip:" + (client[0] if client else "unknown")


class RateLimitMiddleware:
    """Answers 429 with `Retry-After` and `RateLimit-*` headers once a client exceeds the
    per-minute budget. Only requests under `paths` are counted (metadata and health checks
    are free)."""

    def __init__(
        self,
        app: ASGIApp,
        counter: Counter,
        per_minute: int,
        paths: tuple[str, ...],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.app = app
        self.counter = counter
        self.limit = per_minute
        self.paths = paths
        self.clock = clock

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or self.limit <= 0
            or not scope["path"].startswith(self.paths)
            or scope["method"] == "OPTIONS"
        ):
            await self.app(scope, receive, send)
            return

        count = await self.counter.hit(client_key(scope), WINDOW_S)
        remaining = max(self.limit - count, 0)
        reset = WINDOW_S - int(self.clock()) % WINDOW_S
        headers = [
            (b"ratelimit-limit", str(self.limit).encode()),
            (b"ratelimit-remaining", str(remaining).encode()),
            (b"ratelimit-reset", str(reset).encode()),
        ]
        if count > self.limit:
            await _reject(send, headers, reset)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", []), *headers]}
            await send(message)

        await self.app(scope, receive, send_with_headers)


async def _reject(send: Send, headers: list[tuple[bytes, bytes]], retry_after: int) -> None:
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32000, "message": "Rate limit exceeded, retry later"},
        }
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 429,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                (b"retry-after", str(max(1, math.ceil(retry_after))).encode()),
                *headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def build_counter(redis_url: str | None, prefix: str) -> Counter:
    if redis_url:
        return RedisCounter(Redis.from_url(redis_url), prefix)
    return MemoryCounter()
