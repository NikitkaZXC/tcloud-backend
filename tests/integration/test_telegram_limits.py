import asyncio
import uuid

import pytest
from telethon import errors

from src.application.services.quota import take_send
from src.config import settings
from src.infrastructure.cache import RateLimitStore
from src.infrastructure.integrations import (
    Action,
    Flood,
    Limit,
    Origin,
    TelegramBusyError,
    TelegramDailyLimitError,
    TelegramFloodWaitError,
    TelegramGuard,
    TelegramPausedError,
    TelegramRestrictedError,
    background,
    origin,
    probing,
)
from tests.integration.test_telegram_guard import make, send


class Raising:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def is_connected(self) -> bool:
        return True

    async def get_input_entity(self, chat_id):
        return chat_id

    async def send_file(self, peer, handle, **kwargs):
        raise self.error


def raising(redis, error: Exception):
    client, _ = make(redis)
    client._client = Raising(error)
    return client


async def test_peer_flood_trips_the_breaker_and_is_shown_as_restricted(redis, tmp_path):
    client = raising(redis, errors.PeerFloodError(request=None))
    with origin(Origin.UPLOAD), pytest.raises(TelegramRestrictedError) as raised:
        await send(client, tmp_path)
    assert raised.value.extra["kind"] == "peer_flood"
    status = await client.guard.status()
    assert status["breaker"]["open"] and status["breaker"]["kind"] == "peer_flood"
    assert status["restricted"]["kind"] == "peer_flood"
    assert status["restricted"]["action"] == "send"
    event = status["floods"][0]
    assert (event["kind"], event["origin"], event["seconds"]) == (
        "peer_flood",
        "upload",
        0,
    )
    window = status["stats"]["windows"]["1"]["flood_waits"]
    assert window["kinds"] == {"peer_flood": 1} and window["actions"] == {"send": 1}
    with background(), pytest.raises(TelegramPausedError):
        await client.guard.acquire(Action.READ)
    await client.guard.resume()
    status = await client.guard.status()
    assert status["restricted"] is None and not status["breaker"]["open"]


async def test_frozen_account_is_a_restriction(redis, tmp_path):
    client = raising(redis, errors.FrozenMethodInvalidError(request=None))
    with pytest.raises(TelegramRestrictedError):
        await send(client, tmp_path)
    assert (await client.guard.status())["restricted"]["kind"] == "frozen"


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (errors.SlowModeWaitError(request=None, capture=120), "slowmode_wait"),
        (errors.TakeoutInitDelayError(request=None, capture=120), "other_wait"),
        (errors.FloodWaitError(request=None, capture=120), "flood_wait"),
    ],
)
async def test_waits_are_recorded_by_kind(redis, tmp_path, error, kind):
    client = raising(redis, error)
    with pytest.raises(TelegramFloodWaitError) as raised:
        await send(client, tmp_path)
    assert raised.value.seconds == 120
    status = await client.guard.status()
    assert status["floods"][0]["kind"] == kind
    assert status["stats"]["windows"]["60"]["flood_waits"]["kinds"] == {kind: 1}
    assert await client.guard.paused(Action.SEND) > 100


async def test_premium_wait_pauses_only_its_class_and_never_trips_the_breaker(redis):
    guard = TelegramGuard(redis)
    for _ in range(5):
        await guard.flood(Action.SEND, 600, Flood.PREMIUM_WAIT)
    status = await guard.status()
    assert not status["breaker"]["open"]
    assert await guard.paused(Action.SEND) > 500
    assert await guard.paused(Action.DELETE) == 0
    await guard.flood(Action.EDIT, 1)
    assert not (await guard.status())["breaker"]["open"]


async def test_limit_hits_are_counted_per_window_with_top_users(redis):
    guard = TelegramGuard(redis)
    first, second = uuid.uuid4(), uuid.uuid4()
    for _ in range(3):
        await guard.limit_hit(Limit.SEND_QUOTA, first)
    await guard.limit_hit(Limit.DAILY_UPLOAD, second)
    await guard.limit_hit(Limit.PACING, seconds=1.5)
    await guard.limit_hit(Limit.PACING, seconds=0.5)
    stats = (await guard.status())["stats"]
    limits = stats["windows"]["30"]["limits"]
    assert limits["total"] == 6
    assert limits["items"]["send_quota"] == {"count": 3, "wait_seconds": 0}
    assert limits["items"]["pacing"] == {"count": 2, "wait_seconds": 2.0}
    assert limits["users"] == [
        {"user_id": str(first), "count": 3, "limits": {"send_quota": 3}},
        {"user_id": str(second), "count": 1, "limits": {"daily_upload": 1}},
    ]
    assert stats["limits_recent"] == {"send_quota": 3, "daily_upload": 1, "pacing": 2}
    assert stats["limits_series"][-1] == 6 and len(stats["limits_series"]) == 60


