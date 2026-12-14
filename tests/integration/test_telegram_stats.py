import time
from types import SimpleNamespace

import pytest

from src.api.middleware.telegram_origin import path_origin
from src.application.services.pipeline import task_origin
from src.application.services.previews import PreviewBackfill
from src.application.services.trash import TrashPurger
from src.infrastructure.integrations import Action, Origin, TelegramGuard, origin
from src.infrastructure.integrations.telegram import guard as guard_module
from tests.integration.test_telegram_guard import make, send


def minute() -> int:
    return int(time.time() // 60)


async def test_wrapper_counts_calls_by_origin_across_clients(redis, tmp_path):
    first, one = make(redis)
    second, _ = make(redis)
    await first.guard.update_config({"send_per_minute": 600, "delete_per_minute": 600})
    with origin(Origin.API):
        await send(first, tmp_path)
    with origin(Origin.WEBDAV):
        await send(second, tmp_path)
        await second.delete(1, [1])
    with origin(Origin.TORRENT):
        await send(first, tmp_path)
    await second.delete(1, [2])
    one.flood = 1
    await send(first, tmp_path)
    stats = (await second.guard.status())["stats"]
    window = stats["windows"]["60"]
    assert window["actions"]["send"]["used"] == 5
    assert window["actions"]["delete"]["used"] == 2
    sends = {
        name: item["actions"].get("send", 0) for name, item in window["origins"].items()
    }
    deletes = {
        name: item["actions"].get("delete", 0)
        for name, item in window["origins"].items()
    }
    assert sends == {
        **dict.fromkeys(sends, 0),
        "api": 1,
        "webdav": 1,
        "torrent": 1,
        "other": 2,
    }
    assert deletes == {**dict.fromkeys(deletes, 0), "webdav": 1, "other": 1}
    assert window["origins"]["webdav"]["total"] == sum(
        window["origins"]["webdav"]["actions"].values()
    )
    assert window["flood_waits"] == {
        "total": 1,
        "actions": {"send": 1},
        "kinds": {"flood_wait": 1},
    }
    assert sum(stats["series"]["send"]) == 5 and len(stats["series"]["send"]) == 60


async def test_windows_sum_buckets_and_old_ones_drop_out(redis):
    guard = TelegramGuard(redis)
    await guard.update_config({"send_per_minute": 4})
    now = minute()
    for back, count in ((0, 2), (1, 3), (29, 5), (30, 7), (59, 11), (60, 13)):
        await redis.hset(guard._stats_key(now - back), "api:send", count)
    await redis.hset(guard._stats_key(now - 5), "flood:send", 2)
    stats = (await guard.status())["stats"]
    used = {key: window["actions"]["send"] for key, window in stats["windows"].items()}
    assert used["1"] == {"used": 2, "limit": 4, "remaining": 2}
    assert used["30"] == {"used": 10, "limit": 120, "remaining": 110}
    assert used["60"] == {"used": 28, "limit": 240, "remaining": 212}
    assert stats["windows"]["1"]["flood_waits"]["total"] == 0
    assert stats["windows"]["30"]["flood_waits"]["total"] == 2
    assert stats["series"]["send"][-1] == 2 and stats["series"]["send"][0] == 11
    assert stats["windows"]["60"]["actions"]["create"]["limit"] is None


async def test_buckets_expire_and_remaining_never_negative(redis):
    guard = TelegramGuard(redis)
    await guard.update_config({"edit_per_minute": 2})
    for _ in range(5):
        await guard.count(f"{Origin.API}:{Action.EDIT}")
    assert 3800 < await redis.ttl(guard._stats_key(minute())) <= guard_module.STATS_TTL
    stats = (await guard.status())["stats"]
    assert stats["windows"]["1"]["actions"]["edit"]["remaining"] == 0
    await guard.flood(Action.EDIT, 1)
    window = (await guard.status())["stats"]["windows"]["30"]["actions"]["edit"]
    assert window["limit"] == 30 and window["remaining"] == 25


def test_entry_points_pick_origin():
    assert path_origin("/api/files/x") == Origin.API
    assert path_origin("/api/public/shares/t/files") == Origin.SHARE
    assert path_origin("/dav/drive/a.txt") == Origin.WEBDAV
    assert path_origin("/health") == Origin.OTHER
    assert task_origin({"params": {"source": "torrent"}}) == Origin.TORRENT
    assert task_origin({"params": {"source": "archive"}}) == Origin.ARCHIVE
    assert task_origin({"params": {"source": "url"}}) == Origin.UPLOAD


@pytest.mark.parametrize(
    ("make_job", "method", "expected"),
    [
        (lambda: PreviewBackfill(SimpleNamespace(store=None)), "run", Origin.PREVIEWS),
        (lambda: TrashPurger.__new__(TrashPurger), "purge", Origin.TRASH),
    ],
)
async def test_background_jobs_set_origin(make_job, method, expected):
    job = make_job()
    seen = []

    async def capture(*args):
        seen.append((guard_module.ORIGIN.get(), guard_module.BACKGROUND.get()))
        return 0

    job._run = job._purge = capture
    await getattr(job, method)(*(["owner"] if method == "run" else []))
    assert seen == [(expected, True)]
    assert guard_module.ORIGIN.get() == Origin.OTHER
