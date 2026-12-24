import asyncio

import pytest
from sqlalchemy import select, text

import main
from src.application.services import PersonalStorages
from src.infrastructure.database.models import StorageDB
from src.infrastructure.database.session import session_factory
from src.infrastructure.integrations import (
    TelegramDailyLimitError,
    TelegramUnavailableError,
)
from tests.api.conftest import listing, own_storage, path, start_upload, upload
from tests.api.test_registration import anonymous, code, register, user_id
from tests.factories import PDF

__all__ = ["anonymous"]


async def execute(statement: str) -> None:
    async with session_factory() as session:
        await session.execute(text(statement))
        await session.commit()


async def personal_titles(client) -> list[str]:
    listed = (await client.get("/storages")).json()
    return sorted(item["name"] for item in listed if item["personal"])


def titles(telegram) -> list[str]:
    return sorted(chat["title"] for chat in telegram.chats.values())


def slow_create(telegram, monkeypatch) -> None:
    create = telegram.create_channel

    async def slow(title: str, about: str) -> int:
        await asyncio.sleep(0.1)
        return await create(title, about)

    monkeypatch.setattr(telegram, "create_channel", slow)


def failing(error: Exception, only: str | None = None, call=None):
    async def fail(*args):
        if only is None or only in args:
            raise error
        return await call(*args)

    return fail


async def test_only_admins_create_and_delete(client, make_user, storage):
    user = await make_user("plain")
    admin = await make_user("boss", "admin")
    mine = await own_storage(user)
    assert mine["name"] == "PLAIN" and mine["owner_id"] == user.user_id
    response = await user.post("/storages", json={"name": "Extra"})
    assert response.status_code == 403 and code(response) == "forbidden"
    created = await admin.post("/storages", json={"name": "Extra"})
    assert created.status_code == 201 and created.json()["personal"] is False
    extra = created.json()["id"]
    await execute(f"UPDATE storages SET owner_id = '{user.user_id}' WHERE id='{extra}'")
    response = await user.delete(f"/storages/{extra}")
    assert response.status_code == 403 and code(response) == "forbidden"
    assert (await user.delete(f"/storages/{mine['id']}")).status_code == 403
    for manager in (admin, client):
        for params in ({}, {"keep_channel": True}):
            response = await manager.delete(f"/storages/{mine['id']}", params=params)
            assert response.status_code == 409 and code(response) == "personal_storage"
    assert (await admin.delete(f"/storages/{extra}")).status_code == 204


async def test_name_is_fixed_but_description_changes(client, make_user, telegram):
    user = await make_user("named")
    mine = await own_storage(user)
    url = f"/storages/{mine['id']}"
    for actor in (user, client):
        response = await actor.patch(url, json={"name": "x", "description": "x"})
        assert response.status_code == 409 and code(response) == "personal_storage"
    chat = telegram.chats[mine["telegram"]["chat_id"]]
    assert (chat["title"], chat["about"]) == ("NAMED", "")
    response = await user.patch(url, json={"description": "about me"})
    assert response.status_code == 200
    assert response.json()["description"] == "about me"
    assert response.json()["name"] == "NAMED"


async def test_approval_creates_the_storage(client, anonymous, telegram, monkeypatch):
    await register(anonymous, "New.User")
    ident = await user_id(client, "New.User")
    assert telegram.chats == {}
    slow_create(telegram, monkeypatch)
    responses = await asyncio.gather(
        *(client.post(f"/users/{ident}/approve") for _ in range(3))
    )
    assert sorted(response.status_code for response in responses) == [200, 409, 409]
    assert titles(telegram) == ["NEW.USER"]
    listed = (await client.get("/storages")).json()
    assert [(item["personal"], item["owner_id"]) for item in listed] == [(True, ident)]
    drives = (await client.get("/webdav/drives")).json()
    assert "new.user" in str(drives)


async def test_failed_approval_keeps_the_user_pending(
    client, anonymous, telegram, monkeypatch
):
    await register(anonymous, "retry")
    ident = await user_id(client, "retry")
    with monkeypatch.context() as patch:
        patch.setattr(
            telegram, "create_channel", failing(TelegramUnavailableError("down"))
        )
        response = await client.post(f"/users/{ident}/approve")
        assert response.status_code == 503 and code(response) == "telegram_unavailable"
        response = await client.post(
            "/users", json={"login": "never", "password": "never-password"}
        )
        assert response.status_code == 503
    user = (await client.get(f"/users/{ident}")).json()
    assert user["pending"] is True
    logins = {item["login"] for item in (await client.get("/users")).json()}
    assert "never" not in logins
    assert (await client.get("/storages")).json() == []
    assert (await client.post(f"/users/{ident}/approve")).status_code == 200
    assert titles(telegram) == ["RETRY"]


