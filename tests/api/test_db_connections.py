import asyncio
from uuid import uuid7

import pytest
from httpx import ASGITransport, AsyncClient

import main
from src.infrastructure.database.session import session_factory
from src.infrastructure.integrations import TelegramFileReferenceError
from tests.api.conftest import build_archive, path, settle, upload
from tests.api.test_share_archives import built
from tests.api.test_shares import anonymous, public, share, world
from tests.api.test_webdav import dav, put, root_drive
from tests.factories import make_image
from tests.fakes import make_torrent

__all__ = ["anonymous", "dav", "root_drive", "world"]

DATA = b"0123456789" * 10


class Pause:
    def __init__(self) -> None:
        self.reached = asyncio.Event()
        self.resumed = asyncio.Event()

    async def wait(self) -> None:
        self.reached.set()
        await self.resumed.wait()

    async def body(self, data: bytes):
        yield data[:1]
        await self.wait()
        yield data[1:]

    def before(self, call):
        async def paused(*args, **kwargs):
            await self.wait()
            return await call(*args, **kwargs)

        return paused

    async def app(self, scope, receive, send) -> None:
        async def paused(message) -> None:
            if message["type"] == "http.response.body" and message.get("body"):
                await self.wait()
            await send(message)

        await main.app(scope, receive, paused)

    async def holds_nothing(self, request):
        task = asyncio.create_task(request)
        reached = asyncio.create_task(self.reached.wait())
        await asyncio.wait(
            {task, reached}, timeout=20, return_when=asyncio.FIRST_COMPLETED
        )
        reached.cancel()
        assert self.reached.is_set(), task
        pool = session_factory.kw["bind"].pool
        try:
            async with asyncio.timeout(3):
                while pool.checkedout():
                    await asyncio.sleep(0.02)
        except TimeoutError:
            pytest.fail(f"{pool.checkedout()} connections are held during a transfer")
        finally:
            self.resumed.set()
            response = await task
        return response


@pytest.fixture
def pause() -> Pause:
    return Pause()


@pytest.fixture
async def slow(pause):
    opened = []

    def make(client: AsyncClient) -> AsyncClient:
        opened.append(
            AsyncClient(
                transport=ASGITransport(pause.app),
                base_url=client.base_url,
                cookies=client.cookies,
            )
        )
        return opened[-1]

    yield make
    for client in opened:
        await client.aclose()


def sized(data: bytes) -> dict:
    return {"Content-Length": str(len(data))}


async def test_whole_upload(client, storage, pause):
    response = await pause.holds_nothing(
        client.post(
            "/uploads",
            params={"path": path(storage, "a.bin")},
            content=pause.body(DATA),
            headers=sized(DATA),
        )
    )
    assert response.status_code == 202, response.text


@pytest.mark.parametrize(("size", "status"), [(len(DATA) * 2, 200), (len(DATA), 202)])
async def test_chunk(client, storage, pause, size, status):
    opened = await client.post(
        "/uploads/sessions", params={"path": path(storage, "a.bin"), "size": size}
    )
    assert opened.status_code == 201, opened.text
    response = await pause.holds_nothing(
        client.put(
            f"/uploads/sessions/{opened.json()['session_id']}",
            params={"offset": 0},
            content=pause.body(DATA),
            headers=sized(DATA),
        )
    )
    assert response.status_code == status, response.text


async def test_storage_photo_upload(client, storage, pause):
    response = await pause.holds_nothing(
        client.put(f"/storages/{storage['id']}/photo", content=pause.body(make_image()))
    )
    assert response.status_code == 200, response.text


async def test_storage_photo_read_from_telegram(
    client, storage, telegram, pause, monkeypatch
):
    url = f"/storages/{storage['id']}/photo"
    assert (await client.put(url, content=make_image())).status_code == 200
    monkeypatch.setattr(telegram, "photo", pause.before(telegram.photo))
    response = await pause.holds_nothing(client.get(url))
    assert response.status_code == 200 and response.content


async def test_torrent_file(client, pause):
    response = await pause.holds_nothing(
        client.post("/uploads/torrents/file", content=pause.body(make_torrent("a.txt")))
    )
    assert response.status_code == 202, response.text


async def test_public_upload(world, pause):
    link = await share(world.owner, path=path(world.storage, "docs"), can_upload=True)
    response = await pause.holds_nothing(
        world.anonymous.post(
            public(link["token"], "/uploads"),
            params={"name": "new.txt"},
            content=pause.body(DATA),
            headers=sized(DATA),
        )
    )
    assert response.status_code == 202, response.text


