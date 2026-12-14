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
local hits = tonumber(ARGV[5] or '1')
local count = redis.call('ZCARD', key) + hits
if count <= limit and ARGV[4] == '1' then
    for i = 1, hits do
        redis.call('ZADD', key, now, now .. ':' .. ARGV[3] .. ':' .. i)
    end
end
redis.call('PEXPIRE', key, window)
local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')[2]
local retry = window
if oldest then
    retry = tonumber(oldest) + window - now
end
return {count, math.ceil(retry / 1000)}
"""

VOLUME_SCRIPT = """
local key = KEYS[1]
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local size = tonumber(ARGV[3])
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local items = redis.call('ZRANGE', key, 0, -1, 'WITHSCORES')
local used = 0
for i = 1, #items, 2 do
    used = used + tonumber(string.match(items[i], ':(%d+)$'))
end
if ARGV[5] == '1' then
    if size > 0 then
        redis.call('ZADD', key, now, ARGV[4] .. ':' .. size)
        redis.call('PEXPIRE', key, window)
    end
    return {1, used + size, 0}
end
if used + math.max(size, 1) > limit then
    local retry = window
    local freed = 0
    for i = 1, #items, 2 do
        freed = freed + tonumber(string.match(items[i], ':(%d+)$'))
        if used - freed + math.max(size, 1) <= limit then
            retry = tonumber(items[i + 1]) + window - now
            break
        end
    end
    return {0, used, math.ceil(retry / 1000)}
end
return {1, used, 0}
"""

TAKE_SCRIPT = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local wait = 0
for i, key in ipairs(KEYS) do
    local window = tonumber(ARGV[i * 3 - 2])
    local limit = tonumber(ARGV[i * 3 - 1])
    local hits = tonumber(ARGV[i * 3])
    redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
    local used = redis.call('ZCARD', key)
    if used + hits > limit then
        local oldest = redis.call('ZRANGE', key, used + hits - limit - 1, used + hits - limit - 1, 'WITHSCORES')[2]
        local retry = window
        if oldest then retry = tonumber(oldest) + window - now end
        wait = math.max(wait, retry)
    end
end
if wait > 0 or ARGV[#ARGV] ~= '1' then return math.ceil(wait / 1000) end
for i, key in ipairs(KEYS) do
    local window = tonumber(ARGV[i * 3 - 2])
    for n = 1, tonumber(ARGV[i * 3]) do
        redis.call('ZADD', key, now, now .. ':' .. ARGV[#ARGV - 1] .. ':' .. n)
    end
    redis.call('PEXPIRE', key, window)
end
return 0
"""


class RateLimitStore:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._script = redis.register_script(RATE_LIMIT_SCRIPT)
        self._volume = redis.register_script(VOLUME_SCRIPT)
        self._take = redis.register_script(TAKE_SCRIPT)
        self._prefix = f"{settings.redis.PREFIX}:{settings.rate_limit.PREFIX}"

    async def hit(
        self, key: str, limit: int, window: int, record: bool = True, hits: int = 1
    ) -> tuple[int, int]:
        count, retry_after = await self._script(
            keys=[f"{self._prefix}:{key}"],
            args=[window * 1000, limit, token_hex(8), int(record), max(hits, 1)],
        )
        return int(count), int(retry_after)

    async def take(
        self, rules: list[tuple[str, int, int, int]], record: bool = True
    ) -> int:
        args = [
            value
            for _, limit, window, hits in rules
            for value in (window * 1000, limit, hits)
        ]
        return int(
            await self._take(
                keys=[f"{self._prefix}:{key}" for key, *_ in rules],
                args=[*args, token_hex(8), int(record)],
            )
        )

    async def volume(
        self, key: str, size: int, limit: int, window: int, record: bool = False
    ) -> tuple[bool, int, int]:
        allowed, used, retry_after = await self._volume(
            keys=[f"{self._prefix}:{key}"],
            args=[window * 1000, limit, size, token_hex(8), int(record)],
        )
        return bool(allowed), int(used), int(retry_after)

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
