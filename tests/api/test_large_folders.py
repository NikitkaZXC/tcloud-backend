from uuid import UUID

import pytest
from sqlalchemy import text

from src.infrastructure.database.repositories import FileRepository
from src.infrastructure.database.session import session_factory
from src.infrastructure.integrations import TelegramUnavailableError
from src.infrastructure.limits import BATCH
from tests.api.conftest import listing, path

FILES = 33_000
FOLDERS = 7_000


async def add_files(engine, storage: dict, folder: str, count: int) -> list[UUID]:
    async with engine.begin() as connection:
        rows = await connection.execute(
            text(
                "INSERT INTO files (id, storage_id, folder_path, name, size, mime, kind,"
                " sent_as, sha256, tg_message_id, created_at, updated_at)"
                " SELECT gen_random_uuid(), :storage, :folder, n || '.bin', 1,"
                " 'application/octet-stream', 'document', 'file', 'x', n, now(), now()"
                " FROM generate_series(1, CAST(:count AS int)) n RETURNING id"
            ),
            {"storage": storage["id"], "folder": folder, "count": count},
        )
        return list(rows.scalars())


async def add_folders(engine, storage: dict, parent: str, count: int) -> None:
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO folders (id, storage_id, path, created_at, updated_at)"
                " SELECT gen_random_uuid(), :storage, :parent || '/s' || n,"
                " now() + n * interval '1 second', now() - n * interval '1 second'"
                " FROM generate_series(1, CAST(:count AS int)) n"
            ),
            {"storage": storage["id"], "parent": parent, "count": count},
        )


async def count_rows(engine, table: str) -> int:
    async with engine.connect() as connection:
        return await connection.scalar(text(f"SELECT count(*) FROM {table}"))


@pytest.fixture
async def folder(client, storage) -> str:
    target = path(storage, "big")
    assert (await client.post("/folders", json={"path": target})).status_code == 201
    return target


def record_deletes(telegram, monkeypatch, fail_at: int | None = None) -> list:
    calls = []
    delete = telegram.delete

    async def recorded(chat_id, message_ids):
        if len(calls) == fail_at:
            raise TelegramUnavailableError("telegram is down")
        calls.append(list(message_ids))
        await delete(chat_id, message_ids)

    monkeypatch.setattr(telegram, "delete", recorded)
    return calls


async def test_delete_more_files_than_bind_parameters(
    client, storage, engine, telegram, monkeypatch, folder, no_trash
):
    await add_files(engine, storage, "big", FILES)
    calls = record_deletes(telegram, monkeypatch)
    response = await client.delete("/folders", params={"path": folder})
    assert response.status_code == 200, response.text
    assert response.json()["deleted_files"] == FILES
    assert max(map(len, calls)) == BATCH
    assert sorted(sum(calls, [])) == list(range(1, FILES + 1))
    assert await count_rows(engine, "files") == 0
    assert await count_rows(engine, "folders") == 0


@pytest.mark.parametrize("clear", [False, True])
async def test_failed_delete_keeps_only_unsent_rows(
    client, storage, engine, telegram, monkeypatch, folder, no_trash, clear
):
    count = BATCH * 5
    await add_files(engine, storage, "big", count)

    async def remove():
        if clear:
            return await client.post(f"/storages/{storage['id']}/clear")
        return await client.delete("/folders", params={"path": folder})

    with monkeypatch.context() as patch:
        calls = record_deletes(telegram, patch, fail_at=3)
        assert (await remove()).status_code == 503
    assert len(calls) == 3
    assert await count_rows(engine, "files") == count - 3 * BATCH
    assert await count_rows(engine, "folders") == 1
    response = await remove()
    assert response.status_code == 200, response.text
    assert response.json()["deleted_files"] == count - 3 * BATCH
    assert await count_rows(engine, "files") == 0


async def test_file_row_stays_until_its_last_part_is_deleted(
    client, storage, engine, telegram, monkeypatch, folder, no_trash
):
    [file_id] = await add_files(engine, storage, "big", 1)
    async with engine.begin() as connection:
        await connection.execute(
            text(
                'INSERT INTO file_parts (file_id, "index", tg_message_id, "offset", size)'
                " SELECT :id, n, n + 1, n, 1 FROM generate_series(0, :last) n"
            ),
            {"id": file_id, "last": BATCH + 10},
        )
    with monkeypatch.context() as patch:
        record_deletes(telegram, patch, fail_at=1)
        response = await client.delete("/folders", params={"path": folder})
        assert response.status_code == 503
    assert await count_rows(engine, "files") == 1
    calls = record_deletes(telegram, monkeypatch)
    response = await client.delete("/folders", params={"path": folder})
    assert response.json()["deleted_files"] == 1
    assert sorted(sum(calls, [])) == list(range(1, BATCH + 12))
    assert await count_rows(engine, "files") == 0


async def test_file_queries_take_more_ids_than_bind_parameters(client, storage, engine):
    ids = await add_files(engine, storage, "big", FILES)
    async with session_factory() as session:
        files = FileRepository(session)
        stored = await files.messages_of(ids)
        assert len(stored) == FILES
        assert await files.get_parts(ids) == {}
        assert len(await files.get_many_with_chat(ids)) == FILES
        await files.delete_if_messages({(ident, first) for ident, first, _ in stored})
        await session.commit()
    assert await count_rows(engine, "files") == 0


async def test_listing_of_a_folder_with_many_subfolders(
    client, storage, engine, folder
):
    await add_folders(engine, storage, "big", FOLDERS)
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO files (id, storage_id, folder_path, name, size, mime, kind,"
                " sent_as, sha256, tg_message_id, created_at, updated_at)"
                " SELECT gen_random_uuid(), storage_id, path, 'a.bin',"
                " :count + 1 - CAST(substr(path, 6) AS int), 'x', 'document', 'file',"
                " 'x', CAST(substr(path, 6) AS int), now(), now() FROM folders WHERE path LIKE 'big/%'"
            ),
            {"count": FOLDERS},
        )
    ordered = [f"s{index}" for index in range(1, FOLDERS + 1)]
    for sort_by, reverse in (
        ("name", False),
        ("type", False),
        ("uploaded", False),
        ("modified", True),
        ("size", True),
    ):
        for sort_order in ("asc", "desc"):
            params = {
                "lang": "en",
                "sort_by": sort_by,
                "sort_order": sort_order,
                "folders_first": sort_by != "name",
            }
            expected = ordered[::-1] if reverse != (sort_order == "desc") else ordered
            first = await listing(client, folder, **params)
            assert first["total_folders"] == FOLDERS
            second = await listing(
                client, folder, cursor=first["next_cursor"], **params
            )
            assert [
                item["name"] for item in first["items"] + second["items"]
            ] == expected[:400], params