@pytest.mark.parametrize("name", ["a.bin", "._a.bin"])
async def test_webdav_put(root_drive, dav, pause, name):
    url, auth = root_drive
    response = await pause.holds_nothing(
        dav.put(url + name, auth=auth, content=pause.body(DATA), headers=sized(DATA))
    )
    assert response.status_code == 201, response.text


async def test_webdav_xml_body(root_drive, dav, pause):
    url, auth = root_drive
    response = await pause.holds_nothing(
        dav.request(
            "PROPFIND",
            url,
            auth=auth,
            content=pause.body(b'<propfind xmlns="DAV:"><allprop/></propfind>'),
        )
    )
    assert response.status_code == 207, response.text


async def test_download(client, storage, pause, slow):
    file = (await upload(client, path(storage, "a.bin"), DATA))["file"]
    response = await pause.holds_nothing(
        slow(client).get(f"/files/{file['uuid']}/download")
    )
    assert response.status_code == 200 and response.content == DATA


async def test_download_lookup_in_telegram(
    client, storage, download_telegram, pause, monkeypatch
):
    file = (await upload(client, path(storage, "a.bin"), DATA))["file"]
    monkeypatch.setattr(
        download_telegram,
        "messages_media",
        pause.before(download_telegram.messages_media),
    )
    response = await pause.holds_nothing(client.get(f"/files/{file['uuid']}/download"))
    assert response.status_code == 200 and response.content == DATA


async def test_download_with_expired_reference(
    client, storage, download_telegram, pause, monkeypatch
):
    file = (await upload(client, path(storage, "a.bin"), DATA))["file"]
    read, lookup = download_telegram.iter_media, download_telegram.messages_media

    async def expired(*args):
        monkeypatch.setattr(download_telegram, "iter_media", read)
        monkeypatch.setattr(download_telegram, "messages_media", pause.before(lookup))
        raise TelegramFileReferenceError("expired")
        yield

    monkeypatch.setattr(download_telegram, "iter_media", expired)
    response = await pause.holds_nothing(client.get(f"/files/{file['uuid']}/download"))
    assert response.status_code == 200 and response.content == DATA


async def test_thumbnail_read_from_telegram(
    client, storage, download_telegram, pause, monkeypatch
):
    file = (
        await upload(client, path(storage, "a.jpg"), make_image(), encrypt="false")
    )["file"]
    monkeypatch.setattr(
        download_telegram, "thumbnail", pause.before(download_telegram.thumbnail)
    )
    response = await pause.holds_nothing(client.get(f"/files/{file['uuid']}/thumb"))
    assert response.status_code == 200 and response.content


async def test_public_download(world, pause, slow):
    link = await share(world.owner, path=path(world.storage, "docs"))
    response = await pause.holds_nothing(
        slow(world.anonymous).get(
            public(link["token"], f"/files/{world.files['docs/a.txt']}/download")
        )
    )
    assert response.status_code == 200 and response.content == b"docs/a.txt" * 3


async def test_webdav_download(root_drive, dav, pause, slow):
    url, auth = root_drive
    assert (await put(dav, url, auth, "a.bin", DATA)).status_code == 201
    await settle(main.app.state.runtime.store)
    response = await pause.holds_nothing(slow(dav).get(url + "a.bin", auth=auth))
    assert response.status_code == 200 and response.content == DATA


async def test_webdav_download_of_a_pending_file(
    client, storage, root_drive, dav, pause, slow, tmp_path
):
    url, auth = root_drive
    source = tmp_path / "body.bin"
    source.write_bytes(DATA)
    store, task_id = main.app.state.runtime.store, uuid7()
    await store.create(
        {"id": task_id, "status": "queued", "params": {"file": str(source)}}
    )
    me = (await client.get("/users/me")).json()
    await store.keep_dav_pending(
        storage["id"],
        "a.bin",
        {"task": str(task_id), "size": len(DATA), "user": me["id"], "at": 1.0},
    )
    response = await pause.holds_nothing(slow(dav).get(url + "a.bin", auth=auth))
    assert response.status_code == 200 and response.content == DATA


async def test_archive_download(client, storage, pause, slow):
    await upload(client, path(storage, "docs/a.bin"), DATA)
    task, whole = await build_archive(client, path(storage, "docs"))
    response = await pause.holds_nothing(
        slow(client).get(f"/tasks/{task['id']}/archive")
    )
    assert response.status_code == 200 and response.content == whole.content


async def test_public_archive_download(world, pause, slow):
    token = (await share(world.owner, path=path(world.storage, "docs")))["token"]
    task, whole = await built(world.anonymous, token)
    response = await pause.holds_nothing(
        slow(world.anonymous).get(public(token, f"/archives/{task['id']}/download"))
    )
    assert response.status_code == 200 and response.content == whole.content