async def test_failed_database_step_drops_the_channel(
    client, anonymous, telegram, monkeypatch
):
    await register(anonymous, "orphan")
    ident = await user_id(client, "orphan")
    with monkeypatch.context() as patch:
        patch.setattr(
            "src.application.services.storage.issue_password",
            failing(TelegramUnavailableError("stands for a database error")),
        )
        assert (await client.post(f"/users/{ident}/approve")).status_code == 503
    assert telegram.chats == {}
    assert (await client.get(f"/users/{ident}")).json()["pending"] is True


async def test_admin_created_accounts_and_role_changes(client, make_user, telegram):
    admin = await make_user("chief", "admin")
    await make_user("Worker")
    assert titles(telegram) == ["CHIEF", "WORKER"]
    assert await personal_titles(client) == ["CHIEF", "WORKER"]
    await client.patch(f"/users/{admin.user_id}", json={"role": "user"})
    assert await personal_titles(client) == ["CHIEF", "WORKER"]
    taken = await client.post(
        "/users", json={"login": "WORKER", "password": "worker-password"}
    )
    assert taken.status_code == 409 and len(telegram.chats) == 2


async def test_clear_goes_to_the_trash_and_back(client, make_user, telegram):
    user = await make_user("tidy")
    other = await make_user("other")
    mine = await own_storage(user)
    url = f"/storages/{mine['id']}/clear"
    empty = await user.post(url)
    assert empty.status_code == 200 and empty.json() == {
        "path": path(mine),
        "deleted_files": 0,
        "trash_id": None,
    }
    assert (await user.get("/trash")).json()["total"] == 0
    for name in ("root.pdf", "a/one.pdf", "a/b/two.pdf"):
        assert (await upload(user, path(mine, name), PDF))["status"] == "done"
    assert (await other.post(url)).status_code == 403
    cleared = await user.post(url)
    assert cleared.status_code == 200 and cleared.json()["deleted_files"] == 3
    assert (await listing(user, path(mine)))["items"] == []
    assert len(telegram.messages()) == 3
    entry = (await user.get("/trash")).json()["items"][0]
    assert entry["id"] == cleared.json()["trash_id"]
    assert (entry["kind"], entry["name"], entry["files"]) == ("folder", "TIDY", 3)
    restored = await user.post(f"/trash/{entry['id']}/restore")
    assert restored.status_code == 200 and restored.json()["restored_files"] == 3
    root = await listing(user, path(mine))
    assert [item["name"] for item in root["items"]] == ["a", "root.pdf"]
    nested = await listing(user, path(mine, "a/b"))
    assert [item["name"] for item in nested["files"]] == ["two.pdf"]


async def test_clear_restores_over_new_files(make_user):
    user = await make_user("again")
    mine = await own_storage(user)
    await upload(user, path(mine, "root.pdf"), PDF)
    entry = (await user.post(f"/storages/{mine['id']}/clear")).json()["trash_id"]
    await upload(user, path(mine, "root.pdf"), PDF)
    response = await user.post(f"/trash/{entry}/restore")
    assert response.status_code == 409
    response = await user.post(
        f"/trash/{entry}/restore", params={"on_conflict": "keep_both"}
    )
    assert response.status_code == 200 and response.json()["renamed"] == 1
    assert len((await listing(user, path(mine)))["files"]) == 2


async def test_clear_without_trash_deletes_only_this_storage(
    client, make_user, telegram, storage
):
    user = await make_user("strict")
    mine = await own_storage(user)
    await user.patch("/account/settings", json={"trash": {"enabled": False}})
    await upload(client, path(storage, "keep.pdf"), PDF)
    await upload(user, path(mine, "root.pdf"), PDF)
    await upload(user, path(mine, "a/one.pdf"), PDF)
    response = await user.post(f"/storages/{mine['id']}/clear")
    assert response.json() == {
        "path": path(mine),
        "deleted_files": 2,
        "trash_id": None,
    }
    assert len(telegram.messages()) == 1
    assert (await listing(user, path(mine)))["items"] == []
    assert len((await listing(client, path(storage)))["files"]) == 1


