import asyncio
import time

import pytest

from src.application.services import torrent_job
from src.infrastructure.integrations.torrent import parse_torrent
from tests.api.conftest import listing, path, wait_task
from tests.fakes import file_body, make_torrent

FILES = [(["docs", "a.txt"], 30), (["b.bin"], 50), (["..", "escape.txt"], 7)]


async def add_file(client, data: bytes) -> dict:
    response = await client.post("/uploads/torrents/file", content=data)
    assert response.status_code == 202, response.text
    return response.json()


async def start(client, task_id: str, target: str, **body) -> dict:
    response = await client.post(
        f"/uploads/torrents/{task_id}/start",
        json={"path": target, "encrypt": False, **body},
    )
    assert response.status_code == 202, response.text
    return response.json()


async def children(client, task_id: str) -> list[dict]:
    response = await client.get("/tasks", params={"batch_id": task_id})
    return response.json()["items"]


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(torrent_job, "MINUTE", 0.2)


async def test_torrent_file_downloads_into_folder(client, storage, torrent, telegram):
    added = await add_file(client, make_torrent("pack", FILES))
    task = added["task"]
    assert task["source"] == "torrent" and task["step"] == "choosing_files"
    assert task["waiting"]["code"] == "torrent_files"
    assert task["torrent"]["files"] == 3 and task["torrent"]["size"] == 87
    assert added["files"] == [
        {"index": 1, "path": "pack/docs/a.txt", "size": 30, "skipped": None},
        {"index": 2, "path": "pack/b.bin", "size": 50, "skipped": None},
        {"index": 3, "path": None, "size": 7, "skipped": "invalid_path"},
    ]
    started = await start(client, task["id"], path(storage, "dl"))
    assert [item["path"] for item in started["items"]] == [
        path(storage, "dl/pack/docs/a.txt"),
        path(storage, "dl/pack/b.bin"),
    ]
    done = await wait_task(client, task["id"])
    assert done["status"] == "done", done
    assert torrent.added[0]["indices"] == [1, 2]
    for child in await children(client, task["id"]):
        child = await wait_task(client, child["id"])
        assert child["status"] == "done" and child["source"] == "torrent", child
    files = (await listing(client, path(storage, "dl/pack")))["files"]
    assert [item["name"] for item in files] == ["b.bin"]
    sent = sorted(item["data"] for item in telegram.messages())
    assert sent == sorted([file_body(1, 30), file_body(2, 50)])
    assert not list(torrent_job.settings.torrent.DIR.iterdir())
    assert torrent.downloads == {}


async def test_magnet_fetches_metadata_then_starts(client, storage, torrent):
    data = make_torrent("one.txt")
    info_hash = parse_torrent(data).info_hash
    torrent.metadata[info_hash] = data
    response = await client.post(
        "/uploads/torrents", json={"magnet": f"magnet:?xt=urn:btih:{info_hash}"}
    )
    assert response.status_code == 202, response.text
    task_id = response.json()["task"]["id"]
    deadline = time.monotonic() + 10
    while True:
        got = (await client.get(f"/uploads/torrents/{task_id}")).json()
        if got["files"] is not None or time.monotonic() > deadline:
            break
        await asyncio.sleep(0.05)
    assert got["files"] == [
        {"index": 1, "path": "one.txt", "size": 5, "skipped": None}
    ], got
    assert got["task"]["status"] == "queued"
    assert got["task"]["step"] == "choosing_files"
    await start(client, task_id, path(storage), files=[1])
    assert (await wait_task(client, task_id))["status"] == "done"
    child = (await children(client, task_id))[0]
    assert (await wait_task(client, child["id"]))["status"] == "done"


async def test_magnet_metadata_timeout(client, torrent, fast):
    response = await client.post(
        "/uploads/torrents", json={"magnet": f"magnet:?xt=urn:btih:{'a' * 40}"}
    )
    task = await wait_task(client, response.json()["task"]["id"])
    assert task["status"] == "failed"
    assert task["error"]["code"] == "torrent_metadata_timeout"
    assert torrent.downloads == {}


