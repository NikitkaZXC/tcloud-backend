import asyncio
import base64
import json
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID, uuid4

from loguru import logger
from redis.asyncio import Redis

from src.config import settings
from src.infrastructure.enums import UploadQueue

QUEUES = [queue.value for queue in UploadQueue]
ACTIVITY_TTL = 5
ACTIVITY_TAIL = 1
ACTIVITY_REFRESH = 1
ACTIVITY_KINDS = ("read", "write")
CLAIM_BUSY = 2
BUSY_BEATS = 3

TAKE_SLOT = """
local now = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
    return 0
end
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[3]), ARGV[4])
redis.call('PEXPIRE', KEYS[1], math.floor(tonumber(ARGV[3]) * 1000))
return 1
"""

UNLOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

REFRESH_DAV_LOCK = """
local value = redis.call('GET', KEYS[1])
if value and cjson.decode(value).token == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

DROP_DAV_LOCK = """
local value = redis.call('GET', KEYS[1])
if value and cjson.decode(value).token == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

RENEW = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 0
"""
RENEW_TASK = """
local now, ttl = tonumber(ARGV[2]), tonumber(ARGV[3])
if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('EXPIRE', KEYS[1], ttl) end
for _, key in ipairs({KEYS[2], KEYS[3]}) do
    if redis.call('ZSCORE', key, ARGV[1]) then redis.call('ZADD', key, now, ARGV[1]) end
end
local parked = redis.call('ZSCORE', KEYS[4], ARGV[1])
if parked and tonumber(parked) > now + tonumber(ARGV[4]) then
    redis.call('ZADD', KEYS[4], now + ttl, ARGV[1])
end
if redis.call('ZSCORE', KEYS[5], ARGV[1]) then redis.call('ZADD', KEYS[5], now + ttl, ARGV[1]) end
return 1
"""
PARKED_AFTER = 60
JOB_TTL = 120
DISK_LOCK_TTL_MS = 5000
DISK_LOCK_WAIT = 10
DISK_LOCK_POLL = 0.02


FINISHED = "local finished = {done = true, failed = true, cancelled = true}\n"

FIELD = """
local function field(name)
    local raw = redis.call('HGET', KEYS[1], name)
    if not raw then return nil end
    local value = cjson.decode(raw)
    if value == cjson.null then return nil end
    return value
end
local function waiting_queue()
    local waiting = field('waiting')
    if waiting and string.sub(waiting.reason, 1, 6) == 'queue:' then
        return string.sub(waiting.reason, 7)
    end
    return nil
end
"""

CLAIM = FINISHED + FIELD + """
if redis.call('EXISTS', KEYS[1]) == 0 then return 0 end
if (field('generation') or 0) ~= tonumber(ARGV[2]) then return 0 end
if finished[field('status')] then return 0 end
local claimed = field('claimed')
if ARGV[3] == '2' then
    if claimed ~= ARGV[1] then return 0 end
    local waiting = waiting_queue()
    if waiting and waiting ~= ARGV[1] then return 0 end
end
if claimed == ARGV[1] then
    if ARGV[3] == '0' then return 0 end
    if (field('beat_at') or 0) > tonumber(ARGV[5]) then return 2 end
end
redis.call('HSET', KEYS[1], 'claimed', cjson.encode(ARGV[1]),
    'status', cjson.encode('running'), 'waiting', 'null')
redis.call('ZREM', KEYS[2], ARGV[4])
return 1
"""

REQUEUE = FINISHED + FIELD + """
if redis.call('EXISTS', KEYS[1]) == 0 or finished[field('status')] then return nil end
local queue = waiting_queue()
if not queue or field('claimed') == queue then return nil end
local generation = (field('generation') or 0) + 1
redis.call('HSET', KEYS[1], 'generation', generation,
    'priority', cjson.encode(ARGV[1]), 'priority_level', ARGV[2])