async def test_our_guard_limits_are_counted(redis):
    guard = TelegramGuard(redis)
    await guard.update_config(
        {"create_per_day": 1, "downloads": 1, "edit_per_minute": 600}
    )
    await guard.acquire(Action.CREATE)
    with pytest.raises(TelegramDailyLimitError):
        await guard.acquire(Action.CREATE)
    for _ in range(3):
        await guard.acquire(Action.EDIT)
    items = (await guard.status())["stats"]["windows"]["1"]["limits"]["items"]
    assert items["channel_create"]["count"] == 1
    assert items["pacing"]["count"] >= 1 and items["pacing"]["wait_seconds"] > 0


async def test_busy_download_slots_are_counted(redis, monkeypatch):
    from src.infrastructure.integrations.telegram import guard as guard_module

    monkeypatch.setattr(guard_module, "DOWNLOAD_WAIT", 0.3)
    guard = TelegramGuard(redis)
    await guard.update_config({"downloads": 1})
    async with guard.lease():
        with pytest.raises(TelegramBusyError):
            async with guard.lease():
                pass
    items = (await guard.status())["stats"]["windows"]["1"]["limits"]["items"]
    assert items["download_slots"]["count"] == 1


async def test_send_quota_take_is_atomic_and_counts_parts(redis, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_MINUTE_USER, "limit", 3)
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_DAY_USER, "limit", 100)
    limits = RateLimitStore(redis)
    user = uuid.uuid4()
    results = await asyncio.gather(*(take_send(limits, user) for _ in range(10)))
    assert results.count(0) == 3
    assert all(0 < wait <= 60 for wait in results if wait)
    assert await take_send(limits, user, 50, record=False) > 0
    other = uuid.uuid4()
    assert await take_send(limits, other, 50) == 0
    assert await take_send(limits, other) > 0


async def test_send_quota_is_off_when_rate_limits_are_disabled(redis, monkeypatch):
    monkeypatch.setattr(settings.rate_limit, "ENABLED", False)
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_MINUTE_USER, "limit", 1)
    limits = RateLimitStore(redis)
    user = uuid.uuid4()
    assert [await take_send(limits, user) for _ in range(3)] == [0, 0, 0]


async def test_restricted_writes_answer_503_and_reads_go_on(redis, tmp_path):
    client = raising(redis, errors.PeerFloodError(request=None))
    with pytest.raises(TelegramRestrictedError):
        await send(client, tmp_path)
    with pytest.raises(TelegramRestrictedError) as raised:
        await client.guard.acquire(Action.DELETE)
    assert 21000 < raised.value.extra["retry_after"] <= 21600
    await client.guard.acquire(Action.READ)
    state = (await client.guard.status())["restricted"]
    assert state["backoff"] == 21600 and state["probes"] == 0
    assert state["probe_at"] - state["at"] == pytest.approx(21600, abs=2)


async def test_failed_probe_backs_off_up_to_the_cap(redis, tmp_path):
    client = raising(redis, errors.PeerFloodError(request=None))
    await client.guard.update_config(
        {"restricted_probe_seconds": 3600, "restricted_max_probe_seconds": 10000}
    )
    with pytest.raises(TelegramRestrictedError):
        await send(client, tmp_path)
    with pytest.raises(TelegramRestrictedError):
        await send(client, tmp_path)
    assert (await client.guard.restriction())["backoff"] == 3600
    backoffs = []
    for _ in range(3):
        assert await client.guard.take_probe()
        with probing(), pytest.raises(TelegramRestrictedError):
            await send(client, tmp_path)
        await client.guard.drop_probe()
        backoffs.append((await client.guard.restriction())["backoff"])
    assert backoffs == [7200, 10000, 10000]
    restarted = TelegramGuard(redis)
    state = await restarted.restriction()
    assert state["probes"] == 3 and state["kind"] == "peer_flood"
    assert (await restarted.status())["breaker"]["open"]


async def test_probe_lets_one_send_through_and_recovery_ramps_up(redis, tmp_path):
    client, fake = make(redis)
    await client.guard.restricted(Action.SEND, Flood.PEER_FLOOD)
    with pytest.raises(TelegramRestrictedError):
        await send(client, tmp_path)
    assert await client.guard.take_probe()
    assert not await client.guard.take_probe()
    with probing():
        await send(client, tmp_path)
    assert len(fake.sent) == 1
    await client.guard.recovered()
    status = await client.guard.status()
    assert status["restricted"] is None and not status["breaker"]["open"]
    assert status["actions"]["send"]["slow_until"] is not None
    assert status["actions"]["send"]["effective"] == 10
    assert await client.guard.take_probe()
    await send(client, tmp_path)
    assert len(fake.sent) == 2


async def test_root_resume_clears_the_restriction_at_once(redis, tmp_path):
    client, fake = make(redis)
    await client.guard.restricted(Action.SEND, Flood.FROZEN)
    await client.guard.take_probe()
    await client.guard.resume()
    assert await client.guard.restriction() is None
    assert await client.guard.take_probe()
    await send(client, tmp_path)
    assert len(fake.sent) == 1
