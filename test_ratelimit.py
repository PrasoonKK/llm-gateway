import asyncio
import time

import pytest

import keys
from ratelimit import RateLimiter

DEAD_REDIS = "redis://127.0.0.1:1/0"


def test_100_at_once_on_two_gateways_cannot_beat_the_limit(redis_url):
    async def go():
        gateways = [RateLimiter(redis_url), RateLimiter(redis_url)]
        waits = await asyncio.gather(*(gateways[i % 2].take(1, 10) for i in range(100)))
        for g in gateways:
            await g.redis.aclose()
            assert g.jars == {}  # Redis did the counting
        return waits

    assert asyncio.run(go()).count(0) == 10


@pytest.mark.parametrize("use_redis", [True, False])
def test_jar_refills_and_the_wait_is_right(redis_url, use_redis):
    async def go():
        limiter = RateLimiter(redis_url if use_redis else DEAD_REDIS)
        limiter.breaker.failures = 0 if use_redis else 99
        limiter.breaker.rest_until = 0 if use_redis else float("inf")
        limit = 300  # five tokens a second
        while not (wait := await limiter.take(1, limit)):
            pass
        assert 0 < wait <= 0.2
        await asyncio.sleep(wait + 0.02)
        assert await limiter.take(1, limit) == 0
        await limiter.redis.aclose()

    asyncio.run(go())


def test_each_key_has_its_own_jar(redis_url):
    async def go():
        limiter = RateLimiter(redis_url)
        assert await limiter.take(1, 1) == 0
        assert await limiter.take(1, 1) > 0
        assert await limiter.take(2, 1) == 0
        await limiter.redis.aclose()

    asyncio.run(go())


def test_still_limits_when_redis_is_down():
    async def go():
        limiter = RateLimiter(DEAD_REDIS)
        for _ in range(3):  # after these it stops trying Redis for a while
            await limiter.take(1, 5)
        start = time.monotonic()
        waits = [await limiter.take(1, 5) for _ in range(10)]
        assert time.monotonic() - start < 0.2
        return waits

    assert asyncio.run(go()).count(0) == 2


def test_gateway_says_slow_down(gateway):
    key = gateway.portal.call(keys.create, "test", "client", 2)["key"]

    def send():
        body = {"model": "nope", "messages": [{"role": "user", "content": "x"}]}
        return gateway.post("/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {key}"})

    assert [send().status_code for _ in range(3)] == [400, 400, 429]
    refused = send()
    assert 1 <= int(refused.headers["retry-after"]) <= 30
    assert "2 a minute" in refused.json()["error"]["message"]
