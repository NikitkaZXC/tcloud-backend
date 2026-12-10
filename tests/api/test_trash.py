import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, update

import main
from src.application.services import TrashPurger, pipeline
from src.config import settings
from src.infrastructure.database.models import FileDB, FolderDB, TrashEntryDB
from src.infrastructure.database.session import session_factory
from tests.api.conftest import build_archive, listing, path, upload
from tests.api.test_shares import anonymous, code, public, share, world
from tests.factories import PDF

__all__ = ["anonymous", "world"]


@pytest.fixture(autouse=True)
def fast_purge(monkeypatch):
    monkeypatch.setattr(settings.telegram, "TRASH_PURGE_PAUSE", 0)


async def stored(client, storage, name: str, data: bytes = PDF, **options) -> dict:
    task = await upload(client, path(storage, name), data, **options)
    assert task["status"] == "done", task
    return task["file"]


async def trash(client, **params) -> dict:
    response = await client.get("/trash", params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def set_trash(client, **values) -> None:
    response = await client.patch("/account/settings", json={"trash": values})
    assert response.status_code == 200, response.text


async def expire_all() -> None:
    async with session_factory() as session:
        await session.execute(
            update(TrashEntryDB).values(purge_at=func.now() - timedelta(seconds=1))
        )
        await session.commit()


async def purge() -> int:
    return await TrashPurger(main.app.state.runtime).purge()


def ids(telegram) -> set[int]:
    return {message for chat in telegram.chats.values() for message in chat["messages"]}


async def rows(model, *conditions) -> int:
    async with session_factory() as session:
        return await session.scalar(
            select(func.count()).select_from(model).where(*conditions)
        )


async def test_delete_moves_file_to_trash(client, telegram, storage):
    file = await stored(client, storage, "a/doc.pdf")
    assert (await client.delete(f"/files/{file['uuid']}")).status_code == 200
    assert len(telegram.messages()) == 1
    assert (await client.get(f"/files/{file['uuid']}")).status_code == 404
    assert (await listing(client, path(storage, "a")))["files"] == []
    found = await client.get("/files/search", params={"q": "doc"})
    assert found.json()["total"] == 0
    stats = (await client.get(f"/storages/{storage['id']}")).json()
    assert stats["files"] == 0 and stats["total_size"] == 0
    listed = await trash(client)
    assert listed["total"] == 1 and listed["purging"] == 0
    entry = listed["items"][0]
    assert entry | {"id": None, "deleted_at": None, "purge_at": None} == {
        "id": None,
        "storage_id": storage["id"],
        "storage_name": storage["name"],
        "path": path(storage, "a/doc.pdf"),
        "name": "doc.pdf",
        "kind": "file",
        "size": len(PDF),
        "files": 1,
        "deleted_by": "root",
        "deleted_at": None,
        "purge_at": None,
        "lost": False,
        "lost_files": 0,
    }
    kept = datetime.fromisoformat(entry["purge_at"]) - datetime.fromisoformat(
        entry["deleted_at"]
    )
    assert timedelta(days=29, hours=23) < kept < timedelta(days=30, minutes=1)
    restored = await client.post(f"/trash/{entry['id']}/restore")
    assert restored.status_code == 200 and restored.json() == {
        "path": path(storage, "a/doc.pdf"),
        "kind": "file",
        "restored_files": 1,
        "lost_files": 0,
        "replaced": 0,
        "renamed": 0,
    }
    assert (await client.get(f"/files/{file['uuid']}")).status_code == 200
    assert (await trash(client))["total"] == 0


async def test_folder_delete_is_one_entry(client, telegram, storage):
    for name in ("trip/a.pdf", "trip/day/b.pdf", "trip/day/c.pdf", "keep.pdf"):
        await stored(client, storage, name)
    response = await client.delete("/folders", params={"path": path(storage, "trip")})
    assert response.status_code == 200
    body = response.json()
    assert body["deleted_files"] == 3 and body["trash_id"]
    assert len(telegram.messages()) == 4
    root = await listing(client, path(storage))
    assert root["folders"] == [] and root["total_files"] == 1
    entry = (await trash(client))["items"][0]
    assert entry["id"] == body["trash_id"] and entry["kind"] == "folder"
    assert entry["files"] == 3 and entry["size"] == 3 * len(PDF)
    assert entry["name"] == "trip" and entry["path"] == path(storage, "trip")
    restored = await client.post(f"/trash/{entry['id']}/restore")
    assert restored.json()["restored_files"] == 3
    day = await listing(client, path(storage, "trip/day"))
    assert sorted(file["name"] for file in day["files"]) == ["b.pdf", "c.pdf"]


async def test_undo_selection_by_returned_trash_ids(client, storage):
    one = await stored(client, storage, "one.pdf")
    await stored(client, storage, "dir/two.pdf")
    ids = [
        (await client.delete(f"/files/{one['uuid']}")).json()["trash_id"],
        (await client.delete("/folders", params={"path": path(storage, "dir")})).json()[
            "trash_id"
        ],
    ]
    assert all(ids) and (await listing(client, path(storage)))["items"] == []
    for trash_id in ids:
        response = await client.post(f"/trash/{trash_id}/restore")
        assert response.status_code == 200
    root = await listing(client, path(storage))
    assert root["total_files"] == 2 and len(root["folders"]) == 1


async def test_trash_off_deletes_now(client, telegram, storage):
    await set_trash(client, enabled=False)
    file = await stored(client, storage, "doc.pdf")
    await stored(client, storage, "dir/x.pdf")
    response = await client.delete(f"/files/{file['uuid']}")
    assert response.status_code == 200 and response.json() == {"trash_id": None}
    response = await client.delete("/folders", params={"path": path(storage, "dir")})
    assert response.json()["trash_id"] is None
    assert telegram.messages() == [] and (await trash(client))["total"] == 0


async def test_settings_defaults_and_validation(client):
    assert (await client.get("/account/settings")).json()["trash"] == {
        "enabled": True,
        "retention_days": 30,
    }
    bad = await client.patch("/account/settings", json={"trash": {"retention_days": 5}})
    assert bad.status_code == 422
    await set_trash(client, retention_days=7)
    assert (await client.get("/account/settings")).json()["trash"] == {
        "enabled": True,
        "retention_days": 7,
    }


async def test_owner_setting_applies_to_grantee(world, telegram):
    await set_trash(world.owner, enabled=False)
    await set_trash(world.reader, enabled=True)
    response = await world.reader.delete(f"/files/{world.files['top.txt']}")
    assert response.status_code == 200 and response.json() == {"trash_id": None}
    assert (await trash(world.owner))["total"] == 0
    assert len(telegram.messages()) == 3
    await set_trash(world.owner, enabled=True, retention_days=1)
    await set_trash(world.reader, enabled=False)
    response = await world.reader.delete(f"/files/{world.files['docs/a.txt']}")
    assert response.status_code == 200 and len(telegram.messages()) == 3
    entry = (await trash(world.owner))["items"][0]
    assert response.json() == {"trash_id": entry["id"]}
    assert entry["deleted_by"] == "reader"
    kept = datetime.fromisoformat(entry["purge_at"]) - datetime.now(UTC)
    assert timedelta(hours=23) < kept < timedelta(days=1, minutes=1)


async def test_grantee_sees_only_own_entries(world):
    await world.reader.delete(f"/files/{world.files['docs/a.txt']}")
    await world.owner.delete(f"/files/{world.files['top.txt']}")
    mine = await trash(world.reader)
    assert [item["name"] for item in mine["items"]] == ["a.txt"]
    for actor in (world.owner, world.admin, world.root):
        assert (await trash(actor))["total"] == 2
    assert (await trash(world.other))["total"] == 0
    owners = next(
        item
        for item in (await trash(world.owner))["items"]
        if item["name"] == "top.txt"
    )
    response = await world.reader.post(f"/trash/{owners['id']}/restore")
    assert response.status_code == 404 and code(response) == "trash_entry_not_found"
    own = mine["items"][0]["id"]
    response = await world.reader.delete(f"/trash/{own}")
    assert response.status_code == 403
    response = await world.reader.delete(
        "/trash", params={"storage_id": world.storage["id"]}
    )
    assert response.status_code == 403
    response = await world.other.delete(f"/trash/{own}")
    assert response.status_code == 404
    grants = (await world.owner.get(f"/storages/{world.storage['id']}/grants")).json()
    grant = next(item for item in grants if item["login"] == "reader")
    response = await world.owner.patch(
        f"/storages/{world.storage['id']}/grants/{grant['id']}",
        json={"can_delete": False},
    )
    assert response.status_code == 200, response.text
    assert (await trash(world.reader))["total"] == 0
    assert (await world.reader.post(f"/trash/{own}/restore")).status_code == 404
    response = await world.owner.post(f"/trash/{own}/restore")
    assert response.status_code == 200


async def test_restore_conflicts(client, telegram, storage):
    first = await stored(client, storage, "a.pdf", b"%PDF-1.4 first")
    await client.delete(f"/files/{first['uuid']}")
    second = await stored(client, storage, "a.pdf", b"%PDF-1.4 second")
    entry = (await trash(client))["items"][0]
    response = await client.post(f"/trash/{entry['id']}/restore")
    assert response.status_code == 409 and code(response) == "conflict"
    assert response.json()["error"]["suggested_name"] == "a-2.pdf"
    response = await client.post(
        f"/trash/{entry['id']}/restore", params={"on_conflict": "keep_both"}
    )
    assert response.status_code == 200 and response.json()["renamed"] == 1
    assert response.json()["path"] == path(storage, "a-2.pdf")
    names = {
        file["name"]: file["uuid"]
        for file in (await listing(client, path(storage)))["files"]
    }
    assert names == {"a.pdf": second["uuid"], "a-2.pdf": first["uuid"]}
    await client.delete(f"/files/{second['uuid']}")
    third = await stored(client, storage, "a.pdf", b"%PDF-1.4 third")
    entry = (await trash(client))["items"][0]
    response = await client.post(
        f"/trash/{entry['id']}/restore", params={"on_conflict": "replace"}
    )
    assert response.status_code == 200 and response.json()["replaced"] == 1
    assert (await client.get(f"/files/{third['uuid']}")).status_code == 404
    assert (await client.get(f"/files/{second['uuid']}")).status_code == 200
    assert third["telegram"]["message_id"] not in ids(telegram)
    response = await client.post(
        f"/trash/{entry['id']}/restore", params={"on_conflict": "skip"}
    )
    assert response.status_code == 422


async def test_folder_restore_conflicts_count(client, storage):
    await stored(client, storage, "d/a.pdf")
    await stored(client, storage, "d/b.pdf")
    await client.delete("/folders", params={"path": path(storage, "d")})
    await stored(client, storage, "d/a.pdf")
    entry = (await trash(client))["items"][0]
    response = await client.post(f"/trash/{entry['id']}/restore")
    assert response.status_code == 409 and response.json()["error"]["conflicts"] == 1
    response = await client.post(
        f"/trash/{entry['id']}/restore", params={"on_conflict": "keep_both"}
    )
    assert response.json()["restored_files"] == 2
    page = await listing(client, path(storage, "d"))
    assert sorted(file["name"] for file in page["files"]) == [
        "a-2.pdf",
        "a.pdf",
        "b.pdf",
    ]
    assert await rows(FolderDB, FolderDB.storage_id == storage["id"]) == 1


async def test_restore_recreates_parents(client, storage):
    file = await stored(client, storage, "x/y/f.pdf")
    await client.delete(f"/files/{file['uuid']}")
    await client.delete("/folders", params={"path": path(storage, "x")})
    assert (await listing(client, path(storage)))["folders"] == []
    entries = {item["kind"]: item for item in (await trash(client))["items"]}
    response = await client.post(f"/trash/{entries['file']['id']}/restore")
    assert response.status_code == 200
    assert [
        file["name"] for file in (await listing(client, path(storage, "x/y")))["files"]
    ] == ["f.pdf"]
    response = await client.post(f"/trash/{entries['folder']['id']}/restore")
    assert response.status_code == 200 and response.json()["restored_files"] == 0
    assert await rows(FolderDB, FolderDB.storage_id == storage["id"]) == 2


async def test_name_reuse_after_trash(client, storage):
    old = await stored(client, storage, "docs/a.pdf")
    await client.delete("/folders", params={"path": path(storage, "docs")})
    created = await client.post("/folders", json={"path": path(storage, "docs")})
    assert created.status_code == 201
    new = await stored(client, storage, "docs/a.pdf")
    assert new["uuid"] != old["uuid"]
    assert await rows(FileDB, FileDB.storage_id == storage["id"]) == 2


async def test_replace_bypasses_trash(client, telegram, storage):
    first = await stored(client, storage, "a.pdf", b"%PDF-1.4 first")
    await stored(client, storage, "a.pdf", b"%PDF-1.4 second", on_conflict="replace")
    assert (await trash(client))["total"] == 0
    assert first["telegram"]["message_id"] not in ids(telegram)


async def test_trashed_invisible_to_links_access_and_archives(world, upload_session):
    folder_link = await share(world.owner, path=path(world.storage, "docs"))
    file_link = await share(world.owner, file_id=world.files["top.txt"])
    access = f"/storages/{world.storage['id']}/access"
    assert len((await world.owner.get(access)).json()) == 3
    await world.owner.delete("/folders", params={"path": path(world.storage, "docs")})
    await world.owner.delete(f"/files/{world.files['top.txt']}")
    for link in (folder_link, file_link):
        response = await world.anonymous.get(public(link["token"]))
        assert response.status_code == 404 and code(response) == "share_not_found"
    assert [item["kind"] for item in (await world.owner.get(access)).json()] == ["user"]
    shares = await world.owner.get(f"/storages/{world.storage['id']}/shares")
    assert shares.json() == []
    task, _ = await build_archive(world.owner, path(world.storage))
    assert task["archive"]["files"] == 1
    mimes = await world.owner.get("/files/search/mimes")
    assert sum(item["files"] for item in mimes.json()) == 1
    for entry in (await trash(world.owner))["items"]:
        response = await world.owner.post(f"/trash/{entry['id']}/restore")
        assert response.status_code == 200
    for link in (folder_link, file_link):
        assert (await world.anonymous.get(public(link["token"]))).status_code == 200


async def test_grant_on_trashed_folder_hidden_and_removed_on_purge(world):
    grants = f"/storages/{world.storage['id']}/grants"
    response = await world.owner.put(
        grants,
        json={
            "login": "other",
            "path": path(world.storage, "secret"),
            "can_read": True,
        },
    )
    assert response.status_code == 202
    accepted = await world.other.post(f"/invitations/{response.json()['id']}/accept")
    assert accepted.status_code == 200
    access = f"/storages/{world.storage['id']}/access"
    assert len((await world.owner.get(access)).json()) == 2
    await world.owner.delete("/folders", params={"path": path(world.storage, "secret")})
    assert len((await world.owner.get(access)).json()) == 1
    entry = (await trash(world.owner))["items"][0]
    assert (await world.owner.delete(f"/trash/{entry['id']}")).json() == {
        "entries": 1,
        "files": 1,
    }
    assert (await trash(world.owner))["purging"] == 1
    await purge()
    assert [item["login"] for item in (await world.owner.get(grants)).json()] == [
        "reader"
    ]
    assert (await trash(world.owner)) | {"items": None} == {
        "items": None,
        "total": 0,
        "limit": 50,
        "offset": 0,
        "has_more": False,
        "purging": 0,
    }


async def test_retention_purge_deletes_parts(client, telegram, storage, monkeypatch):
    monkeypatch.setattr(pipeline, "file_limit", lambda premium: 1000)
    big = await stored(client, storage, "big.bin", os.urandom(2500), encrypt="false")
    small = await stored(client, storage, "dir/s.pdf")
    keep = await stored(client, storage, "keep.pdf")
    assert len(telegram.messages()) == 5
    await client.delete(f"/files/{big['uuid']}")
    await client.delete("/folders", params={"path": path(storage, "dir")})
    assert await purge() == 0 and len(telegram.messages()) == 5
    await expire_all()
    assert await purge() == 2
    assert ids(telegram) == {keep["telegram"]["message_id"]}
    assert await rows(TrashEntryDB) == 0
    assert await rows(FolderDB, FolderDB.storage_id == storage["id"]) == 0
    assert small["uuid"] and (await trash(client))["total"] == 0


async def test_purge_waits_for_flood(client, telegram, storage, monkeypatch):
    from src.infrastructure.integrations import TelegramFloodWaitError

    file = await stored(client, storage, "a.pdf")
    await client.delete(f"/files/{file['uuid']}")
    await expire_all()
    real, calls = telegram.delete, []

    async def flaky(chat_id, message_ids):
        calls.append(list(message_ids))
        if len(calls) == 1:
            raise TelegramFloodWaitError(0)
        await real(chat_id, message_ids)

    monkeypatch.setattr(telegram, "delete", flaky)
    assert await purge() == 1
    assert len(calls) == 2 and telegram.messages() == []


async def test_lost_file_and_folder(client, telegram, storage):
    lone = await stored(client, storage, "lone.pdf")
    await stored(client, storage, "d/a.pdf")
    gone = await stored(client, storage, "d/b.pdf")
    await client.delete(f"/files/{lone['uuid']}")
    await client.delete("/folders", params={"path": path(storage, "d")})
    chat_id = lone["telegram"]["chat_id"]
    await telegram.delete_by_hand(
        chat_id, [lone["telegram"]["message_id"], gone["telegram"]["message_id"]]
    )
    entries = {item["kind"]: item for item in (await trash(client))["items"]}
    assert entries["file"]["lost"] is True and entries["file"]["lost_files"] == 1
    assert entries["folder"]["lost"] is True and entries["folder"]["lost_files"] == 1
    response = await client.post(f"/trash/{entries['file']['id']}/restore")
    assert response.status_code == 410 and code(response) == "trash_item_lost"
    response = await client.post(f"/trash/{entries['folder']['id']}/restore")
    assert response.json()["restored_files"] == 1 and response.json()["lost_files"] == 1
    assert (await client.delete(f"/trash/{entries['file']['id']}")).status_code == 200
    await purge()
    assert await rows(TrashEntryDB) == 0


async def test_empty_trash_per_storage_and_all(client, telegram, storage, make_user):
    other = (await client.post("/storages", json={"name": "Второе"})).json()
    for target in (storage, other):
        file = await stored(client, target, "a.pdf")
        await client.delete(f"/files/{file['uuid']}")
    user = await make_user("stranger")
    response = await user.delete("/trash", params={"storage_id": storage["id"]})
    assert response.status_code == 403
    assert (await user.delete("/trash")).json() == {"entries": 0, "files": 0}
    response = await client.delete("/trash", params={"storage_id": storage["id"]})
    assert response.json() == {"entries": 1, "files": 1}
    listed = await trash(client)
    assert [item["storage_id"] for item in listed["items"]] == [other["id"]]
    assert listed["purging"] == 1
    assert (await trash(client, storage_id=storage["id"]))["total"] == 0
    assert (await client.delete("/trash")).json() == {"entries": 1, "files": 1}
    assert await purge() == 2
    assert telegram.messages() == [] and await rows(TrashEntryDB) == 0


async def test_purge_runs_as_background_and_stops_on_breaker(
    client, telegram, storage, monkeypatch
):
    from src.infrastructure.integrations import TelegramPausedError
    from src.infrastructure.integrations.telegram.guard import BACKGROUND

    file = await stored(client, storage, "a.pdf")
    await client.delete(f"/files/{file['uuid']}")
    await expire_all()
    flags = []

    async def paused(chat_id, message_ids):
        flags.append(BACKGROUND.get())
        raise TelegramPausedError("paused")

    monkeypatch.setattr(telegram, "delete", paused)
    with pytest.raises(TelegramPausedError):
        await purge()
    assert flags == [True]
    assert len(telegram.messages()) == 1 and await rows(TrashEntryDB) == 1
