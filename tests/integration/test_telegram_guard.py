import asyncio
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon import errors

from src.infrastructure.enums import MediaKind
from src.infrastructure.integrations import (
    Action,
    TelegramDailyLimitError,
    TelegramFloodWaitError,
    TelegramGuard,
    TelegramPausedError,
    background,
)
from src.infrastructure.integrations.telegram import client as telegram
from src.infrastructure.integrations.telegram import guard as guard_module
from src.infrastructure.media import Media


class Telethon:
    def __init__(self) -> None:
        self.sent: list[float] = []
        self.flood: int | None = None
        self.deleted: list[list[int]] = []

    def is_connected(self) -> bool:
        return True

    async def get_input_entity(self, chat_id):
        return f"peer:{chat_id}"

    async def send_file(self, peer, handle, **kwargs):
        if self.flood is not None:
            seconds, self.flood = self.flood, None
            raise errors.FloodWaitError(request=None, capture=seconds)
        self.sent.append(time.monotonic())
        file = SimpleNamespace(size=1, mime_type="text/plain", width=None, height=None)
        return SimpleNamespace(id=len(self.sent), media=None, file=file)

    async def delete_messages(self, entity, ids):
        self.deleted.append(list(ids))


def make(redis) -> tuple[telegram.TelegramClient, Telethon]:
    fake = Telethon()
    client = telegram.TelegramClient.__new__(telegram.TelegramClient)
    client._client, client._wanted = fake, False
    client.guard = TelegramGuard(redis)
    return client, fake


async def send(client: telegram.TelegramClient, tmp_path: Path) -> None:
    file = tmp_path / "a.txt"
    file.write_bytes(b"x")

    async def upload(path, progress, span=None):
        return "handle"

    client.upload = upload
    await client.send(
        1,
        file,
        name="a.txt",
        caption="",
        media=Media(mime="text/plain", kind=MediaKind.DOCUMENT),
        as_file=True,
        thumb=None,
        progress=lambda done, total: None,
    )


async def test_two_clients_share_one_send_rate(redis, tmp_path):
    first, one = make(redis)
    second, two = make(redis)
    await first.guard.update_config({"send_per_minute": 600})
    started = time.monotonic()
    await asyncio.gather(
        *(send(client, tmp_path) for client in (first, second, first, second))
    )
    stamps = sorted(one.sent + two.sent)
    assert len(stamps) == 4
    assert stamps[-1] - started >= 0.28
    assert all(b - a >= 0.08 for a, b in zip(stamps, stamps[1:]))


async def test_flood_wait_pauses_every_client(redis, tmp_path):
    first, one = make(redis)
    second, _ = make(redis)
    one.flood = 120
    with pytest.raises(TelegramFloodWaitError):
        await send(first, tmp_path)
    assert 100 < await second.guard.paused(Action.SEND) <= 120
    assert await second.guard.paused(Action.DELETE) > 100
    assert await second.guard.paused(Action.READ) == 0
    with pytest.raises(TelegramFloodWaitError) as raised:
        await send(second, tmp_path)
    assert raised.value.seconds > 100
    with pytest.raises(TelegramFloodWaitError):
        await second.delete(1, [1])
    floods = await second.guard.recent_floods()
    assert [(item["action"], item["seconds"]) for item in floods] == [("send", 120)]


async def test_short_flood_pauses_only_its_class_then_retries(redis, tmp_path):
    first, one = make(redis)
    one.flood = 1
    await send(first, tmp_path)
    assert len(one.sent) == 1
    status = await first.guard.status()
    assert status["actions"]["send"]["slow_until"] is not None
    assert status["actions"]["send"]["effective"] == 10
    assert status["actions"]["delete"]["paused_until"] is None


async def test_breaker_trips_on_long_flood_and_root_resumes(redis):
    guard = TelegramGuard(redis)
    await guard.flood(Action.READ, 301)
    status = await guard.status()
    assert status["breaker"]["open"] and "301" in status["breaker"]["reason"]
    await redis.delete(guard._key("pause", Action.READ))
    with background(), pytest.raises(TelegramPausedError):
        await guard.acquire(Action.READ)
    await guard.acquire(Action.READ)
    await guard.resume()
    assert not (await guard.status())["breaker"]["open"]
    with background():
        await guard.acquire(Action.READ)


