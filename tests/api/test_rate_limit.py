import asyncio
import time
import uuid

from httpx import ASGITransport, AsyncClient

import main
from src.application.services.send_queue import POLL as SEND_POLL
from src.config import settings
from tests.api.conftest import Remote, path, wait_task
from tests.factories import make_image


def code(response) -> str:
    return response.json()["error"]["code"]


def limited(response) -> bool:
    return response.status_code == 429 and code(response) == "rate_limited"


async def test_general_rule_counts_cookie_and_api_key_per_user(
    client, make_user, monkeypatch
):
    user = await make_user("scripted")
    created = await client.post(f"/users/{user.user_id}/api-keys", json={"name": "k"})
    monkeypatch.setattr(settings.rate_limit.API_USER, "limit", 2)
    assert (await user.get("/account/settings")).status_code == 200
    async with AsyncClient(
        transport=ASGITransport(main.app),
        base_url="http://test/api",
        headers={"X-API-Key": created.json()["key"]},
    ) as keyed:
        assert (await keyed.get("/account/settings")).status_code == 200
        response = await keyed.get("/storages")
    assert limited(response)
    assert 0 < int(response.headers["retry-after"]) <= 60


async def test_upload_rule_rejects_before_reading_body(client, storage, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.UPLOAD_USER, "limit", 1)
    params = {"path": path(storage, "a.jpg"), "encrypt": "false"}
    first = await client.post("/uploads", params=params, content=make_image())
    assert first.status_code == 202
    params["path"] = path(storage, "b.jpg")
    second = await client.post("/uploads", params=params, content=make_image())
    assert limited(second) and int(second.headers["retry-after"]) > 0
    url = await client.post(
        "/uploads/from-url",
        json={"url": "https://example.com/a.pdf", "path": path(storage, "c.pdf")},
    )
    assert limited(url)


async def test_file_reads_skip_general_rule(client, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.API_USER, "limit", 1)
    monkeypatch.setattr(settings.rate_limit.FILE_READ_USER, "limit", 4)
    missing = uuid.uuid4()
    urls = [
        f"/files/{missing}/thumb",
        f"/files/{missing}/download",
        f"/tasks/{missing}/archive",
        f"/files/{missing}/thumb",
    ]
    for url in urls:
        assert (await client.get(url)).status_code == 404
    assert limited(await client.get(f"/files/{missing}/thumb"))
    assert (await client.get("/account/settings")).status_code == 200
    assert limited(await client.get("/account/settings"))


async def test_health_is_limited_by_ip(client, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.HEALTH_IP, "limit", 1)
    assert (await client.get("/health")).status_code in (200, 503)
    assert limited(await client.get("/health"))


async def test_telegram_login_rule(client, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_LOGIN_USER, "limit", 1)
    await client.post("/telegram/api/code", json={"phone": "+10000000000"})
    assert limited(await client.post("/telegram/api/code", json={"phone": "+1"}))


async def test_password_change_is_limited_per_user(make_user, login_as):
    guessed = await make_user("guessed")
    other = await make_user("bystander")
    for _ in range(10):
        response = await guessed.post(
            "/auth/password",
            json={"current_password": "wrong", "new_password": "new-password"},
        )
        assert response.status_code == 401
    response = await guessed.post(
        "/auth/password",
        json={"current_password": "guessed-password", "new_password": "new-password"},
    )
    assert limited(response)
    retry_after = int(response.headers["retry-after"])
    assert 0 < retry_after <= 900
    assert response.json()["error"]["retry_after"] == retry_after
    await login_as("guessed", "guessed-password")
    response = await other.post(
        "/auth/password",
        json={"current_password": "bystander-password", "new_password": "new-password"},
    )
    assert response.status_code == 204


async def test_disabled_flag_turns_every_rule_off(client, monkeypatch):
    monkeypatch.setattr(settings.rate_limit, "ENABLED", False)
    monkeypatch.setattr(settings.rate_limit.API_USER, "limit", 1)
    for _ in range(3):
        assert (await client.get("/account/settings")).status_code == 200


