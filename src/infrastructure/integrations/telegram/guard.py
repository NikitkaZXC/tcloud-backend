import asyncio
import json
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from enum import StrEnum
from secrets import token_hex

from loguru import logger
from pydantic import BaseModel, Field, ValidationError
from redis.asyncio import Redis

from src.config import settings
from src.infrastructure.cache.factory import create_redis
from src.infrastructure.cache.limits import RateLimitStore
from src.infrastructure.integrations.telegram.exception import (
    TelegramBusyError,
    TelegramDailyLimitError,
    TelegramFloodWaitError,
    TelegramPausedError,
    TelegramRestrictedError,
)
from src.infrastructure.limits import FLOOD_SLEEP_THRESHOLD


class Origin(StrEnum):
    API = "api"
    SHARE = "share"
    WEBDAV = "webdav"
    TORRENT = "torrent"
    UPLOAD = "upload"
    ARCHIVE = "archive"
    PREVIEWS = "previews"
    TRASH = "trash"
    OTHER = "other"


class Action(StrEnum):
    SEND = "send"
    DELETE = "delete"
    EDIT = "edit"
    CREATE = "create"
    DOWNLOAD = "download"
    READ = "read"


class Flood(StrEnum):
    FLOOD_WAIT = "flood_wait"
    PREMIUM_WAIT = "premium_wait"
    SLOWMODE_WAIT = "slowmode_wait"
    OTHER_WAIT = "other_wait"
    PEER_FLOOD = "peer_flood"
    FROZEN = "frozen"


class Limit(StrEnum):
    PACING = "pacing"
    SEND_QUOTA = "send_quota"
    DAILY_UPLOAD = "daily_upload"
    CHANNEL_CREATE = "channel_create"
    DOWNLOAD_SLOTS = "download_slots"
    SHARE_STREAMS = "share_streams"
    WEBDAV_UPLOADS = "webdav_uploads"
    TORRENTS = "torrents"


WRITES = (Action.SEND, Action.DELETE, Action.EDIT, Action.CREATE)
PACED = (Action.SEND, Action.DELETE, Action.EDIT, Action.READ)
DAY = 86400
HOUR = 3600
FLOODS_KEPT = 50
CONFIG_TTL = 5.0
DOWNLOAD_LEASE = 60
DOWNLOAD_WAIT = 60.0
POLL = 0.25
GiB = 1024**3
STATS_TTL = 3900
STATS_MINUTES = 60
WINDOWS = (1, 30, 60)
RECENT_MINUTES = 5
TOP_USERS = 10
PACING_MIN = 0.05

PROBE_HOLD = 600
BACKGROUND: ContextVar[bool] = ContextVar("telegram_background", default=False)
PROBING: ContextVar[bool] = ContextVar("telegram_probing", default=False)
ORIGIN: ContextVar[Origin] = ContextVar("telegram_origin", default=Origin.OTHER)


@contextmanager
def origin(value: Origin):
    token = ORIGIN.set(value)
    try:
        yield
    finally:
        ORIGIN.reset(token)


@contextmanager
def probing():
    token = PROBING.set(True)
    try:
        yield
    finally:
        PROBING.reset(token)


@contextmanager
def background():
    token = BACKGROUND.set(True)
    try:
        yield
    finally:
        BACKGROUND.reset(token)


class GuardConfig(BaseModel):
    send_per_minute: int = Field(20, ge=1, le=600)
    delete_per_minute: int = Field(30, ge=1, le=600)
    edit_per_minute: int = Field(10, ge=1, le=600)
    read_per_minute: int = Field(300, ge=0, le=6000)
    create_per_day: int = Field(10, ge=0, le=100)
    downloads: int = Field(8, ge=1, le=64)
    background_slowdown: float = Field(2.0, ge=1.0, le=20.0)
    cooldown_seconds: int = Field(600, ge=0, le=DAY)
    account_wide_seconds: int = Field(30, ge=1, le=DAY)
    breaker_seconds: int = Field(300, ge=1, le=DAY)
    breaker_floods: int = Field(3, ge=1, le=100)
    breaker_cooldown_seconds: int = Field(21600, ge=60, le=7 * DAY)
    daily_upload_gb: float = Field(50, ge=0)
    restricted_probe_seconds: int = Field(21600, ge=60, le=7 * DAY)
    restricted_max_probe_seconds: int = Field(172800, ge=60, le=30 * DAY)

    def per_minute(self, action: Action) -> int:
        return getattr(self, f"{action}_per_minute")


