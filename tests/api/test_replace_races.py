import asyncio
import os
import threading
from uuid import UUID

import pytest
from sqlalchemy import update

import main
from src.infrastructure.database.models import FileDB
from src.infrastructure.database.session import session_factory
from src.infrastructure.integrations import (
    TelegramMessageGoneError,
    TelegramUnavailableError,
)
from tests.api.conftest import listing, path, start_upload, upload, wait_task
from tests.api.test_file_parts import small_parts
from tests.api.test_tasks import redeliver
from tests.api.test_trash import expire_all, purge

__all__ = ["small_parts"]


def pause_after_send(telegram) -> tuple[threading.Event, threading.Event]:
    sent, go = threading.Event(), threading.Event()

    async def hook():
        telegram.sent_hook = None
        sent.set()
        await asyncio.to_thread(go.wait, 10)

    telegram.sent_hook = hook
    return sent, go


async def test_replace_after_target_deleted_keeps_new_file(client, storage, telegram):
    target = path(storage, "r.bin")
    first = await upload(client, target, os.urandom(5000), encrypt="false")
    file_id = first["file"]["uuid"]
    sent, go = pause_after_send(telegram)
    data = os.urandom(7000)
    task_id = await start_upload(
        client, target, data, encrypt="false", on_conflict="replace"
    )
    assert await asyncio.to_thread(sent.wait, 10)
    assert (await client.delete(f"/files/{file_id}")).status_code == 200
    go.set()
    task = await wait_task(client, task_id)
    assert task["status"] == "done"
    meta = await client.get(f"/files/{file_id}")
    assert meta.status_code == 200 and meta.json()["size"] == len(data)
    by_path = await client.get("/files/by-path", params={"path": target})
    assert by_path.status_code == 200
    assert (await client.get(f"/files/{file_id}/download")).content == data


async def test_gone_message_keeps_row_replaced_meanwhile(client, storage, monkeypatch):
    done = await upload(
        client, path(storage, "g.bin"), os.urandom(3000), encrypt="false"
    )
    file_id = UUID(done["file"]["uuid"])
    media = main.app.state.runtime.media

    async def load(telegram, chat_id, message_id):
        async with session_factory() as session:
            await session.execute(
                update(FileDB).where(FileDB.id == file_id).values(tg_message_id=999999)
            )
            await session.commit()
        raise TelegramMessageGoneError("gone")

    monkeypatch.setattr(media, "load", load)
    assert (await client.get(f"/files/{file_id}/download")).status_code == 404
    monkeypatch.undo()
    assert (await client.get(f"/files/{file_id}")).status_code == 200


async def test_replace_finishes_when_old_messages_cannot_be_deleted(
    client, storage, telegram, worker, monkeypatch
):
    target = path(storage, "s.bin")
    first = await upload(client, target, os.urandom(4000), encrypt="false")
    old = first["file"]["telegram"]["message_id"]
    chat_id = first["file"]["telegram"]["chat_id"]
    delete = telegram.delete

    async def broken(chat, message_ids):
        raise TelegramUnavailableError("network is down")

    monkeypatch.setattr(telegram, "delete", broken)
    task = await upload(
        client, target, os.urandom(5000), encrypt="false", on_conflict="replace"
    )
    assert task["status"] == "done"
    assert old in telegram.chats[chat_id]["messages"]
    store = main.app.state.runtime.store
    assert (await store.get(task["id"]))["stale"] == [old]
    monkeypatch.setattr(telegram, "delete", delete)
    await store.update(task["id"], status="running", committed=False, beat_at=0)
    await redeliver(worker, task["id"])
    assert (await client.get(f"/tasks/{task['id']}")).json()["status"] == "done"
    assert old not in telegram.chats[chat_id]["messages"]
    assert (await client.get(f"/files/{first['file']['uuid']}")).status_code == 200


def pause_delete(telegram, monkeypatch) -> tuple[threading.Event, threading.Event]:
    waiting, go = threading.Event(), threading.Event()
    delete = telegram.delete

    async def paused(chat_id, message_ids):
        if not waiting.is_set():
            waiting.set()
            await asyncio.to_thread(go.wait, 10)
        await delete(chat_id, message_ids)

    monkeypatch.setattr(telegram, "delete", paused)
    return waiting, go