async def test_start_needs_upload_right(client, storage, make_user):
    reader = await make_user(
        "reader", "user", {"path": path(storage, "r"), "can_read": True}
    )
    added = await add_file(reader, make_torrent("x.txt"))
    response = await reader.post(
        f"/uploads/torrents/{added['task']['id']}/start",
        json={"path": path(storage, "r")},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"
    foreign = await client.post(
        f"/uploads/torrents/{added['task']['id']}/start",
        json={"path": path(storage)},
    )
    assert foreign.status_code == 404
    assert (
        await client.get(f"/uploads/torrents/{added['task']['id']}")
    ).status_code == 404
    response = await reader.delete(f"/uploads/torrents/{added['task']['id']}")
    assert response.status_code == 202 and response.json()["status"] == "cancelled"


async def test_bad_selection_and_limits(client, storage):
    added = await add_file(client, make_torrent("pack", FILES))
    task_id = added["task"]["id"]
    for files, code in (([3], "invalid_selection"), ([9], "invalid_selection")):
        response = await client.post(
            f"/uploads/torrents/{task_id}/start",
            json={"path": path(storage), "files": files},
        )
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == code
    response = await client.patch(
        "/account/settings", json={"torrents": {"max_size_mb": 1, "max_files": 2}}
    )
    assert response.status_code == 200, response.text
    response = await client.post(
        "/uploads/torrents/file", content=make_torrent("pack", FILES)
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "too_many_items"
    big = make_torrent("big", [(["huge.bin"], 2 * 1024 * 1024)])
    big_task = (await add_file(client, big))["task"]["id"]
    response = await client.post(
        f"/uploads/torrents/{big_task}/start", json={"path": path(storage)}
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "too_large"
    for item in (task_id, big_task):
        await client.delete(f"/uploads/torrents/{item}")


async def test_invalid_torrent_and_magnet(client):
    response = await client.post("/uploads/torrents/file", content=b"not a torrent")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "torrent_invalid"
    response = await client.post("/uploads/torrents", json={"magnet": "http://x"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "torrent_invalid"


async def test_too_many_torrents_per_user(client, storage, make_user):
    user = await make_user("many", "user")
    first = await add_file(user, make_torrent("a.txt"))
    second = await add_file(user, make_torrent("b.txt"))
    response = await user.post("/uploads/torrents/file", content=make_torrent("c.txt"))
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "too_many_torrents"
    for item in (first, second):
        await user.delete(f"/uploads/torrents/{item['task']['id']}")


async def test_conflict_reported_per_file(client, storage):
    existing = await add_file(client, make_torrent("x.txt"))
    await start(client, existing["task"]["id"], path(storage))
    await wait_task(client, existing["task"]["id"])
    await wait_task(client, (await children(client, existing["task"]["id"]))[0]["id"])
    again = await add_file(client, make_torrent("pack", FILES[:2]))
    other = await add_file(client, make_torrent("x.txt"))
    started = await client.post(
        f"/uploads/torrents/{other['task']['id']}/start", json={"path": path(storage)}
    )
    assert started.status_code == 202
    item = started.json()["items"][0]
    assert item["task"] is None and item["error"]["code"] == "conflict"
    assert started.json()["task"]["status"] == "done"
    await client.delete(f"/uploads/torrents/{again['task']['id']}")


async def test_stall_fails_and_cleans_up(client, storage, torrent, fast):
    from main import app

    torrent.stall = True
    added = await add_file(client, make_torrent("pack", FILES[:2]))
    await start(client, added["task"]["id"], path(storage))
    task = await wait_task(client, added["task"]["id"])
    assert task["status"] == "failed" and task["error"]["code"] == "torrent_stalled"
    for child in await children(client, added["task"]["id"]):
        assert (await wait_task(client, child["id"]))["status"] == "cancelled"
    assert torrent.downloads == {}
    assert not list(torrent_job.settings.torrent.DIR.iterdir())
    assert await app.state.runtime.store.reserved_bytes() == 0


async def test_cancel_running_torrent(client, storage, torrent):
    torrent.stall = True
    added = await add_file(client, make_torrent("pack", FILES[:2]))
    task_id = added["task"]["id"]
    await start(client, task_id, path(storage))
    deadline = time.monotonic() + 10
    while not torrent.downloads and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    response = await client.delete(f"/uploads/torrents/{task_id}")
    assert response.status_code == 202
    task = await wait_task(client, task_id)
    assert task["status"] == "cancelled"
    for child in await children(client, task_id):
        assert (await wait_task(client, child["id"]))["status"] == "cancelled"
    assert torrent.downloads == {}


async def test_daemon_error_fails_torrent(client, storage, torrent):
    torrent.fail = True
    added = await add_file(client, make_torrent("x.txt"))
    await start(client, added["task"]["id"], path(storage))
    task = await wait_task(client, added["task"]["id"])
    assert task["status"] == "failed" and task["error"]["code"] == "torrent_failed"


async def test_insufficient_disk(client, storage, monkeypatch):
    from main import app

    added = await add_file(client, make_torrent("x.txt"))
    monkeypatch.setattr(app.state.runtime.disk, "min_free", 1 << 62)
    response = await client.post(
        f"/uploads/torrents/{added['task']['id']}/start", json={"path": path(storage)}
    )
    assert response.status_code == 507
    assert response.json()["error"]["code"] == "insufficient_storage"
    assert (await children(client, added["task"]["id"])) == []
    await client.delete(f"/uploads/torrents/{added['task']['id']}")


async def test_daily_send_quota_queues_extra_files(
    client, storage, make_user, monkeypatch
):
    from src.config import settings

    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_DAY_USER, "limit", 2)
    user = await make_user("quota", "admin")
    three = await add_file(
        user, make_torrent("p", [(["a"], 1), (["b"], 1), (["c"], 1)])
    )
    response = await user.post(
        f"/uploads/torrents/{three['task']['id']}/start",
        json={"path": path(storage), "encrypt": False},
    )
    assert response.status_code == 202, response.text
    kids = []
    for _ in range(600):
        kids = await children(user, three["task"]["id"])
        states = [
            "done" if kid["status"] == "done" else (kid["waiting"] or {}).get("code")
            for kid in kids
        ]
        if sorted(states, key=str) == ["done", "done", "send_quota"]:
            break
        await asyncio.sleep(0.05)
    assert sorted(states, key=str) == ["done", "done", "send_quota"]
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_DAY_USER, "limit", 10)
    for kid in kids:
        assert (await wait_task(user, kid["id"]))["status"] == "done"
    assert (await wait_task(user, three["task"]["id"]))["status"] == "done"


async def sent(user, scope: str) -> int:
    import main

    count, _ = await main.app.state.runtime.rate_limits.hit(
        f"{scope}:user:{user.user_id}", 10_000, 86400, False
    )
    return count - 1


async def test_send_quota_counts_every_torrent_file(storage, make_user):
    user = await make_user("counted", "admin")
    added = await add_file(
        user, make_torrent("q", [(["a"], 1), (["b"], 1), (["c"], 1)])
    )
    await start(user, added["task"]["id"], path(storage, "q"))
    assert (await wait_task(user, added["task"]["id"]))["status"] == "done"
    for child in await children(user, added["task"]["id"]):
        await wait_task(user, child["id"])
    assert await sent(user, "telegram_send_minute") == 3
    assert await sent(user, "telegram_send_day") == 3


async def test_daily_upload_volume_counts_torrent_files(client, storage, make_user):
    import main

    await client.patch(
        "/telegram/guard/config", json={"daily_upload_gb": 60 / 1024**3 + 1e-12}
    )
    user = await make_user(
        "volume", "user", {"path": path(storage, "v"), "can_upload": True}
    )
    added = await add_file(user, make_torrent("v", [(["a"], 50), (["b"], 50)]))
    response = await user.post(
        f"/uploads/torrents/{added['task']['id']}/start",
        json={"path": path(storage, "v"), "encrypt": False},
    )
    assert response.status_code == 429
    assert response.json()["error"]["code"] == "daily_upload_limit"
    await start(user, added["task"]["id"], path(storage, "v"), files=[1])
    _, used, _ = await main.app.state.runtime.rate_limits.volume(
        f"upload_bytes:user:{user.user_id}", 0, 10_000, 86400
    )
    assert used == 50
    assert (await wait_task(user, added["task"]["id"]))["status"] == "done"
    for child in await children(user, added["task"]["id"]):
        await wait_task(user, child["id"])


async def test_torrent_sends_run_as_background(client, storage, torrent, telegram):
    from src.infrastructure.integrations.telegram.guard import BACKGROUND

    flags = []
    original = telegram.send

    async def send(*args, **kwargs):
        flags.append(BACKGROUND.get())
        return await original(*args, **kwargs)

    telegram.send = send
    added = await add_file(client, make_torrent("bg.txt"))
    await start(client, added["task"]["id"], path(storage, "bg"))
    assert (await wait_task(client, added["task"]["id"]))["status"] == "done"
    for child in await children(client, added["task"]["id"]):
        assert (await wait_task(client, child["id"]))["status"] == "done"
    assert flags and all(flags)