ACQUIRE = """
local now_t = redis.call('TIME')
local now = tonumber(now_t[1]) * 1000 + math.floor(tonumber(now_t[2]) / 1000)
local pause = redis.call('PTTL', KEYS[3])
if pause > 0 then return {1, pause} end
local background = ARGV[2] == '1'
local tripped = redis.call('EXISTS', KEYS[5]) == 1
if background and tripped then return {2, redis.call('PTTL', KEYS[5])} end
local interval = math.ceil(tonumber(ARGV[1]))
if tripped or redis.call('EXISTS', KEYS[4]) == 1 then interval = interval * 2 end
local nxt = tonumber(redis.call('GET', KEYS[1]) or '0')
if background then
    local at = math.max(nxt, tonumber(redis.call('GET', KEYS[2]) or '0'))
    if at > now then return {3, at - now} end
    local slow = math.floor(interval * tonumber(ARGV[3]))
    redis.call('SET', KEYS[1], now + interval, 'PX', interval + 60000)
    redis.call('SET', KEYS[2], now + slow, 'PX', slow + 60000)
    return {0, 0}
end
local at = math.max(nxt, now)
redis.call('SET', KEYS[1], at + interval, 'PX', at + interval - now + 60000)
return {0, at - now}
"""

LEASE = """
local now_t = redis.call('TIME')
local now = tonumber(now_t[1]) * 1000 + math.floor(tonumber(now_t[2]) / 1000)
local pause = redis.call('PTTL', KEYS[2])
if pause > 0 then return {1, pause} end
local background = ARGV[5] == '1'
if background and redis.call('EXISTS', KEYS[3]) == 1 then
    return {2, redis.call('PTTL', KEYS[3])}
end
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local cap = tonumber(background and ARGV[2] or ARGV[1])
if redis.call('ZCARD', KEYS[1]) >= cap then return {3, 0} end
local ttl = tonumber(ARGV[4])
redis.call('ZADD', KEYS[1], now + ttl, ARGV[3])
redis.call('PEXPIRE', KEYS[1], ttl)
return {0, 0}
"""

PAUSE = """
local ms = tonumber(ARGV[1])
if redis.call('PTTL', KEYS[1]) < ms then
    redis.call('SET', KEYS[1], ARGV[2], 'PX', ms)
end
redis.call('SET', KEYS[2], 1, 'PX', ms + tonumber(ARGV[3]))
"""


def _summed(buckets: list[dict]) -> dict:
    total: dict = {}
    for bucket in buckets:
        for key, value in bucket.items():
            total[key] = total.get(key, 0) + value
    return total


def _limits(limits: list[dict], waits: list[dict], users: list[dict]) -> dict:
    counts = _summed(limits)
    waited = _summed(waits)
    per_user: dict[str, dict[str, int]] = {}
    for (user, limit), value in _summed(users).items():
        entry = per_user.setdefault(user, {})
        entry[limit] = entry.get(limit, 0) + value
    top = sorted(
        (
            {"user_id": user, "count": sum(items.values()), "limits": items}
            for user, items in per_user.items()
        ),
        key=lambda item: -item["count"],
    )[:TOP_USERS]
    return {
        "total": sum(counts.values()),
        "items": {
            limit: {"count": count, "wait_seconds": waited.get(limit, 0) / 1000}
            for limit, count in counts.items()
        },
        "users": top,
    }


