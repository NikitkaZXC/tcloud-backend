import os

import pytest

import main
from src.infrastructure.cache import TaskStore
from src.infrastructure.database.repositories import FileRepository
from src.infrastructure.integrations import TelegramUnauthorizedError
from tests.api.conftest import path, upload
from tests.api.test_file_parts import small_parts
from tests.api.test_tasks import (
    crashed_after_send,
    file_rows,
    redeliver,
    sessions,
    telegram_ready,
)
from tests.factories import make_image

__all__ = ["sessions", "small_parts"]


@pytest.fixture
def broken_commit_mark(monkeypatch):
    calls = []

    def use(error: Exception, **before) -> list:
        update = TaskStore.update

        async def broken(self, task_id, **values):
            if values.get("committed") and not calls:
                calls.append(task_id)
                if before:
                    await update(self, task_id, **before)
                raise error
            await update(self, task_id, **values)

        monkeypatch.setattr(TaskStore, "update", broken)
        return calls

    return use


async def content(client, file_id: str) -> bytes:
    response = await client.get(f"/files/{file_id}/download")
    assert response.status_code == 200, response.text
    return response.content


@pytest.mark.parametrize("before", [{}, {"cancel": True}])
async def test_error_after_commit_keeps_the_new_file(
    client, telegram, storage, broken_commit_mark, before
):
    calls = broken_commit_mark(ConnectionError("redis is down"), **before)
    data = os.urandom(3000)
    task = await upload(client, path(storage, "n.bin"), data, encrypt="false")
    assert calls and task["status"] == "done" and task["error"] is None
    assert len(telegram.messages()) == 1
    assert await content(client, task["file"]["uuid"]) == data


@pytest.mark.parametrize(
    "error", [ConnectionError("redis is down"), TelegramUnauthorizedError("signed out")]
)
async def test_error_after_commit_keeps_the_replaced_file(
    client, telegram, storage, broken_commit_mark, error
):
    target = path(storage, "r.bin")
    first = await upload(client, target, os.urandom(3000), encrypt="false")
    calls = broken_commit_mark(error)
    data = os.urandom(4000)
    task = await upload(client, target, data, encrypt="false", on_conflict="replace")
    assert calls and task["status"] == "done"
    assert task["file"]["uuid"] == first["file"]["uuid"]
    assert await content(client, task["file"]["uuid"]) == data
    sent = task["file"]["telegram"]
    assert list(telegram.chats[sent["chat_id"]]["messages"]) == [sent["message_id"]]


async def test_error_after_commit_keeps_parts_and_warnings(
    client, telegram, storage, broken_commit_mark, small_parts
):
    calls = broken_commit_mark(ConnectionError("redis is down"))
    image = make_image(size=(400, 300))
    task = await upload(
        client, path(storage, "p.jpg"), image, send_as="media", encrypt="false"
    )
    assert calls and task["status"] == "done"
    assert [item["code"] for item in task["warning_details"]] == [
        "too_big_sent_as_file"
    ]
    assert len(telegram.messages()) > 1
    assert await content(client, task["file"]["uuid"]) == image


async def test_failed_lookup_keeps_the_messages(
    client, telegram, storage, broken_commit_mark, monkeypatch
):
    async def down(self, file_ids):
        raise ConnectionError("postgres is down")

    broken_commit_mark(ConnectionError("redis is down"))
    data = os.urandom(3000)
    target = path(storage, "l.bin")
    with monkeypatch.context() as patch:
        patch.setattr(FileRepository, "messages_of", down)
        task = await upload(client, target, data, encrypt="false")
    assert task["status"] == "failed" and task["error"]["code"] == "internal"
    assert len(telegram.messages()) == 1
    found = await client.get("/files/by-path", params={"path": target})
    assert await content(client, found.json()["uuid"]) == data


async def test_error_before_commit_deletes_the_messages(
    client, telegram, storage, monkeypatch
):
    target = path(storage, "b.bin")
    data = os.urandom(3000)
    first = await upload(client, target, data, encrypt="false")

    async def broken(self, file_id, values):
        raise ConnectionError("postgres is down")

    monkeypatch.setattr(FileRepository, "update", broken)
    task = await upload(
        client, target, os.urandom(4000), encrypt="false", on_conflict="replace"
    )
    assert task["status"] == "failed"
    assert len(telegram.messages()) == 1
    assert await content(client, first["file"]["uuid"]) == data


async def test_redelivery_after_commit_finds_a_moved_file(
    client, telegram, storage, worker, sessions
):
    task = await telegram_ready(client, storage, telegram, claimed=True)
    store = main.app.state.runtime.store
    file_id = await crashed_after_send(store, telegram, task)
    await redeliver(worker, task["id"])
    async with sessions() as session:
        await FileRepository(session).update(file_id, {"name": "moved.jpg"})
        await session.commit()
    other = await upload(client, task["path"], make_image(), encrypt="false")
    assert other["status"] == "done"
    raw = await store.get(task["id"])
    await store.update(
        task["id"],
        status="running",
        committed=False,
        beat_at=0,
        params={**raw["params"], "on_conflict": "skip"},
    )
    await redeliver(worker, task["id"])
    done = (await client.get(f"/tasks/{task['id']}")).json()
    assert done["status"] == "done" and done["file"]["uuid"] == str(file_id)
    assert len(telegram.messages()) == len(await file_rows(sessions)) == 2
