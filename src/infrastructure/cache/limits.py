from secrets import token_hex

from redis.asyncio import Redis

from src.config import settings

RATE_LIMIT_SCRIPT = """
local key = KEYS[1]
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
if redis.call('TYPE', key).ok ~= 'zset' then
    redis.call('DEL', key)
end
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key) + 1
if count <= limit and ARGV[4] == '1' then
    redis.call('ZADD', key, now, now .. ':' .. ARGV[3])
end
redis.call('PEXPIRE', key, window)
local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')[2]
local retry = window
if oldest then
    retry = tonumber(oldest) + window - now
end
return {count, math.ceil(retry / 1000)}
"""


class RateLimitStore:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._script = redis.register_script(RATE_LIMIT_SCRIPT)
        self._prefix = f"{settings.redis.PREFIX}:{settings.rate_limit.PREFIX}"

    async def hit(
        self, key: str, limit: int, window: int, record: bool = True
    ) -> tuple[int, int]:
        count, retry_after = await self._script(
            keys=[f"{self._prefix}:{key}"],
            args=[window * 1000, limit, token_hex(8), int(record)],
        )
        return int(count), int(retry_after)

    async def claim_once(self, key: str, ttl: int) -> bool:
        return bool(
            await self._redis.set(f"{self._prefix}:{key}", 1, nx=True, ex=max(ttl, 1))
        )

    async def locked_for(self, key: str) -> int:
        left = await self._redis.pttl(f"{self._prefix}:{key}:lock")
        return -(-left // 1000) if left > 0 else 0

    async def fail(self, key: str, limit: int, lock: int, ttl: int) -> bool:
        counter = f"{self._prefix}:{key}"
        failed = await self._redis.incr(counter)
        await self._redis.expire(counter, ttl)
        if failed < limit:
            return False
        await self._redis.delete(counter)
        await self._redis.set(f"{counter}:lock", 1, ex=lock)
        return True

    async def backoff(self, key: str, free: int, cap: int, ttl: int) -> int:
        counter = f"{self._prefix}:{key}"
        failed = await self._redis.incr(counter)
        await self._redis.expire(counter, ttl)
        if failed <= free:
            return 0
        delay = min(2 ** (failed - free), cap)
        await self._redis.set(f"{counter}:lock", 1, ex=delay)
        return delay
