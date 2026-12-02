from __future__ import annotations

import fakeredis
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from kz_mcp.ratelimit import MemoryCounter, RedisCounter, client_key

pytestmark = pytest.mark.anyio


class Clock:
    def __init__(self, t: float = 1_000_020.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


async def test_memory_counter_resets_each_window() -> None:
    clock = Clock()
    c = MemoryCounter(clock)
    assert [await c.hit("a", 60) for _ in range(3)] == [1, 2, 3]
    assert await c.hit("b", 60) == 1
    clock.t += 60
    assert await c.hit("a", 60) == 1


async def test_redis_counter_is_shared_between_instances() -> None:
    server = fakeredis.FakeServer()
    clock = Clock()
    a = RedisCounter(fakeredis.FakeAsyncRedis(server=server), "t:", clock=clock)
    b = RedisCounter(fakeredis.FakeAsyncRedis(server=server), "t:", clock=clock)
    assert await a.hit("k", 60) == 1
    assert await b.hit("k", 60) == 2  # another replica sees the same budget
    redis = fakeredis.FakeAsyncRedis(server=server)
    key = next(iter(await redis.keys("t:rl:*")))
    assert 0 < await redis.ttl(key) <= 65


async def test_redis_outage_falls_back_to_process_counter() -> None:
    server = fakeredis.FakeServer()
    server.connected = False
    c = RedisCounter(fakeredis.FakeAsyncRedis(server=server), "t:", clock=Clock())
    assert [await c.hit("k", 60) for _ in range(2)] == [1, 2]


async def test_redis_errors_are_caught() -> None:
    class Broken(fakeredis.FakeAsyncRedis):
        def pipeline(self, *a: object, **kw: object) -> object:
            raise RedisConnectionError("down")

    c = RedisCounter(Broken(), "t:", clock=Clock())
    assert await c.hit("k", 60) == 1


def test_client_key_prefers_token_fingerprint_over_address() -> None:
    scope = {"headers": [(b"authorization", b"Bearer secret-token")], "client": ("1.2.3.4", 5)}
    key = client_key(scope)
    assert key.startswith("t:") and "secret" not in key
    assert client_key({"headers": [], "client": ("1.2.3.4", 5)}) == "ip:1.2.3.4"
    assert (
        client_key({"headers": [(b"authorization", b"Basic xyz")], "client": None}) == "ip:unknown"
    )