return {generation, queue}
"""

CANCEL = FINISHED + FIELD + """
local HELD = {torrent = true, torrent_files = true, send_quota = true}
if redis.call('EXISTS', KEYS[1]) == 0 then return 'missing' end
if finished[field('status')] then return 'finished' end
redis.call('HSET', KEYS[1], 'cancel', 'true')
local queue = waiting_queue()
local waiting = field('waiting')
local held = waiting and HELD[waiting.reason]
if (queue and field('claimed') ~= queue) or held then
    redis.call('HSET', KEYS[1], 'status', cjson.encode('cancelled'), 'waiting', 'null',
        'error', cjson.encode({code = 'cancelled', message = 'task was cancelled'}))
    return 'cancelled'
end
return 'running'
"""


DISK_SLOT = """
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then return 1 end
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[3])
local limit = tonumber(ARGV[2])
if limit > 0 and redis.call('ZCARD', KEYS[1]) >= limit then return 0 end
redis.call('ZADD', KEYS[1], ARGV[4], ARGV[1])
return 1
"""

RESERVED = """
local dead = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[1])
for _, owner in ipairs(dead) do redis.call('HDEL', KEYS[1], owner) end
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', ARGV[1])
local total = 0
local rows = redis.call('HGETALL', KEYS[1])
for i = 1, #rows, 2 do
    if rows[i] ~= ARGV[2] then total = total + tonumber(rows[i + 1]) end
end
return total
"""

USAGE = """
local dead = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[1])
for _, owner in ipairs(dead) do redis.call('HDEL', KEYS[1], owner) end
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', ARGV[1])
local found = {}
local rows = redis.call('HGETALL', KEYS[1])
for i = 1, #rows, 2 do
    local user, size = string.match(rows[i + 1], '^(.*):(%d+)$')
    if user == ARGV[2] then
        table.insert(found, rows[i])
        table.insert(found, size)
    end
end
return found
"""

KEEP_THUMB = """
local now, ttl, cap = tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4])
local size = string.len(ARGV[1])
if size > cap then return 0 end
local total = tonumber(redis.call('GET', KEYS[3]) or '0')
local function drop(member)
    total = total - tonumber(redis.call('HGET', KEYS[2], member) or '0')
    redis.call('HDEL', KEYS[2], member)
    redis.call('ZREM', KEYS[1], member)
    redis.call('DEL', member)
end
for _, member in ipairs(redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now - ttl)) do
    drop(member)
end
if redis.call('ZSCORE', KEYS[1], KEYS[4]) then drop(KEYS[4]) end
while total + size > cap do
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0)[1]
    if not oldest then total = 0 break end
    drop(oldest)
end
redis.call('SET', KEYS[4], ARGV[1], 'EX', ttl)
redis.call('ZADD', KEYS[1], now, KEYS[4])
redis.call('HSET', KEYS[2], KEYS[4], size)
redis.call('SET', KEYS[3], total + size)
return 1
"""

UNPARK = """
redis.call('ZREM', KEYS[1], ARGV[1])
if redis.call('ZCARD', KEYS[1]) == 0 then redis.call('SREM', KEYS[2], ARGV[2]) end
"""

DROP_FINISHED = FIELD + """
local status = field('status')
for i = 2, #ARGV do
    if status == ARGV[i] then
        redis.call('DEL', KEYS[1])
        redis.call('ZREM', KEYS[2], ARGV[1])
        if KEYS[3] then redis.call('LREM', KEYS[3], 0, ARGV[1]) end
        return 1
    end
