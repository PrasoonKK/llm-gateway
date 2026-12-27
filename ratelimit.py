"""The rate limit: each API key has a jar of tokens, and every message takes one out.

The jar holds one minute's worth and refills steadily. An empty jar means "slow down".
"""
import time
from datetime import datetime, timezone

import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from breaker import Breaker

# Redis runs this whole script as one step, so two messages can never take the same token.
# It also uses Redis's own clock, so gateways whose clocks differ still agree.
TAKE_TOKEN = """
local limit = tonumber(ARGV[1])
local time = redis.call('TIME')
local now = time[1] + time[2] / 1000000

local jar = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = tonumber(jar[1]) or limit
local at = tonumber(jar[2]) or now
tokens = math.min(limit, tokens + math.max(0, now - at) * limit / 60)

local wait = 0
if tokens >= 1 then
    tokens = tokens - 1
else
    wait = (1 - tokens) * 60 / limit
end

redis.call('HSET', KEYS[1], 'tokens', string.format('%.6f', tokens), 'at', string.format('%.6f', now))
redis.call('EXPIRE', KEYS[1], 61)  -- an unused jar is full again by then, so forget it
return string.format('%.6f', wait)
"""


class RateLimiter:
    def __init__(self, redis_url: str):
        # Free Redis plans allow 50 connections. When all of ours are busy, wait briefly for one.
        pool = redis.BlockingConnectionPool.from_url(
            redis_url, max_connections=40, timeout=0.5,
            socket_connect_timeout=0.5, socket_timeout=0.5, retry=Retry(NoBackoff(), 0),
        )
        self.redis = redis.Redis.from_pool(pool)
        self.script = self.redis.register_script(TAKE_TOKEN)
        self.breaker = Breaker()  # so a dead Redis does not slow down every message
        self.jars = {}  # only used while Redis is down: key id -> (tokens, time)

    async def take(self, key_id: int, limit: int) -> float:
        """Take one token. Returns 0 if there was one, or how many seconds until there is."""
        if self.breaker.allow():
            try:
                wait = float(await self.script(keys=[f"limit:{key_id}"], args=[limit]))
                self.breaker.worked()
                return wait
            except (redis.RedisError, OSError):
                self.breaker.failed()
        return self.take_from_memory(key_id, limit)

    async def count_today(self, name: str) -> int:
        """Add one to today's count and return it. Raises an error when Redis is down."""
        key = f"today:{name}:{datetime.now(timezone.utc):%Y-%m-%d}"
        count = await self.redis.incr(key)
        await self.redis.expire(key, 86_400)
        return count

    def take_from_memory(self, key_id: int, limit: int) -> float:
        """The same sums without Redis. Each gateway then counts alone, so the limit is per gateway."""
        now = time.monotonic()
        tokens, at = self.jars.get(key_id, (limit, now))
        tokens = min(limit, tokens + (now - at) * limit / 60)
        allowed = tokens >= 1
        self.jars[key_id] = (tokens - allowed, now)
        return 0 if allowed else (1 - tokens) * 60 / limit