async def test_account_deletion_keeps_the_extras(client, make_user, telegram, storage):
    user = await make_user("leaver")
    mine = await own_storage(user)
    await upload(user, path(mine, "a.pdf"), PDF)
    await execute(
        f"UPDATE storages SET owner_id = '{user.user_id}' WHERE id = '{storage['id']}'"
    )
    assert (await client.delete(f"/users/{user.user_id}")).status_code == 204
    assert list(telegram.chats) == [storage["telegram"]["chat_id"]]
    listed = (await client.get("/storages")).json()
    assert [(item["id"], item["owner_id"]) for item in listed] == [
        (storage["id"], None)
    ]


async def test_busy_storage_or_telegram_error_keeps_the_account(
    client, make_user, telegram, monkeypatch
):
    user = await make_user("busy")
    mine = await own_storage(user)
    telegram.delay = 0.5
    await start_upload(user, path(mine, "slow.pdf"), PDF)
    response = await client.delete(f"/users/{user.user_id}")
    assert response.status_code == 409 and code(response) == "storage_busy"
    assert (await user.get("/users/me")).status_code == 200
    telegram.delay = 0
    assert (await upload(user, path(mine, "last.pdf"), PDF))["status"] == "done"
    while await main.app.state.runtime.store.storage_busy(mine["id"]):
        await asyncio.sleep(0.02)
    with monkeypatch.context() as patch:
        patch.setattr(
            telegram, "delete_channel", failing(TelegramUnavailableError("down"))
        )
        response = await client.delete(f"/users/{user.user_id}")
        assert response.status_code == 503
    assert (await user.get("/users/me")).status_code == 200
    assert len((await listing(user, path(mine)))["files"]) == 2
    assert (await client.delete(f"/users/{user.user_id}")).status_code == 204
    assert telegram.chats == {}


@pytest.fixture
async def legacy(client, make_user, anonymous, telegram):
    for login, role in (("one", "user"), ("two", "admin"), ("three", "user")):
        await make_user(login, role)
    await register(anonymous, "waiting")
    await execute("DELETE FROM storages")
    telegram.chats.clear()
    return PersonalStorages(main.app.state.runtime)


async def test_backfill_is_idempotent_and_survives_failures(
    client, legacy, telegram, monkeypatch
):
    with monkeypatch.context() as patch:
        patch.setattr(
            telegram,
            "create_channel",
            failing(TelegramUnavailableError("no"), "TWO", telegram.create_channel),
        )
        await legacy.fill()
    assert titles(telegram) == ["ONE", "THREE"]
    await asyncio.gather(legacy.fill(), legacy.fill())
    await legacy.fill()
    assert titles(telegram) == ["ONE", "THREE", "TWO"]
    assert await personal_titles(client) == ["ONE", "THREE", "TWO"]


async def test_backfill_stops_creating_at_the_daily_limit(
    legacy, telegram, monkeypatch
):
    tried = []

    async def spent(title: str, about: str) -> int:
        tried.append(title)
        raise TelegramDailyLimitError("spent")

    monkeypatch.setattr(telegram, "create_channel", spent)
    await legacy.fill()
    assert tried == ["ONE"]


async def test_backfill_renames_but_keeps_drives(client, legacy, telegram, monkeypatch):
    await legacy.fill()
    first, second, gone = telegram.chats
    async with session_factory() as session:
        drives = set(await session.scalars(select(StorageDB.dav_name)))
    telegram.chats[first]["title"] = "Old one"
    telegram.chats[second]["title"] = "Old two"
    lost = telegram.chats.pop(gone)
    await main.app.state.runtime.store.forget_channel(first)
    await main.app.state.runtime.store.forget_channel(second)
    await main.app.state.runtime.store.forget_channel(gone)
    edited = []
    edit = telegram.edit_title

    async def flaky(chat_id: int, title: str) -> None:
        edited.append(chat_id)
        if chat_id == first and len(edited) == 1:
            raise TelegramUnavailableError("down")
        await edit(chat_id, title)

    monkeypatch.setattr(telegram, "edit_title", flaky)
    await legacy.fill()
    assert titles(telegram) == ["Old one", "TWO"]
    await legacy.fill()
    await legacy.fill()
    assert titles(telegram) == ["ONE", "TWO"] and lost["title"] == "THREE"
    assert edited == [first, second, first]
    async with session_factory() as session:
        assert set(await session.scalars(select(StorageDB.dav_name))) == drives