end
return 0
"""


def encode(value) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


class TaskStore:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._prefix = settings.redis.PREFIX
        self._scripts: dict[str, object] = {}

    async def _run(self, source: str, keys: list[str], *args):
        script = self._scripts.get(source)
        if script is None:
            script = self._scripts[source] = self._redis.register_script(source)
        return await script(keys=keys, args=args)

    def _key(self, *parts: object) -> str:
        return ":".join((self._prefix, *(str(part) for part in parts)))

    async def ping(self) -> bool:
        try:
            return bool(await self._redis.ping())
        except Exception:
            return False

    async def create(self, task: dict) -> None:
        now = datetime.now(UTC)
        task = {**task, "created_at": now, "updated_at": now}
        key = self._key("task", task["id"])
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hset(
                key, mapping={name: encode(value) for name, value in task.items()}
            )
            pipe.expire(key, settings.upload.TASK_TTL)
            if task.get("user_id"):
                owned = self._key("user_tasks", task["user_id"])
                pipe.zadd(owned, {str(task["id"]): now.timestamp()})
                pipe.expire(owned, settings.upload.TASK_TTL)
            if task.get("batch_id"):
                batch = self._key("batch", task["batch_id"])
                pipe.rpush(batch, str(task["id"]))
                pipe.expire(batch, settings.upload.TASK_TTL)
            await pipe.execute()

    async def update(self, task_id: UUID, **values) -> None:
        values["updated_at"] = datetime.now(UTC)
        key = self._key("task", task_id)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hset(
                key, mapping={name: encode(value) for name, value in values.items()}
            )
            pipe.expire(key, settings.upload.TASK_TTL)
            await pipe.execute()

    async def get(
        self, task_id: UUID | str, fields: tuple[str, ...] | None = None
    ) -> dict | None:
        found = await self.get_many([str(task_id)], fields)
        return found[0] if found else None

    async def get_many(
        self, task_ids: list[str], fields: tuple[str, ...] | None = None
    ) -> list[dict]:
        async with self._redis.pipeline(transaction=False) as pipe:
            for task_id in task_ids:
                key = self._key("task", task_id)
                if fields:
                    pipe.hmget(key, ["id", *fields])
                else:
                    pipe.hgetall(key)
            rows = await pipe.execute()
        if fields:
            rows = [
                dict(zip(["id", *fields], row)) if row[0] is not None else {}
                for row in rows
            ]
        return [
            {
                name: json.loads(value)
                for name, value in row.items()
                if value is not None
            }
            for row in rows
            if row
        ]

    async def statuses(self, user_id: UUID) -> list[str]:
        key = self._key("user_tasks", user_id)
        await self._redis.zremrangebyscore(
            key, "-inf", time.time() - settings.upload.TASK_TTL
        )
        task_ids = await self._redis.zrange(key, 0, -1)
        async with self._redis.pipeline(transaction=False) as pipe:
            for task_id in task_ids:
                pipe.hget(self._key("task", task_id), "status")
            rows = await pipe.execute()
        gone = [task_id for task_id, row in zip(task_ids, rows) if row is None]
        if gone:
            await self._redis.zrem(key, *gone)
        return [json.loads(row) for row in rows if row is not None]

    async def user_task_ids(self, user_id: UUID | str) -> list[str]:
        return await self._redis.zrange(self._key("user_tasks", user_id), 0, -1)

    async def user_ids(self) -> list[str]:
        pattern = self._key("user_tasks", "*")
        return [
            key.rpartition(":")[2]
            async for key in self._redis.scan_iter(match=pattern, count=1000)
        ]

    async def drop_finished(self, task: dict, statuses: list[str]) -> bool:
        keys = [self._key("task", task["id"]), self._key("user_tasks", task["user_id"])]
        if task.get("batch_id"):
            keys.append(self._key("batch", task["batch_id"]))
        return bool(await self._run(DROP_FINISHED, keys, task["id"], *statuses))

    async def batch(self, batch_id: UUID) -> list[str]:
        return await self._redis.lrange(self._key("batch", batch_id), 0, -1)

    async def claim(
        self,
        task_id: UUID,
        queue: str,
        generation: int,
        redelivered: bool,
        waited: bool = False,
    ) -> int:
        return int(
            await self._run(
                CLAIM,
                [self._key("task", task_id), self._key("waiting", queue)],
                queue,
                generation,
                2 if waited else int(redelivered),
                str(task_id),
                time.time() - settings.upload.HEARTBEAT_INTERVAL * BUSY_BEATS,
            )
        )

    async def requeue(
        self, task_id: UUID, priority: str, level: int
    ) -> tuple[int, str] | None:
        result = await self._run(REQUEUE, [self._key("task", task_id)], priority, level)
        return (int(result[0]), result[1]) if result else None

    async def cancel(self, task_id: UUID) -> str:
        return await self._run(CANCEL, [self._key("task", task_id)])

    async def cancel_requested(self, task_id: UUID | str) -> bool:
        return await self._redis.hget(self._key("task", task_id), "cancel") == "true"

    async def lock_path(self, path: str, task_id: UUID) -> bool:
        return bool(
            await self._redis.set(
                self._key("path", path),
                str(task_id),
                nx=True,
                ex=settings.upload.LOCK_TTL,
            )
        )

    async def path_locked(self, path: str) -> bool:
        return bool(await self._redis.exists(self._key("path", path)))

    async def storage_busy(self, storage_id: UUID) -> bool:
        return await self.busy_below(f"tcloud/{storage_id}")

    async def busy_below(self, path: str) -> bool:
        escaped = re.sub(r"([*?\[\]\\])", r"\\\1", path)
        pattern = self._key("path", f"{escaped}/*")
        async for _ in self._redis.scan_iter(match=pattern, count=1000):
            return True
        return False

    async def unlock_path(self, path: str, task_id: UUID) -> None:
        await self._run(UNLOCK, [self._key("path", path)], str(task_id))

    async def hold_job(self, name: str, owner: str) -> bool:
        key = self._key("job", name)
        if await self._redis.set(key, owner, nx=True, ex=JOB_TTL):
            return True
        return bool(await self._run(RENEW, [key], owner, JOB_TTL))

    async def release_job(self, name: str, owner: str) -> None:
        await self._run(UNLOCK, [self._key("job", name)], owner)

    async def _keep_job(self, name: str, owner: str) -> None:
        while True:
            await asyncio.sleep(JOB_TTL / 4)
            await self.hold_job(name, owner)

    @asynccontextmanager
    async def holding(self, name: str) -> AsyncIterator[bool]:
        owner = uuid4().hex
        if not await self.hold_job(name, owner):
            yield False
            return
        keep = asyncio.create_task(self._keep_job(name, owner))
        try:
            yield True
        finally:
            keep.cancel()
            await asyncio.shield(self.release_job(name, owner))

    @asynccontextmanager
    async def disk_lock(self) -> AsyncIterator[None]:
        key, owner = self._key("job", "disk"), uuid4().hex
        deadline = time.monotonic() + DISK_LOCK_WAIT
        while not await self._redis.set(key, owner, nx=True, px=DISK_LOCK_TTL_MS):
            if time.monotonic() > deadline:
                logger.warning("Disk check lock is still busy, checking without it")
                break
            await asyncio.sleep(DISK_LOCK_POLL)
        try:
            yield
        finally:
            await asyncio.shield(self._run(UNLOCK, [key], owner))

    async def save_session(self, session: dict) -> None:
        task = session["task"]
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.set(
                self._key("upload_session", task["id"]),
                encode(session),
                ex=2 * settings.upload.SESSION_TTL,
            )
            pipe.zadd(
                self._key("upload_sessions"), {str(task["id"]): session["expires_at"]}
            )
            owner = self._key("user_sessions", task["user_id"])
            pipe.zadd(owner, {str(task["id"]): session["expires_at"]})
            pipe.expire(owner, 2 * settings.upload.SESSION_TTL)
            pipe.expire(self._key("path", task["path"]), settings.upload.LOCK_TTL)
            pipe.zadd(self._key("disk"), {str(task["id"]): time.time()}, xx=True)
            await pipe.execute()

    async def get_session(self, session_id: UUID | str) -> dict | None:
        value = await self._redis.get(self._key("upload_session", session_id))
        return None if value is None else json.loads(value)

    async def sessions(self) -> list[tuple[str, float, dict | None]]:
        expiry = await self._redis.zrange(
            self._key("upload_sessions"), 0, -1, withscores=True
        )
        if not expiry:
            return []
        values = await self._redis.mget(
            [self._key("upload_session", item) for item, _ in expiry]
        )
        return [
            (item, until, None if value is None else json.loads(value))
            for (item, until), value in zip(expiry, values)
        ]

    async def user_sessions(
        self, user_id: UUID | str
    ) -> list[tuple[str, float, dict | None]]:
        key = self._key("user_sessions", user_id)
        await self._redis.zremrangebyscore(key, "-inf", time.time())
        expiry = await self._redis.zrange(key, 0, -1, withscores=True)
        if not expiry:
            return []
        values = await self._redis.mget(
            [self._key("upload_session", item) for item, _ in expiry]
        )
        return [
            (item, until, json.loads(value))
            for (item, until), value in zip(expiry, values)
            if value is not None
        ]

    async def session_bytes(self, exclude: UUID | str | None = None) -> int:
        ids = [
            item
            for item in await self._redis.zrangebyscore(
                self._key("upload_sessions"), time.time(), "+inf"
            )
            if item != str(exclude)
        ]
        if not ids:
            return 0
        values = await self._redis.mget(
            [self._key("upload_session", item) for item in ids]
        )
        return sum(
            session["task"]["bytes_total"]
            * (2 if session["task"]["params"]["encrypt"] else 1)
            - session["offset"]
            for session in map(json.loads, filter(None, values))
        )

    async def user_disk(self, user_id: UUID | str) -> tuple[int, int]:
        now, owner = time.time(), str(user_id)
        sessions = [session for _, _, session in await self.user_sessions(owner)]
        held = sum(
            session["task"]["bytes_total"]
            * (2 if session["task"]["params"]["encrypt"] else 1)
            for session in sessions
        )
        found = await self._run(
            USAGE,
            [self._key("disk", "usage"), self._key("disk", "usage", "exp")],
            now,
            owner,
        )
        usage = {task: int(size) for task, size in zip(found[::2], found[1::2])}
        tasks = set(await self._redis.zrange(self._key("user_tasks", owner), 0, -1))
        live = set(
            await self._redis.zrangebyscore(
                self._key("disk", "reserved", "exp"), now, "+inf"
            )
        )
        mine = sorted(tasks & live)
        if mine:
            values = await self._redis.hmget(self._key("disk", "reserved"), mine)
            for task, value in zip(mine, values):
                usage[task] = max(usage.get(task, 0), int(value or 0))
        return len(sessions), held + sum(usage.values())

    async def use_disk(
        self, owner: UUID | str, user_id: UUID | str | None, size: int, ttl: float
    ) -> None:
        if not user_id:
            return
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hset(self._key("disk", "usage"), str(owner), f"{user_id}:{size}")
            pipe.zadd(
                self._key("disk", "usage", "exp"), {str(owner): time.time() + ttl}
            )
            await pipe.execute()

    async def reserve_disk(self, owner: str, size: int, ttl: float) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hset(self._key("disk", "reserved"), owner, size)
            pipe.zadd(self._key("disk", "reserved", "exp"), {owner: time.time() + ttl})
            await pipe.execute()

    async def drop_disk(self, owner: UUID | str) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hdel(self._key("disk", "reserved"), str(owner))
            pipe.zrem(self._key("disk", "reserved", "exp"), str(owner))
            await pipe.execute()

    async def reserved_bytes(self, exclude: UUID | str | None = None) -> int:
        return int(
            await self._run(
                RESERVED,
                [self._key("disk", "reserved"), self._key("disk", "reserved", "exp")],
                time.time(),
                str(exclude),
            )
        )

    async def drop_session(
        self, session_id: UUID | str, user_id: UUID | str | None = None
    ) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.delete(self._key("upload_session", session_id))
            pipe.zrem(self._key("upload_sessions"), str(session_id))
            if user_id:
                pipe.zrem(self._key("user_sessions", user_id), str(session_id))
            await pipe.execute()

    async def renew(self, task_id: UUID | str, path: str) -> None:
        await self._run(
            RENEW_TASK,
            [
                self._key("path", path),
                self._key("active"),
                self._key("disk"),
                self._key("disk", "reserved", "exp"),
                self._key("disk", "usage", "exp"),
            ],
            str(task_id),
            time.time(),
            settings.upload.LOCK_TTL,
            PARKED_AFTER,
        )

    async def touch(self, task_id: UUID) -> None:
        await self._redis.hset(self._key("task", task_id), "beat_at", time.time())

    async def take_disk_slot(self, task_id: UUID) -> bool:
        now = time.time()
        return bool(
            await self._run(
                DISK_SLOT,
                [self._key("disk")],
                str(task_id),
                settings.upload.MAX_FILES_ON_DISK,
                now - settings.upload.LOCK_TTL,
                now,
            )
        )

    async def release(self, task_id: UUID, path: str) -> None:
        await self._redis.zrem(self._key("disk"), str(task_id))
        await self.deactivate(task_id)
        await self.unlock_path(path, task_id)
        await self.leave_queues(task_id)

    async def join_queue(self, task_id: UUID, queue: str, level: int) -> None:
        score = (10 - level) * 10**13 + time.time_ns() // 1000
        await self._redis.zadd(self._key("waiting", queue), {str(task_id): score})

    async def leave_queues(self, task_id: UUID) -> None:
        async with self._redis.pipeline(transaction=False) as pipe:
            for queue in QUEUES:
                pipe.zrem(self._key("waiting", queue), str(task_id))
            await pipe.execute()

    async def park_send(self, task_id: UUID | str, user_id: UUID | str) -> None:
        order = UUID(str(task_id)).time if UUID(str(task_id)).version == 7 else 0
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.zadd(self._key("send_queue", user_id), {str(task_id): order})
            pipe.sadd(self._key("send_queue", "users"), str(user_id))
            await pipe.execute()

    async def send_parked(self, user_id: UUID | str) -> list[str]:
        return await self._redis.zrange(self._key("send_queue", user_id), 0, -1)

    async def send_users(self) -> list[str]:
        return list(await self._redis.smembers(self._key("send_queue", "users")))

    async def unpark_send(self, task_id: UUID | str, user_id: UUID | str) -> None:
        await self._run(
            UNPARK,
            [self._key("send_queue", user_id), self._key("send_queue", "users")],
            str(task_id),
            str(user_id),
        )

    async def positions(self, tasks: list[dict]) -> dict[str, int]:
        waiting = []
        for task in tasks:
            reason = (task.get("waiting") or {}).get("reason", "")
            if reason.startswith("queue:"):
                waiting.append((task["id"], reason.removeprefix("queue:")))
        if not waiting:
            return {}
        async with self._redis.pipeline(transaction=False) as pipe:
            for task_id, queue in waiting:
                pipe.zrank(self._key("waiting", queue), task_id)
            ranks = await pipe.execute()
        return {
            task_id: rank + 1
            for (task_id, _), rank in zip(waiting, ranks)
            if rank is not None
        }

    async def _mark_activity(self, key: str, operation: str, seconds: float) -> None:
        now = time.time()
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, "-inf", now)
            pipe.zadd(key, {operation: now + seconds})
            pipe.pexpire(key, int(ACTIVITY_TTL * 1000))
            await pipe.execute()

    async def _keep_activity(self, key: str, operation: str) -> None:
        while True:
            await asyncio.sleep(ACTIVITY_REFRESH)
            await self._mark_activity(key, operation, ACTIVITY_TTL)

    @asynccontextmanager
    async def active(self, storage_id: UUID | str, kind: str) -> AsyncIterator[None]:
        key = self._key("activity", storage_id, kind)
        operation = uuid4().hex
        await self._mark_activity(key, operation, ACTIVITY_TTL)
        keep = asyncio.create_task(self._keep_activity(key, operation))
        try:
            yield
        finally:
            keep.cancel()
            await asyncio.shield(self._mark_activity(key, operation, ACTIVITY_TAIL))

    async def take_slot(self, scope: str, owner: UUID | str, limit: int) -> str | None:
        member = uuid4().hex
        taken = await self._run(
            TAKE_SLOT,
            [self._key(scope, owner)],
            time.time(),
            limit,
            ACTIVITY_TTL,
            member,
        )
        return member if taken else None

    async def drop_slot(self, scope: str, owner: UUID | str, member: str) -> None:
        await self._redis.zrem(self._key(scope, owner), member)

    @asynccontextmanager
    async def slot(
        self, scope: str, owner: UUID | str, member: str
    ) -> AsyncIterator[None]:
        keep = asyncio.create_task(self._keep_activity(self._key(scope, owner), member))
        try:
            yield
        finally:
            keep.cancel()
            await asyncio.shield(self.drop_slot(scope, owner, member))

    async def dav_pending(self, storage_id: UUID, *paths: str) -> dict[str, dict]:
        key = self._key("dav_pending", storage_id)
        if paths:
            rows = dict(zip(paths, await self._redis.hmget(key, paths)))
        else:
            rows = await self._redis.hgetall(key)
        return {
            path: json.loads(value) for path, value in rows.items() if value is not None
        }

    async def keep_dav_pending(self, storage_id: UUID, path: str, entry: dict) -> None:
        key = self._key("dav_pending", storage_id)
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.hset(key, path, encode(entry))
            pipe.expire(key, settings.upload.TASK_TTL)
            await pipe.execute()

    async def drop_dav_pending(self, storage_id: UUID, *paths: str) -> None:
        if paths:
            await self._redis.hdel(self._key("dav_pending", storage_id), *paths)

    async def dav_lock(self, storage_id: UUID, path: str) -> dict | None:
        value = await self._redis.get(self._key("dav_lock", storage_id, path))
        return None if value is None else json.loads(value)

    async def take_dav_lock(
        self, storage_id: UUID, path: str, lock: dict, ttl: int
    ) -> bool:
        return bool(
            await self._redis.set(
                self._key("dav_lock", storage_id, path), encode(lock), nx=True, ex=ttl
            )
        )

    async def refresh_dav_lock(
        self, storage_id: UUID, path: str, token: str, ttl: int
    ) -> bool:
        return bool(
            await self._run(
                REFRESH_DAV_LOCK,
                [self._key("dav_lock", storage_id, path)],
                token,
                ttl,
            )
        )

    async def drop_dav_lock(self, storage_id: UUID, path: str, token: str) -> bool:
        return bool(
            await self._run(
                DROP_DAV_LOCK, [self._key("dav_lock", storage_id, path)], token
            )
        )

    async def channel_infos(self, chat_ids: list[int]) -> dict[int, dict]:
        if not chat_ids:
            return {}
        values = await self._redis.mget(
            [self._key("channel", item) for item in chat_ids]
        )
        return {
            chat_id: json.loads(value)
            for chat_id, value in zip(chat_ids, values)
            if value is not None
        }

    async def keep_channel_infos(self, infos: dict[int, dict], ttl: int) -> None:
        if not infos:
            return
        async with self._redis.pipeline(transaction=False) as pipe:
            for chat_id, info in infos.items():
                pipe.set(self._key("channel", chat_id), encode(info), ex=ttl)
            await pipe.execute()

    async def forget_channel(self, chat_id: int) -> None:
        await self._redis.delete(
            self._key("channel", chat_id), self._key("channel_photo", chat_id)
        )

    async def cached(self, *parts: object):
        value = await self._redis.get(self._key(*parts))
        return None if value is None else json.loads(value)

    async def keep(self, value, *parts: object) -> None:
        await self._redis.set(
            self._key(*parts), encode(value), ex=settings.redis.CACHE_TTL
        )

    async def thumb(self, file_id: UUID, message_id: int) -> bytes | None:
        value = await self._redis.get(self._key("thumb", file_id, message_id))
        return None if value is None else base64.b64decode(value)

    async def keep_thumb(self, file_id: UUID, message_id: int, data: bytes) -> bool:
        return bool(
            await self._run(
                KEEP_THUMB,
                [
                    self._key("thumbs"),
                    self._key("thumbs", "size"),
                    self._key("thumbs", "bytes"),
                    self._key("thumb", file_id, message_id),
                ],
                base64.b64encode(data).decode(),
                time.time(),
                settings.redis.CACHE_TTL,
                settings.redis.THUMB_CACHE_MB * 1024 * 1024,
            )
        )

    async def forget_account(self) -> None:
        await self._redis.delete(
            self._key("account", "premium"), self._key("account", "channels")
        )

    async def activity(self, storage_ids: list[UUID]) -> dict[UUID, dict[str, bool]]:
        if not storage_ids:
            return {}
        keys = [
            self._key("activity", storage_id, kind)
            for storage_id in storage_ids
            for kind in ACTIVITY_KINDS
        ]
        now = time.time()
        async with self._redis.pipeline(transaction=False) as pipe:
            for key in keys:
                pipe.zcount(key, f"({now}", "+inf")
            flags = iter(await pipe.execute())
        return {
            storage_id: {kind: next(flags) > 0 for kind in ACTIVITY_KINDS}
            for storage_id in storage_ids
        }

    async def keep_archive(self, path: str, until: float) -> None:
        await self._redis.zadd(self._key("archives"), {path: until})

    async def archives(self) -> dict[str, float]:
        return dict(
            await self._redis.zrange(self._key("archives"), 0, -1, withscores=True)
        )

    async def forget_archive(self, path: str) -> None:
        await self._redis.zrem(self._key("archives"), path)

    async def activate(self, task_id: UUID) -> None:
        await self._redis.zadd(self._key("active"), {str(task_id): time.time()})

    async def deactivate(self, task_id: UUID | str) -> None:
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.zrem(self._key("active"), str(task_id))
            pipe.hdel(self._key("disk", "usage"), str(task_id))
            pipe.zrem(self._key("disk", "usage", "exp"), str(task_id))
            await pipe.execute()
        await self.drop_disk(task_id)

    async def active_ids(self) -> list[str]:
        return await self._redis.zrange(self._key("active"), 0, -1)

    async def workers(self) -> dict[str, tuple[float, bool | None]]:
        known = self._key("workers")
        await self._redis.zremrangebyscore(known, "-inf", time.time())
        keys = await self._redis.zrange(known, 0, -1)
        beats: dict[str, tuple[float, bool | None]] = {}
        for key, value in zip(keys, await self._redis.mget(keys) if keys else []):
            if value is None:
                continue
            beat = json.loads(value)
            if not isinstance(beat, dict):
                beat = {"at": float(beat), "telegram": None}
            queue = key.rsplit(":", 2)[1]
            if queue not in beats or beat["at"] > beats[queue][0]:
                beats[queue] = (beat["at"], beat["telegram"])
        return beats

    async def count_active(self) -> int:
        key = self._key("active")
        await self._redis.zremrangebyscore(
            key, "-inf", time.time() - settings.upload.LOCK_TTL
        )
        return await self._redis.zcard(key)