async def parked(client, task_id: str, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    task = {}
    while time.monotonic() < deadline:
        task = (await client.get(f"/tasks/{task_id}")).json()
        if (task.get("waiting") or {}).get("code") == "send_quota":
            return task
        assert task["status"] not in ("done", "failed", "cancelled"), task
        await asyncio.sleep(0.02)
    raise AssertionError(f"task {task_id} did not wait for the send quota: {task}")


async def test_over_quota_uploads_wait_on_the_server_in_order(
    client, storage, make_user, monkeypatch
):
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_MINUTE_USER, "limit", 2)
    user = await make_user(
        "sender", "user", {"path": path(storage, "in"), "can_upload": True}
    )
    ids = []
    for index in range(4):
        response = await user.post(
            "/uploads",
            params={"path": path(storage, f"in/{index}.jpg"), "encrypt": "false"},
            content=make_image(),
        )
        assert response.status_code == 202, response.text
        ids.append(response.json()["id"])
        if index < 2:
            assert (await wait_task(user, ids[index]))["status"] == "done"
    third = await parked(user, ids[2])
    fourth = await parked(user, ids[3])
    assert third["status"] == "queued" and third["waiting"]["until"]
    assert 0 < third["waiting"]["seconds"] <= 60
    assert fourth["waiting"]["code"] == "send_quota"
    for index in range(3):
        response = await client.post(
            "/uploads",
            params={"path": path(storage, f"root/{index}.jpg"), "encrypt": "false"},
            content=make_image(),
        )
        assert (await wait_task(client, response.json()["id"]))["status"] == "done"
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_MINUTE_USER, "limit", 3)
    assert (await wait_task(user, ids[2]))["status"] == "done"
    await asyncio.sleep(SEND_POLL * 2)
    still = (await user.get(f"/tasks/{ids[3]}")).json()
    assert still["waiting"]["code"] == "send_quota"
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_MINUTE_USER, "limit", 10)
    assert (await wait_task(user, ids[3]))["status"] == "done"


async def test_parked_upload_can_be_cancelled(client, storage, make_user, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_DAY_USER, "limit", 1)
    user = await make_user("daily", "admin")
    ids = []
    for name in ("a.bin", "b.bin"):
        response = await user.post(
            "/uploads",
            params={"path": path(storage, name), "encrypt": "false"},
            content=b"x" * 10,
        )
        assert response.status_code == 202, response.text
        ids.append(response.json()["id"])
        if name == "a.bin":
            assert (await wait_task(user, ids[0]))["status"] == "done"
    waiting = (await parked(user, ids[1]))["waiting"]
    assert waiting["seconds"] > 3600
    cancelled = await user.post(f"/tasks/{ids[1]}/cancel")
    assert cancelled.json()["status"] == "cancelled"
    store = main.app.state.runtime.store
    for _ in range(100):
        if not await store.send_parked(user.user_id):
            break
        await asyncio.sleep(0.05)
    assert await store.send_parked(user.user_id) == []


async def test_storage_create_is_limited(client, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.STORAGE_CREATE_USER, "limit", 1)
    first = await client.post("/storages", json={"name": "one"})
    assert first.status_code == 201
    assert limited(await client.post("/storages", json={"name": "two"}))


async def sends(user, scope: str) -> int:
    count, _ = await main.app.state.runtime.rate_limits.hit(
        f"{scope}:user:{user.user_id}", 10_000, 86400, False
    )
    return count - 1


async def test_batch_over_minute_limit_accepts_all_and_records_sent(
    client, storage, make_user, remote, monkeypatch
):
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_MINUTE_USER, "limit", 2)
    user = await make_user("batcher", "admin")
    Remote.files["/a.jpg"] = make_image()
    items = [
        {"url": f"{remote}/a.jpg", "path": path(storage, f"batch/{index}.jpg")}
        for index in range(4)
    ]
    body = (await user.post("/uploads/batch", json={"items": items})).json()
    assert [item["error"] for item in body["items"]] == [None] * 4
    ids = [item["task"]["id"] for item in body["items"]]
    done = []
    for _ in range(600):
        tasks = [(await user.get(f"/tasks/{task_id}")).json() for task_id in ids]
        done = [task for task in tasks if task["status"] == "done"]
        waiting = [
            task
            for task in tasks
            if (task["waiting"] or {}).get("code") == "send_quota"
        ]
        if len(done) == 2 and len(waiting) == 2:
            break
        await asyncio.sleep(0.05)
    assert len(done) == 2
    assert await sends(user, "telegram_send_day") == 2
    assert await sends(user, "telegram_send_minute") == 2
    monkeypatch.setattr(settings.rate_limit.TELEGRAM_SEND_MINUTE_USER, "limit", 10)
    for task_id in ids:
        assert (await wait_task(user, task_id))["status"] == "done"
    assert await sends(user, "telegram_send_day") == 4


async def test_rejected_uploads_record_no_send(
    client, storage, make_user, telegram, monkeypatch
):
    user = await make_user(
        "rejected", "user", {"path": path(storage, "r"), "can_upload": True}
    )
    telegram.delay = 1
    params = {"path": path(storage, "r/a.bin"), "encrypt": "false"}
    first = await user.post("/uploads", params=params, content=b"x" * 100)
    assert first.status_code == 202
    busy = await user.post("/uploads", params=params, content=b"x" * 100)
    assert code(busy) == "upload_in_progress"
    monkeypatch.setattr(settings.upload, "USER_DISK_QUOTA_MB", 1)
    big = await user.post(
        "/uploads",
        params={"path": path(storage, "r/b.bin"), "encrypt": "false"},
        content=b"x" * (2 * 1024 * 1024),
    )
    assert code(big) == "temp_quota_exceeded"
    telegram.delay = 0
    await wait_task(user, first.json()["id"])
    assert await sends(user, "telegram_send_minute") == 1
    assert await sends(user, "telegram_send_day") == 1