async def replace_during(client, telegram, monkeypatch, target, request) -> tuple:
    waiting, go = pause_delete(telegram, monkeypatch)
    running = asyncio.create_task(request)
    assert await asyncio.to_thread(waiting.wait, 10)
    data = os.urandom(7000)
    task = await upload(client, target, data, encrypt="false", on_conflict="replace")
    assert task["status"] == "done"
    go.set()
    return await running, data


async def assert_stored(client, target: str, data: bytes) -> None:
    found = await client.get("/files/by-path", params={"path": target})
    assert found.status_code == 200, found.text
    content = await client.get(f"/files/{found.json()['uuid']}/download")
    assert content.status_code == 200 and content.content == data


@pytest.mark.parametrize("parted", [False, True])
async def test_file_delete_keeps_version_uploaded_meanwhile(
    client, storage, telegram, monkeypatch, no_trash, request, parted
):
    if parted:
        request.getfixturevalue("small_parts")
    target = path(storage, "a.bin")
    first = await upload(client, target, os.urandom(5000), encrypt="false")
    response, data = await replace_during(
        client,
        telegram,
        monkeypatch,
        target,
        client.delete(f"/files/{first['file']['uuid']}"),
    )
    assert response.status_code == 200 and response.json() == {"trash_id": None}
    await assert_stored(client, target, data)


@pytest.mark.parametrize("clear", [False, True])
async def test_folder_delete_keeps_version_uploaded_meanwhile(
    client, storage, telegram, monkeypatch, no_trash, clear
):
    target = path(storage, "top/keep/a.bin")
    await upload(client, target, os.urandom(5000), encrypt="false")
    await upload(
        client, path(storage, "top/drop/b.bin"), os.urandom(3000), encrypt="false"
    )
    top = path(storage, "top")
    response, data = await replace_during(
        client,
        telegram,
        monkeypatch,
        target,
        (
            client.post(f"/storages/{storage['id']}/clear")
            if clear
            else client.delete("/folders", params={"path": top})
        ),
    )
    assert response.status_code == 200, response.text
    await assert_stored(client, target, data)
    listed = await listing(client, top)
    assert [item["name"] for item in listed["items"]] == ["keep"]
    assert len(telegram.messages()) == 1
    again = await client.delete("/folders", params={"path": top})
    assert again.status_code == 200 and again.json()["deleted_files"] == 1
    assert telegram.messages() == []
    gone = await client.get("/folders", params={"path": top})
    assert gone.status_code == 404


async def test_restore_keeps_version_uploaded_meanwhile(
    client, storage, telegram, monkeypatch
):
    target = path(storage, "t.bin")
    trashed = os.urandom(3000)
    first = await upload(client, target, trashed, encrypt="false")
    deleted = await client.delete(f"/files/{first['file']['uuid']}")
    restore = f"/trash/{deleted.json()['trash_id']}/restore"
    await upload(client, target, os.urandom(4000), encrypt="false")
    response, data = await replace_during(
        client,
        telegram,
        monkeypatch,
        target,
        client.post(restore, params={"on_conflict": "replace"}),
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "conflict"
    await assert_stored(client, target, data)
    again = await client.post(restore, params={"on_conflict": "replace"})
    assert again.status_code == 200 and again.json()["replaced"] == 1
    await assert_stored(client, target, trashed)
    assert len(telegram.messages()) == 1


async def test_purge_keeps_version_uploaded_meanwhile(
    client, storage, telegram, monkeypatch
):
    target = path(storage, "p.bin")
    first = await upload(client, target, os.urandom(5000), encrypt="false")
    sent, send = pause_after_send(telegram)
    data = os.urandom(7000)
    task_id = await start_upload(
        client, target, data, encrypt="false", on_conflict="replace"
    )
    assert await asyncio.to_thread(sent.wait, 10)
    await client.delete(f"/files/{first['file']['uuid']}")
    await expire_all()
    waiting, go = pause_delete(telegram, monkeypatch)
    running = asyncio.create_task(purge())
    assert await asyncio.to_thread(waiting.wait, 10)
    send.set()
    assert (await wait_task(client, task_id))["status"] == "done"
    go.set()
    await running
    await assert_stored(client, target, data)