async def test_breaker_trips_on_many_flood_waits(redis):
    guard = TelegramGuard(redis)
    for _ in range(3):
        await guard.flood(Action.EDIT, 1)
    assert not (await guard.status())["breaker"]["open"]
    await guard.flood(Action.EDIT, 1)
    assert (await guard.status())["breaker"]["open"]
    await guard.resume()
    await guard.flood(Action.EDIT, 1)
    assert not (await guard.status())["breaker"]["open"]


async def test_premium_waits_of_chunks_never_open_the_breaker(
    redis, tmp_path, monkeypatch
):
    monkeypatch.setattr(telegram, "BIG_FILE", 1024)
    client, _ = make(redis)
    client.upload_workers = 4
    file = tmp_path / "v.mp4"
    file.write_bytes(b"x" * telegram.CHUNK * 4)

    async def throttled(request):
        raise errors.FloodPremiumWaitError(request=None, capture=400)

    client._client = throttled
    for _ in range(5):
        with pytest.raises(errors.FloodPremiumWaitError):
            await client.upload(file, lambda *a: None)
    status = await client.guard.status()
    assert not status["breaker"]["open"]
    assert [item["kind"] for item in status["floods"]] == ["premium_wait"] * 5
    assert status["actions"]["send"]["paused_until"] is not None
    assert status["actions"]["delete"]["paused_until"] is None


async def test_interactive_calls_go_before_background(redis):
    guard = TelegramGuard(redis)
    await guard.update_config({"edit_per_minute": 600})
    await guard.acquire(Action.EDIT)
    order: list[str] = []

    async def call(name: str, behind: bool) -> None:
        if behind:
            with background():
                await guard.acquire(Action.EDIT)
        else:
            await guard.acquire(Action.EDIT)
        order.append(name)

    await asyncio.gather(
        call("background", True), *(call(f"user{index}", False) for index in range(3))
    )
    assert order[-1] == "background"


async def test_channel_creations_have_a_daily_budget(redis):
    guard = TelegramGuard(redis)
    await guard.update_config({"create_per_day": 2})
    await guard.acquire(Action.CREATE)
    await guard.acquire(Action.CREATE)
    with pytest.raises(TelegramDailyLimitError) as raised:
        await guard.acquire(Action.CREATE)
    assert raised.value.extra["retry_after"] > 0
    assert (await guard.status())["actions"]["create"]["used"] == 2


async def test_download_slots_are_shared(redis):
    guard = TelegramGuard(redis)
    other = TelegramGuard(redis)
    await guard.update_config({"downloads": 1})
    async with guard.lease():
        waiter = asyncio.create_task(other.lease().__aenter__())
        await asyncio.sleep(0.4)
        assert not waiter.done()
        assert (await guard.status())["actions"]["download"]["active"] == 1
    await asyncio.wait_for(waiter, 2)


async def test_short_flood_mid_download_sleeps_without_a_slot(redis, monkeypatch):
    monkeypatch.setattr(guard_module, "DOWNLOAD_WAIT", 0.9)
    client, fake = make(redis)
    await client.guard.update_config({"downloads": 1})
    data = b"a" * telegram.CHUNK + b"b" * 10
    flooded = False

    def iter_download(file, *, offset, request_size):
        async def chunks():
            nonlocal flooded
            for start in range(offset, len(data), request_size):
                if start and not flooded:
                    flooded = True
                    raise errors.FloodWaitError(request=None, capture=1)
                yield data[start : start + request_size]

        return chunks()

    fake.iter_download = iter_download

    async def read() -> bytes:
        return b"".join([part async for part in client.iter_media(None, 0, len(data))])

    started = time.monotonic()
    reading = asyncio.create_task(read())
    await asyncio.sleep(0.5)
    assert await client.guard.paused(Action.DOWNLOAD) > 0
    assert (await client.guard.status())["actions"]["download"]["active"] == 0
    await redis.zadd(
        client.guard._key("downloads"), {"other": (time.time() + 0.9) * 1000}
    )
    assert await reading == data
    assert time.monotonic() - started >= 1


async def test_deletes_are_paced_per_batch(redis):
    client, fake = make(redis)
    await client.guard.update_config({"delete_per_minute": 600})
    started = time.monotonic()
    await client.delete(1, list(range(250)))
    assert [len(batch) for batch in fake.deleted] == [100, 100, 50]
    assert time.monotonic() - started >= 0.18


async def test_invalid_config_is_rejected(redis):
    guard = TelegramGuard(redis)
    with pytest.raises(ValueError):
        await guard.update_config({"send_per_minute": 0})
    assert (await guard.config()).send_per_minute == 20
