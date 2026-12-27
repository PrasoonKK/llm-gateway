"""The cache: when the same key asks exactly the same thing again, reuse the saved answer."""
import hashlib
import json

import redis.asyncio as redis

from breaker import Breaker

KEEP = 3600  # seconds until a saved answer is thrown away


def can_cache(body: dict) -> bool:
    # Above temperature 0 the app wants varied answers. Streamed answers are not saved.
    return body.get("temperature") == 0 and not body.get("stream")


def cache_key(key_id: int, body: dict) -> str:
    """Same API key and same request give the same name. Any difference gives another one."""
    request = json.dumps(body, sort_keys=True)
    return f"cache:{key_id}:{hashlib.sha256(request.encode()).hexdigest()}"


class Cache:
    """If Redis is down, nothing is saved or found, and the gateway simply asks a provider."""

    def __init__(self, client: redis.Redis, breaker: Breaker):
        self.redis = client
        self.breaker = breaker

    async def get(self, key: str):
        """The saved (provider, answer), or None."""
        saved = await self.ask_redis(lambda: self.redis.get(key))
        if saved is None:
            return None
        provider, _, answer = saved.partition(b"\n")
        return provider.decode(), answer

    async def save(self, key: str, provider: str, answer: bytes):
        await self.ask_redis(lambda: self.redis.set(key, provider.encode() + b"\n" + answer, ex=KEEP))

    async def ask_redis(self, command):
        if not self.breaker.allow():
            return None
        try:
            result = await command()
            self.breaker.worked()
            return result
        except (redis.RedisError, OSError):
            self.breaker.failed()
            return None