class TelegramGuard:
    def __init__(self, redis: Redis | None = None) -> None:
        self._redis = redis
        self._owned = redis is None
        self._config: tuple[float, GuardConfig] | None = None
        self._prefix = f"{settings.redis.PREFIX}:tg_guard"

    @property
    def redis(self) -> Redis:
        if self._redis is None:
            self._redis = create_redis()
        return self._redis

    async def close(self) -> None:
        if self._owned and self._redis is not None:
            redis, self._redis = self._redis, None
            await redis.aclose()

    def _key(self, *parts: str) -> str:
        return ":".join((self._prefix, *parts))

    def _stats_key(self, minute: int) -> str:
        return f"{settings.redis.PREFIX}:tg_stats:{minute}"

    async def count(self, *fields: str, amounts: dict[str, int] | None = None) -> None:
        key = self._stats_key(int(time.time() // 60))
        try:
            async with self.redis.pipeline(transaction=False) as pipe:
                for field in fields:
                    pipe.hincrby(key, field, 1)
                for field, amount in (amounts or {}).items():
                    pipe.hincrby(key, field, amount)
                pipe.expire(key, STATS_TTL)
                await pipe.execute()
        except Exception as error:
            logger.warning("Telegram stats not counted: {!r}", error)

    async def limit_hit(
        self,
        limit: Limit,
        user_id: object | None = None,
        seconds: float | None = None,
    ) -> None:
        fields = [f"limit:{limit}"]
        if user_id is not None:
            fields.append(f"user:{user_id}:{limit}")
        amounts = {f"wait:{limit}": round(seconds * 1000)} if seconds else None
        await self.count(*fields, amounts=amounts)

    async def stats(self, effective: dict[str, float]) -> dict:
        minute = int(time.time() // 60)
        async with self.redis.pipeline(transaction=False) as pipe:
            for back in range(STATS_MINUTES - 1, -1, -1):
                pipe.hgetall(self._stats_key(minute - back))
            buckets = await pipe.execute()
        series = {str(action): [0] * STATS_MINUTES for action in Action}
        origins = [dict() for _ in buckets]
        floods = [dict() for _ in buckets]
        kinds = [dict() for _ in buckets]
        limits = [dict() for _ in buckets]
        waits = [dict() for _ in buckets]
        users = [dict() for _ in buckets]
        for index, bucket in enumerate(buckets):
            for field, value in bucket.items():
                source, _, rest = field.partition(":")
                value = int(value)
                if source == "kind":
                    kinds[index][rest] = value
                elif source == "limit":
                    limits[index][rest] = value
                elif source == "wait":
                    waits[index][rest] = value
                elif source == "user":
                    user, _, limit = rest.rpartition(":")
                    users[index][(user, limit)] = value
                elif rest not in series:
                    continue
                elif source == "flood":
                    floods[index][rest] = value
                elif source in Origin:
                    series[rest][index] += value
                    origins[index][field] = value
        windows = {}
        for minutes in WINDOWS:
            start = STATS_MINUTES - minutes
            actions = {}
            for action, counts in series.items():
                used = sum(counts[start:])
                rate = effective.get(action)
                limit = int(rate * minutes) if rate else None
                actions[action] = {
                    "used": used,
                    "limit": limit,
                    "remaining": max(limit - used, 0) if limit is not None else None,
                }
            by_origin = {str(item): {"total": 0, "actions": {}} for item in Origin}
            for bucket in origins[start:]:
                for field, value in bucket.items():
                    source, _, action = field.partition(":")
                    entry = by_origin[source]
                    entry["total"] += value
                    entry["actions"][action] = entry["actions"].get(action, 0) + value
            flood_actions = _summed(floods[start:])
            windows[str(minutes)] = {
                "actions": actions,
                "origins": by_origin,
                "flood_waits": {
                    "total": sum(flood_actions.values()),
                    "actions": flood_actions,
                    "kinds": _summed(kinds[start:]),
                },
                "limits": _limits(limits[start:], waits[start:], users[start:]),
            }
        recent = _summed(limits[STATS_MINUTES - RECENT_MINUTES :])
        return {
            "windows": windows,
            "series": series,
            "limits_series": [sum(bucket.values()) for bucket in limits],
            "limits_recent": recent,
        }

    async def config(self) -> GuardConfig:
        if self._config and time.monotonic() - self._config[0] < CONFIG_TTL:
            return self._config[1]
        stored = await self.redis.get(self._key("config"))
        try:
            config = GuardConfig.model_validate_json(stored or "{}")
        except ValidationError:
            logger.warning("Telegram guard config in Redis is invalid, defaults used")
            config = GuardConfig()
        self._config = (time.monotonic(), config)
        return config

    async def update_config(self, values: dict) -> GuardConfig:
        config = (await self.config()).model_copy(update=values)
        config = GuardConfig.model_validate(config.model_dump())
        await self.redis.set(self._key("config"), config.model_dump_json())
        self._config = (time.monotonic(), config)
        return config

    async def paused(self, action: Action) -> float:
        left = await self.redis.pttl(self._key("pause", action))
        return left / 1000 if left > 0 else 0.0

    async def restriction(self) -> dict | None:
        stored = await self.redis.get(self._key("restricted"))
        return json.loads(stored) if stored else None

    async def take_probe(self) -> bool:
        return bool(await self.redis.set(self._key("probe"), 1, nx=True, ex=PROBE_HOLD))

    async def drop_probe(self) -> None:
        await self.redis.delete(self._key("probe"))

    async def _check_restricted(self, action: Action) -> None:
        if action not in WRITES or PROBING.get():
            return
        state = await self.restriction()
        if state:
            raise TelegramRestrictedError(
                f"Telegram restricted the account: {state['kind']}",
                retry_after=max(int(state["probe_at"] - time.time()), 1),
                kind=state["kind"],
            )

    async def acquire(self, action: Action) -> None:
        config = await self.config()
        background = BACKGROUND.get()
        await self._check_restricted(action)
        if action == Action.CREATE:
            await self._create(config)
            return
        if action == Action.DOWNLOAD:
            raise ValueError("downloads take a lease")
        rate = config.per_minute(action)
        if not rate:
            await self._check_pause(action)
            return
        script = self.redis.register_script(ACQUIRE)
        paced = 0.0
        while True:
            state, wait = await script(
                keys=[
                    self._key("next", action),
                    self._key("next_bg", action),
                    self._key("pause", action),
                    self._key("slow", action),
                    self._key("breaker"),
                ],
                args=[60000 / rate, int(background), config.background_slowdown],
            )
            if state == 0:
                if wait > 0:
                    await asyncio.sleep(wait / 1000)
                    paced += wait / 1000
                    if await self.paused(action):
                        continue
                if paced >= PACING_MIN:
                    await self.limit_hit(Limit.PACING, seconds=paced)
                return
            if state == 3:
                paced += max(wait / 1000, POLL)
            await self._blocked(action, state, wait / 1000)

    async def _blocked(self, action: Action, state: int, seconds: float) -> None:
        if state == 1:
            if seconds > FLOOD_SLEEP_THRESHOLD:
                raise TelegramFloodWaitError(int(-(-seconds // 1)))
            await asyncio.sleep(seconds)
        elif state == 2:
            raise TelegramPausedError(
                "background Telegram work is stopped by the circuit breaker",
                retry_after=int(-(-seconds // 1)),
                action=str(action),
            )
        else:
            await asyncio.sleep(max(seconds, POLL))

    async def _check_pause(self, action: Action) -> None:
        while seconds := await self.paused(action):
            await self._blocked(action, 1, seconds)

    async def _create(self, config: GuardConfig) -> None:
        await self._check_pause(Action.CREATE)
        if BACKGROUND.get() and await self.redis.exists(self._key("breaker")):
            raise TelegramPausedError(
                "background Telegram work is stopped by the circuit breaker",
                action=str(Action.CREATE),
            )
        count, retry_after = await RateLimitStore(self.redis).hit(
            "tg_guard_create", config.create_per_day, DAY
        )
        if count > config.create_per_day:
            await self.limit_hit(Limit.CHANNEL_CREATE)
            raise TelegramDailyLimitError(
                f"at most {config.create_per_day} channels a day can be created",
                retry_after=max(retry_after, 1),
                limit=config.create_per_day,
            )

    @asynccontextmanager
    async def lease(self):
        config = await self.config()
        background = BACKGROUND.get()
        ticket = token_hex(8)
        key = self._key("downloads")
        script = self.redis.register_script(LEASE)
        deadline = time.monotonic() + DOWNLOAD_WAIT
        while True:
            state, wait = await script(
                keys=[key, self._key("pause", Action.DOWNLOAD), self._key("breaker")],
                args=[
                    config.downloads,
                    max(1, config.downloads // 2),
                    ticket,
                    DOWNLOAD_LEASE * 1000,
                    int(background),
                ],
            )
            if state == 0:
                break
            if state == 3 and time.monotonic() > deadline:
                await self.limit_hit(Limit.DOWNLOAD_SLOTS)
                raise TelegramBusyError(
                    "too many Telegram downloads at once, try again shortly",
                    retry_after=5,
                )
            await self._blocked(Action.DOWNLOAD, state, wait / 1000)

        async def renew() -> None:
            await self.redis.zadd(
                key, {ticket: time.time() * 1000 + DOWNLOAD_LEASE * 1000}, xx=True
            )

        try:
            yield renew
        finally:
            try:
                await self.redis.zrem(key, ticket)
            except Exception as error:
                logger.warning("Telegram download lease not released: {!r}", error)

    async def flood(
        self, action: Action, seconds: int, kind: Flood = Flood.FLOOD_WAIT
    ) -> None:
        await self.count(f"flood:{action}", f"kind:{kind}")
        config = await self.config()
        now = time.time()
        targets = (
            WRITES
            if action in (Action.SEND, Action.DELETE)
            and kind != Flood.PREMIUM_WAIT
            and seconds >= config.account_wide_seconds
            else (action,)
        )
        script = self.redis.register_script(PAUSE)
        for target in targets:
            await script(
                keys=[self._key("pause", target), self._key("slow", target)],
                args=[
                    max(seconds, 1) * 1000,
                    json.dumps({"action": str(action), "seconds": seconds}),
                    config.cooldown_seconds * 1000,
                ],
            )
        await self._event(now, action, kind, seconds, targets)
        logger.warning(
            "Telegram {} {} s on {}: paused {} for all processes",
            kind,
            seconds,
            action,
            ", ".join(map(str, targets)),
        )
        if kind == Flood.PREMIUM_WAIT:
            return
        since = max(now - HOUR, float(await self.redis.get(self._key("resumed")) or 0))
        recent = [
            item
            for item in await self.recent_floods()
            if item["at"] > since
            and item.get("kind", Flood.FLOOD_WAIT) != Flood.PREMIUM_WAIT
        ]
        if seconds > config.breaker_seconds:
            reason = f"flood wait of {seconds} s on {action}"
        elif len(recent) > config.breaker_floods:
            reason = f"{len(recent)} flood waits within an hour"
        else:
            return
        tripped = await self.redis.set(
            self._key("breaker"),
            json.dumps({"reason": reason, "since": now, "kind": str(kind)}),
            ex=config.breaker_cooldown_seconds,
            nx=True,
        )
        if tripped:
            logger.error(
                "Telegram circuit breaker open: {}; background work stops", reason
            )

    async def _event(
        self, now: float, action: Action, kind: Flood, seconds: int, targets
    ) -> None:
        event = {
            "at": now,
            "seconds": seconds,
            "action": str(action),
            "kind": str(kind),
            "origin": str(ORIGIN.get()),
            "background": BACKGROUND.get(),
            "paused": [str(target) for target in targets],
        }
        floods = self._key("floods")
        await self.redis.lpush(floods, json.dumps(event))
        await self.redis.ltrim(floods, 0, FLOODS_KEPT - 1)

    async def restricted(self, action: Action, kind: Flood) -> None:
        await self.count(f"flood:{action}", f"kind:{kind}")
        config = await self.config()
        now = time.time()
        await self._event(now, action, kind, 0, ())
        current = await self.restriction()
        if current and not PROBING.get():
            return
        backoff = (
            min(current["backoff"] * 2, config.restricted_max_probe_seconds)
            if current
            else config.restricted_probe_seconds
        )
        state = {
            "kind": str(kind),
            "action": str(action),
            "at": current["at"] if current else now,
            "probe_at": now + backoff,
            "backoff": backoff,
            "probes": current["probes"] + 1 if current else 0,
        }
        await self.redis.set(self._key("restricted"), json.dumps(state))
        reason = f"Telegram restricted the account ({kind}) on {action}"
        await self.redis.set(
            self._key("breaker"),
            json.dumps({"reason": reason, "since": now, "kind": str(kind)}),
            ex=max(config.breaker_cooldown_seconds, backoff),
        )
        logger.critical(
            "{}: writes stop, next automatic probe in {} s", reason, backoff
        )

    async def recovered(self) -> None:
        config = await self.config()
        await self.redis.delete(
            self._key("restricted"), self._key("breaker"), self._key("probe")
        )
        for action in WRITES:
            await self.redis.set(
                self._key("slow", action), 1, ex=max(config.cooldown_seconds, 1)
            )
        await self.redis.set(self._key("resumed"), time.time(), ex=HOUR)
        logger.warning("Telegram restriction probe succeeded: writes resume slowly")

    async def recent_floods(self) -> list[dict]:
        return [
            json.loads(item)
            for item in await self.redis.lrange(self._key("floods"), 0, -1)
        ]

    async def resume(self) -> None:
        await self.redis.delete(
            self._key("breaker"),
            self._key("restricted"),
            self._key("probe"),
            *(self._key("slow", action) for action in Action),
        )
        await self.redis.set(self._key("resumed"), time.time(), ex=HOUR)
        logger.warning("Telegram guard resumed by root")

    async def status(self) -> dict:
        config = await self.config()
        now = time.time()
        redis = self.redis
        breaker = await redis.get(self._key("breaker"))
        restricted = await redis.get(self._key("restricted"))
        breaker_ttl = await redis.ttl(self._key("breaker"))
        tripped = bool(breaker)
        actions = {}
        for action in Action:
            pause = await self.paused(action)
            slow = await redis.pttl(self._key("slow", action))
            item = {
                "paused_until": now + pause if pause else None,
                "slow_until": now + slow / 1000 if slow > 0 else None,
            }
            if action in PACED:
                rate = config.per_minute(action)
                item["limit"] = rate
                item["window"] = 60
                item["effective"] = rate / 2 if (slow > 0 or tripped) else rate
            elif action == Action.CREATE:
                count, _ = await RateLimitStore(redis).hit(
                    "tg_guard_create", config.create_per_day, DAY, False
                )
                item.update(limit=config.create_per_day, window=DAY, used=count - 1)
            else:
                key = self._key("downloads")
                await redis.zremrangebyscore(key, "-inf", now * 1000)
                item.update(limit=config.downloads, active=await redis.zcard(key))
            actions[str(action)] = item
        effective = {
            name: item["effective"]
            for name, item in actions.items()
            if "effective" in item
        }
        return {
            "stats": await self.stats(effective),
            "actions": actions,
            "breaker": {
                "open": tripped,
                **(json.loads(breaker) if breaker else {}),
                "until": now + breaker_ttl if tripped and breaker_ttl > 0 else None,
            },
            "restricted": json.loads(restricted) if restricted else None,
            "floods": await self.recent_floods(),
            "config": config.model_dump(),
        }
