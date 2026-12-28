from urllib.parse import quote
from uuid import uuid7
from xml.etree import ElementTree as ET

import pytest
from httpx import ASGITransport, AsyncClient

import main
from src.application.services import StorageService
from src.application.services.drive import slug
from src.application.services.webdav import junk
from src.config import settings
from src.infrastructure.database.session import session_factory
from src.infrastructure.integrations import TelegramUnavailableError
from tests.api.conftest import own_storage, settle

D = "{DAV:}"
PROPFIND = b'<?xml version="1.0"?><D:propfind xmlns:D="DAV:"><D:allprop/></D:propfind>'
LOCKINFO = (
    b'<?xml version="1.0"?><D:lockinfo xmlns:D="DAV:"><D:lockscope><D:exclusive/>'
    b"</D:lockscope><D:locktype><D:write/></D:locktype><D:owner>tester</D:owner>"
    b"</D:lockinfo>"
)


@pytest.fixture
async def dav():
    client = AsyncClient(transport=ASGITransport(main.app), base_url="http://test")
    yield client
    await client.aclose()


async def drive_of(api: AsyncClient, storage_id: str, login: str) -> tuple[str, tuple]:
    drives = (await api.get("/webdav/drives")).json()
    drive = next(item for item in drives if item["storage_id"] == storage_id)
    secret = await api.get(f"/webdav/drives/{storage_id}/password")
    assert secret.status_code == 200, secret.text
    assert secret.json()["login"] == login
    return drive["url"], (login, secret.json()["password"])


def names(response) -> dict[str, dict]:
    assert response.status_code == 207, response.text
    found = {}
    for item in ET.fromstring(response.content).findall(f"{D}response"):
        props = {
            child.tag.removeprefix(D): child
            for stat in item.findall(f"{D}propstat")
            if "200" in stat.find(f"{D}status").text
            for child in stat.find(f"{D}prop")
        }
        found[item.find(f"{D}href").text] = props
    return found


async def listing(dav, url, auth, rest="", depth="1") -> dict[str, dict]:
    response = await dav.request(
        "PROPFIND", url + rest, auth=auth, headers={"Depth": depth}, content=PROPFIND
    )
    return names(response)


async def put(dav, url, auth, rest, data: bytes, **headers):
    return await dav.put(url + rest, auth=auth, content=data, headers=headers)


@pytest.fixture
async def root_drive(client, storage, dav):
    url, auth = await drive_of(client, storage["id"], "root")
    return url, auth


async def test_options_need_no_auth_and_everything_else_does(dav, root_drive):
    url, auth = root_drive
    options = await dav.options(url)
    assert options.status_code == 200
    assert options.headers["DAV"] == "1, 2"
    missing = await dav.request("PROPFIND", url, headers={"Depth": "0"})
    assert missing.status_code == 401
    assert missing.headers["WWW-Authenticate"].startswith("Basic")
    wrong = await dav.request("PROPFIND", url, auth=("root", "nope"))
    assert wrong.status_code == 401
    other = await dav.request("PROPFIND", "/dav/unknown/", auth=auth)
    assert other.status_code == 401
    root = await listing(dav, url, auth, depth="0")
    assert list(root) == [url]
    assert "collection" in [
        child.tag.removeprefix(D) for child in root[url]["resourcetype"]
    ]


async def test_plain_http_is_refused_unless_https_is_not_required(
    monkeypatch, dav, root_drive
):
    url, auth = root_drive
    monkeypatch.setattr(settings.jwt, "SECURE", True)
    refused = await dav.request("PROPFIND", url, auth=auth, headers={"Depth": "0"})
    assert refused.status_code == 403
    assert (await dav.options(url)).status_code == 200
    secure = await dav.request(
        "PROPFIND", f"https://test{url}", auth=auth, headers={"Depth": "0"}
    )
    assert secure.status_code == 207
    monkeypatch.setattr(settings.app, "WEBDAV_REQUIRE_HTTPS", False)
    allowed = await dav.request("PROPFIND", url, auth=auth, headers={"Depth": "0"})
    assert allowed.status_code == 207
    bare = await dav.request(
        "PROPFIND", url.rstrip("/"), auth=auth, headers={"Depth": "0"}
    )
    assert bare.status_code == 207


async def test_drive_names_are_stable_slugs_and_passwords_regenerate(
    client, storage, dav
):
    drives = (await client.get("/webdav/drives")).json()
    drive = next(item for item in drives if item["storage_id"] == storage["id"])
    assert drive["name"] == "фото"
    assert drive["url"] == f"/dav/{quote('фото')}/"
    assert drive["has_password"] is True
    renamed = await client.patch(f"/storages/{storage['id']}", json={"name": "Other"})
    assert renamed.status_code == 200, renamed.text
    again = (await client.get("/webdav/drives")).json()
    assert drive in again or any(item["name"] == "фото" for item in again)
    url, auth = await drive_of(client, storage["id"], "root")
    assert (await dav.request("PROPFIND", url, auth=auth)).status_code == 207
    fresh = await client.post(f"/webdav/drives/{storage['id']}/password")
    assert fresh.json()["password"] != auth[1]
    assert (await dav.request("PROPFIND", url, auth=auth)).status_code == 401
    new_auth = ("ROOT", fresh.json()["password"])
    assert (await dav.request("PROPFIND", url, auth=new_auth)).status_code == 207


async def test_drive_is_named_only_once_its_title_is_known(
    client, telegram, storage, monkeypatch
):
    runtime = main.app.state.runtime
    chats = [telegram.add_channel("Видео"), telegram.add_channel("!!!")]
    async with session_factory() as session:
        await StorageService(session, runtime).connect_chats(chats)
    await runtime.store.forget_channel(storage["telegram"]["chat_id"])

    async def down(chat_ids):
        raise TelegramUnavailableError("network is down")

    with monkeypatch.context() as outage:
        outage.setattr(telegram, "channels", down)
        listed = await client.get("/webdav/drives")
        assert listed.status_code == 200, listed.text
        assert [item["name"] for item in listed.json()] == ["фото"]
        ids = [
            item["id"]
            for item in (await client.get("/storages")).json()
            if item["id"] != storage["id"]
        ]
        assert len(ids) == 2
        for storage_id in ids:
            secret = await client.get(f"/webdav/drives/{storage_id}/password")
            assert secret.status_code == 200, secret.text
    drives = (await client.get("/webdav/drives")).json()
    assert {item["name"]: item["title"] for item in drives} == {
        "фото": "Фото",
        "видео": "Видео",
        "storage": "!!!",
    }


async def test_put_is_pending_then_done_and_range_get(client, storage, root_drive, dav):
    url, auth = root_drive
    data = bytes(range(256)) * 40
    created = await put(dav, url, auth, "doc.bin", data)
    assert created.status_code == 201, created.text
    shown = await listing(dav, url, auth)
    entry = shown[url + "doc.bin"]
    assert entry["getcontentlength"].text == str(len(data))
    own = await dav.get(url + "doc.bin", auth=auth)
    assert own.status_code in (200, 503)
    await settle(main.app.state.runtime.store)
    store = main.app.state.runtime.store
    shown = await listing(dav, url, auth)
    assert url + "doc.bin" in shown
    assert await store.dav_pending(storage["id"]) == {}
    body = await dav.get(url + "doc.bin", auth=auth)
    assert body.status_code == 200 and body.content == data
    part = await dav.get(url + "doc.bin", auth=auth, headers={"Range": "bytes=10-19"})
    assert part.status_code == 206 and part.content == data[10:20]
    assert part.headers["Content-Range"] == f"bytes 10-19/{len(data)}"
    head = await dav.head(url + "doc.bin", auth=auth)
    assert head.headers["Content-Length"] == str(len(data))
    replaced = await put(dav, url, auth, "doc.bin", b"new")
    assert replaced.status_code == 204
    await settle(store)
    assert (await dav.get(url + "doc.bin", auth=auth)).content == b"new"


async def test_finder_chunked_put_uses_expected_length(client, root_drive, dav):
    url, auth = root_drive

    async def chunks():
        yield b"abc"
        yield b"def"

    response = await dav.put(
        url + "finder.txt",
        auth=auth,
        content=chunks(),
        headers={"X-Expected-Entity-Length": "6"},
    )
    assert response.status_code == 201, response.text
    await settle(main.app.state.runtime.store)
    assert (await dav.get(url + "finder.txt", auth=auth)).content == b"abcdef"
    missing = await dav.put(url + "none.txt", auth=auth, content=chunks())
    assert missing.status_code == 411


async def test_failed_pipeline_entry_disappears(client, storage, root_drive, dav):
    url, auth = root_drive
    store = main.app.state.runtime.store
    task_id = uuid7()
    await store.create({"id": task_id, "status": "queued", "path": "x"})
    await store.keep_dav_pending(
        storage["id"],
        "ghost.bin",
        {"task": str(task_id), "size": 5, "user": "someone", "at": 1.0},
    )
    assert url + "ghost.bin" in await listing(dav, url, auth)
    pending = await dav.get(url + "ghost.bin", auth=auth)
    assert pending.status_code == 503 and pending.headers["Retry-After"]
    await store.update(task_id, status="failed")
    assert url + "ghost.bin" not in await listing(dav, url, auth)
    assert await store.dav_pending(storage["id"]) == {}


async def test_one_path_does_not_read_other_pending_uploads(
    monkeypatch, storage, root_drive, dav
):
    url, auth = root_drive
    store = main.app.state.runtime.store
    tasks = {f"{index}.bin": uuid7() for index in range(20)}
    for path, task_id in tasks.items():
        await store.create({"id": task_id, "status": "queued", "path": path})
        await store.keep_dav_pending(
            storage["id"],
            path,
            {"task": str(task_id), "size": 5, "user": "someone", "at": 1.0},
        )
    commands, checked = [], []
    execute, get_many = store._redis.execute_command, store.get_many

    async def spy_execute(*args, **options):
        if len(args) > 1 and "dav_pending" in str(args[1]):
            commands.append((args[0], *args[2:]))
        return await execute(*args, **options)

    async def spy_get_many(task_ids, fields=None):
        checked.extend(task_ids)
        return await get_many(task_ids, fields)

    monkeypatch.setattr(store._redis, "execute_command", spy_execute)
    monkeypatch.setattr(store, "get_many", spy_get_many)
    shown = await listing(dav, url, auth, "7.bin", depth="0")
    assert shown[url + "7.bin"]["getcontentlength"].text == "5"
    assert commands == [("HMGET", "7.bin")]
    assert checked == [str(tasks["7.bin"])]
    assert len(await listing(dav, url, auth)) == len(tasks) + 1


@pytest.mark.parametrize("state", ["done", "failed", "cancelled", "expired", "old"])
async def test_stale_entry_of_one_path_is_dropped(storage, root_drive, dav, state):
    url, auth = root_drive
    store = main.app.state.runtime.store
    task_id = None if state == "old" else uuid7()
    if state in ("done", "failed", "cancelled"):
        await store.create({"id": task_id, "status": state, "path": "x"})
    for path in ("ghost.bin", "other.bin"):
        await store.keep_dav_pending(
            storage["id"],
            path,
            {
                "task": task_id and str(task_id),
                "size": 5,
                "user": "someone",
                "at": 1.0,
            },
        )
    response = await dav.request(
        "PROPFIND", url + "ghost.bin", auth=auth, headers={"Depth": "0"}
    )
    assert response.status_code == 404
    assert list(await store.dav_pending(storage["id"])) == ["other.bin"]
    assert list(await listing(dav, url, auth)) == [url]
    assert await store.dav_pending(storage["id"]) == {}


async def test_zero_byte_put_is_a_placeholder(client, root_drive, dav):
    url, auth = root_drive
    assert (await put(dav, url, auth, "empty.txt", b"")).status_code == 201
    shown = await listing(dav, url, auth)
    assert shown[url + "empty.txt"]["getcontentlength"].text == "0"
    got = await dav.get(url + "empty.txt", auth=auth)
    assert got.status_code == 200 and got.content == b""
    assert (await dav.delete(url + "empty.txt", auth=auth)).status_code == 204
    assert url + "empty.txt" not in await listing(dav, url, auth)


async def test_os_junk_is_accepted_and_discarded(client, root_drive, dav):
    url, auth = root_drive
    for name in (".DS_Store", "._photo.jpg", "Thumbs.db", "desktop.ini"):
        response = await put(dav, url, auth, name, b"junk")
        assert response.status_code == 201
    assert (await dav.request("MKCOL", url + ".Trashes", auth=auth)).status_code == 201
    assert (await dav.delete(url + ".DS_Store", auth=auth)).status_code == 204
    assert (await dav.get(url + ".DS_Store", auth=auth)).status_code == 404
    probe = await dav.request("PROPFIND", url + "._photo.jpg", auth=auth)
    assert probe.status_code == 404
    assert list(await listing(dav, url, auth)) == [url]
    assert (
        await main.app.state.runtime.store.user_task_ids(
            (await client.get("/users/me")).json()["id"]
        )
        == []
    )


def test_junk_and_slug_rules():
    assert junk("a/.DS_Store") and junk("._x") and junk("THUMBS.DB")
    assert not junk("photo.jpg") and not junk("a/b.txt")
    assert slug("Мои Фото!") == "мои-фото"
    assert slug("***") == "storage"


async def test_mkcol_move_and_delete(client, root_drive, dav):
    url, auth = root_drive
    assert (await dav.request("MKCOL", url + "a", auth=auth)).status_code == 201
    assert (await dav.request("MKCOL", url + "a", auth=auth)).status_code == 405
    assert (await dav.request("MKCOL", url + "x/y", auth=auth)).status_code == 409
    assert (await put(dav, url, auth, "a/one.txt", b"one")).status_code == 201
    assert (await put(dav, url, auth, "two.txt", b"two")).status_code == 201
    await settle(main.app.state.runtime.store)
    renamed = await dav.request(
        "MOVE",
        url + "a/one.txt",
        auth=auth,
        headers={"Destination": f"http://test{url}a/uno.txt"},
    )
    assert renamed.status_code == 201, renamed.text
    assert (await dav.get(url + "a/uno.txt", auth=auth)).content == b"one"
    blocked = await dav.request(
        "MOVE",
        url + "two.txt",
        auth=auth,
        headers={"Destination": f"{url}a/uno.txt", "Overwrite": "F"},
    )
    assert blocked.status_code == 412
    over = await dav.request(
        "MOVE", url + "two.txt", auth=auth, headers={"Destination": f"{url}a/uno.txt"}
    )
    assert over.status_code == 204
    assert (await dav.get(url + "a/uno.txt", auth=auth)).content == b"two"
    folder = await dav.request(
        "MOVE", url + "a", auth=auth, headers={"Destination": f"{url}b/"}
    )
    assert folder.status_code == 201
    assert (await dav.get(url + "b/uno.txt", auth=auth)).content == b"two"
    assert (await dav.get(url + "a/uno.txt", auth=auth)).status_code == 404
    other = await dav.request(
        "MOVE", url + "b", auth=auth, headers={"Destination": "/dav/elsewhere/b"}
    )
    assert other.status_code == 502
    inside = await dav.request(
        "MOVE", url + "b", auth=auth, headers={"Destination": f"{url}b/c"}
    )
    assert inside.status_code == 409
    assert (await dav.delete(url + "b", auth=auth)).status_code == 204
    assert list(await listing(dav, url, auth)) == [url]
    copy = await dav.request("COPY", url, auth=auth, headers={"Destination": f"{url}c"})
    assert copy.status_code == 501


@pytest.mark.parametrize("trash", [True, False])
@pytest.mark.parametrize("source", ["doc/doc", "doc/sub/doc"])
@pytest.mark.parametrize("folder", [True, False])
async def test_move_onto_an_ancestor_is_refused(
    client, telegram, root_drive, dav, trash, source, folder
):
    url, auth = root_drive
    changed = await client.patch(
        "/account/settings", json={"trash": {"enabled": trash}}
    )
    assert changed.status_code == 200, changed.text
    for path in ("doc", "doc/sub", *([source] if folder else [])):
        made = await dav.request("MKCOL", url + path, auth=auth)
        assert made.status_code == 201, made.text
    inner = f"{source}/in.bin" if folder else source
    for path in (inner, "doc/near.bin"):
        assert (await put(dav, url, auth, path, path.encode())).status_code == 201
    await settle(main.app.state.runtime.store)
    folders = ("", "doc/", "doc/sub/", *([f"{source}/"] if folder else []))
    before = [set(await listing(dav, url, auth, path)) for path in folders]
    messages = telegram.messages()
    assert len(messages) == 2
    for tail in ("", "/", "//"):
        refused = await dav.request(
            "MOVE",
            url + source,
            auth=auth,
            headers={"Destination": f"{url}doc{tail}"},
        )
        assert refused.status_code == 409, refused.text
    assert [set(await listing(dav, url, auth, path)) for path in folders] == before
    assert telegram.messages() == messages
    assert (await client.get("/trash")).json()["total"] == 0
    for path in (inner, "doc/near.bin"):
        assert (await dav.get(url + path, auth=auth)).content == path.encode()


@pytest.mark.parametrize("overwrite", [True, False])
async def test_folder_move_replaces_colliding_grants_and_invitations(
    client, storage, root_drive, dav, make_user, overwrite
):
    url, auth = root_drive
    root = f"tcloud/{storage['id']}"
    for folder in ("a", "a/sub") + (("b", "b/sub") if overwrite else ()):
        assert (await dav.request("MKCOL", url + folder, auth=auth)).status_code == 201
    assert (await put(dav, url, auth, "a/new.txt", b"new")).status_code == 201
    assert (await put(dav, url, auth, "a/sub/deep.txt", b"deep")).status_code == 201
    if overwrite:
        assert (await put(dav, url, auth, "b/old.txt", b"old")).status_code == 201
    await settle(main.app.state.runtime.store)

    def rights(folder: str, full: bool) -> dict:
        return {
            "path": f"{root}/{folder}",
            "recursive": full,
            "can_read": True,
            "can_upload": full,
            "can_delete": full,
        }

    both = [
        rights("a", False),
        rights("a/sub", False),
        rights("b", True),
        rights("b/sub", True),
    ]
    bob = await make_user("bob", "user", *both)
    carol = await make_user("carol", "user", rights("b", True))
    for login in ("guest", "other"):
        for body in both if login == "guest" else both[2:3]:
            invited = await client.put(
                f"/storages/{storage['id']}/grants", json={"login": login, **body}
            )
            assert invited.status_code == 202, invited.text

    moved = await dav.request(
        "MOVE", url + "a", auth=auth, headers={"Destination": url + "b"}
    )
    assert moved.status_code == (204 if overwrite else 201), moved.text

    def found(items: list[dict]) -> list[dict]:
        return sorted(
            ({key: item[key] for key in both[0]} for item in items),
            key=lambda item: item["path"],
        )

    narrow = [rights("b", False), rights("b/sub", False)]
    wide = [rights("b", True)]
    for user, expected in ((bob, narrow), (carol, wide)):
        grants = (await client.get(f"/users/{user.user_id}/grants")).json()
        assert found(grants) == expected
    invitations = (await client.get(f"/storages/{storage['id']}/invitations")).json()
    for login, expected in (("guest", narrow), ("other", wide)):
        assert (
            found([item for item in invitations if item["login"] == login]) == expected
        )
    assert set(await listing(dav, url, auth)) == {url, url + "b/"}
    assert set(await listing(dav, url, auth, "b/")) == {
        url + "b/",
        url + "b/new.txt",
        url + "b/sub/",
    }
    assert (await dav.get(url + "b/new.txt", auth=auth)).content == b"new"
    assert (await dav.get(url + "b/sub/deep.txt", auth=auth)).content == b"deep"
    trashed = (await client.get("/trash")).json()["items"]
    assert [item["path"] for item in trashed] == ([f"{root}/b"] if overwrite else [])


async def test_lock_flow(client, root_drive, dav):
    url, auth = root_drive
    locked = await dav.request("LOCK", url + "note.txt", auth=auth, content=LOCKINFO)
    assert locked.status_code == 201, locked.text
    token = locked.headers["Lock-Token"]
    assert token.startswith("<opaquelocktoken:")
    again = await dav.request("LOCK", url + "note.txt", auth=auth, content=LOCKINFO)
    assert again.status_code == 423
    blocked = await put(dav, url, auth, "note.txt", b"hi")
    assert blocked.status_code == 423
    allowed = await put(dav, url, auth, "note.txt", b"hi", If=f"({token})")
    assert allowed.status_code == 201
    refreshed = await dav.request(
        "LOCK",
        url + "note.txt",
        auth=auth,
        headers={"If": f"({token})", "Timeout": "Second-60"},
    )
    assert refreshed.status_code == 200
    assert b"Second-60" in refreshed.content
    wrong = await dav.request(
        "UNLOCK", url + "note.txt", auth=auth, headers={"Lock-Token": "<x>"}
    )
    assert wrong.status_code == 409
    unlocked = await dav.request(
        "UNLOCK", url + "note.txt", auth=auth, headers={"Lock-Token": token}
    )
    assert unlocked.status_code == 204
    await settle(main.app.state.runtime.store)
    assert (await put(dav, url, auth, "note.txt", b"bye")).status_code == 204
    patched = await dav.request(
        "PROPPATCH",
        url + "note.txt",
        auth=auth,
        content=(
            b'<?xml version="1.0"?><D:propertyupdate xmlns:D="DAV:" xmlns:Z="urn:x">'
            b"<D:set><D:prop><Z:Win32LastModifiedTime>x</Z:Win32LastModifiedTime>"
            b"</D:prop></D:set></D:propertyupdate>"
        ),
    )
    assert patched.status_code == 207
    evil = await dav.request(
        "PROPFIND",
        url,
        auth=auth,
        content=b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>',
    )
    assert evil.status_code == 400


@pytest.mark.parametrize(
    ("declared", "codec"),
    [
        ("utf-16", "utf-16"),
        ("utf-16", "utf-16-le"),
        ("utf-16", "utf-16-be"),
        ("utf-8", "utf-16"),
        ("utf-32", "utf-32"),
        ("utf-7", "utf-7"),
        ("cp037", "cp037"),
    ],
)
async def test_dtd_in_another_encoding_is_rejected(root_drive, dav, declared, codec):
    url, auth = root_drive
    body = (
        f'<?xml version="1.0" encoding="{declared}"?>'
        '<!DOCTYPE x [<!ENTITY a "expanded">]>'
        '<D:lockinfo xmlns:D="DAV:"><D:owner>&a;</D:owner></D:lockinfo>'
    ).encode(codec)
    evil = await dav.request("LOCK", url + "note.txt", auth=auth, content=body)
    assert evil.status_code == 400, evil.text


async def test_xml_is_always_read_as_utf8(root_drive, dav):
    url, auth = root_drive
    for name, declaration, expected in (
        ("bom.txt", b'\xef\xbb\xbf<?xml version="1.0" encoding="utf-8"?>', 201),
        ("plain.txt", b'<?xml version="1.0" encoding="utf-8"?>', 201),
        ("zero.txt", b'<?xml version="1.0"?>\0', 400),
        ("bytes.txt", b'<?xml version="1.0" encoding="latin-1"?><!--\xe9-->', 400),
    ):
        body = declaration + LOCKINFO.partition(b"?>")[2].replace(
            b"tester", "Никита".encode()
        )
        locked = await dav.request("LOCK", url + name, auth=auth, content=body)
        assert locked.status_code == expected, name
        if expected == 201:
            owner = ET.fromstring(locked.content).find(f".//{D}owner")
            assert owner.text == "Никита"


async def test_long_lock_owner_is_capped(root_drive, dav):
    url, auth = root_drive
    locked = await dav.request(
        "LOCK",
        url + "note.txt",
        auth=auth,
        content=LOCKINFO.replace(b"tester", b"&amp;" * 5000),
    )
    assert locked.status_code == 201, locked.text
    refreshed = await dav.request(
        "LOCK",
        url + "note.txt",
        auth=auth,
        headers={"If": f"({locked.headers['Lock-Token']})"},
    )
    for response in (locked, refreshed):
        owner = ET.fromstring(response.content).find(f".//{D}owner")
        assert owner.text == "&" * 1024


async def test_grantee_sees_only_the_granted_subtree(
    client, storage, root_drive, dav, make_user
):
    url, auth = root_drive
    for folder in ("a", "a/b"):
        assert (await dav.request("MKCOL", url + folder, auth=auth)).status_code == 201
    assert (await put(dav, url, auth, "a/b/in.txt", b"in")).status_code == 201
    assert (await put(dav, url, auth, "a/out.txt", b"out")).status_code == 201
    await settle(main.app.state.runtime.store)
    grant = {
        "path": f"tcloud/{storage['id']}/a/b",
        "recursive": True,
        "can_read": True,
        "can_upload": False,
        "can_delete": False,
    }
    reader = await make_user("reader", "user", grant)
    reader_url, reader_auth = await drive_of(reader, storage["id"], "reader")
    assert reader_url == url
    assert list(await listing(dav, url, reader_auth)) == [url, url + "a/"]
    assert list(await listing(dav, url, reader_auth, "a/")) == [
        url + "a/",
        url + "a/b/",
    ]
    assert (await dav.get(url + "a/out.txt", auth=reader_auth)).status_code == 404
    assert (await dav.get(url + "a/b/in.txt", auth=reader_auth)).content == b"in"
    denied = await put(dav, url, reader_auth, "a/b/new.txt", b"x")
    assert denied.status_code == 403
    assert (await dav.delete(url + "a/b/in.txt", auth=reader_auth)).status_code == 403
    grants = (await client.get(f"/users/{reader.user_id}/grants")).json()
    removed = await client.delete(f"/users/{reader.user_id}/grants/{grants[0]['id']}")
    assert removed.status_code == 204
    assert (await dav.request("PROPFIND", url, auth=reader_auth)).status_code == 401


async def test_blocked_user_and_deleted_storage_lose_the_drive(
    client, storage, dav, make_user
):
    owner = await make_user("owner")
    mine = (await own_storage(owner))["id"]
    url, auth = await drive_of(owner, mine, "owner")
    assert (await dav.request("PROPFIND", url, auth=auth)).status_code == 207
    assert (
        await client.patch(f"/users/{owner.user_id}", json={"blocked": True})
    ).status_code == 200
    assert (await dav.request("PROPFIND", url, auth=auth)).status_code == 401
    assert (
        await client.patch(f"/users/{owner.user_id}", json={"blocked": False})
    ).status_code == 200
    assert (await dav.request("PROPFIND", url, auth=auth)).status_code == 207
    assert (await client.delete(f"/users/{owner.user_id}")).status_code == 204
    assert (await dav.request("PROPFIND", url, auth=auth)).status_code == 401


async def test_wrong_passwords_back_off_per_ip_and_login(root_drive, dav):
    url, auth = root_drive
    codes = [
        (await dav.request("PROPFIND", url, auth=("root", f"bad{index}"))).status_code
        for index in range(8)
    ]
    assert codes[:5] == [401] * 5
    assert 429 in codes
    blocked = await dav.request("PROPFIND", url, auth=auth)
    assert blocked.status_code == 429 and blocked.headers["Retry-After"]


async def test_upload_concurrency_limit(client, root_drive, dav):
    url, auth = root_drive
    changed = await client.patch(
        "/account/settings", json={"webdav": {"max_uploads": 1}}
    )
    assert changed.status_code == 200, changed.text
    me = (await client.get("/users/me")).json()
    store = main.app.state.runtime.store
    member = await store.take_slot("dav_uploads", me["id"], 1)
    busy = await put(dav, url, auth, "busy.txt", b"busy")
    assert busy.status_code == 503 and busy.headers["Retry-After"] == "10"
    await store.drop_slot("dav_uploads", me["id"], member)
    assert (await put(dav, url, auth, "busy.txt", b"busy")).status_code == 201


async def test_delete_goes_to_trash_and_trashed_files_stay_hidden(
    client, storage, root_drive, dav
):
    url, auth = root_drive
    assert (await dav.request("MKCOL", url + "box", auth=auth)).status_code == 201
    for name in ("box/gone.bin", "box/kept.bin"):
        assert (await put(dav, url, auth, name, b"data")).status_code == 201
    await settle(main.app.state.runtime.store)
    assert (await dav.delete(url + "box/gone.bin", auth=auth)).status_code == 204
    assert set(await listing(dav, url, auth, "box/")) == {
        url + "box/",
        url + "box/kept.bin",
    }
    entries = (await client.get("/trash")).json()["items"]
    assert [item["path"] for item in entries] == [
        f"tcloud/{storage['id']}/box/gone.bin"
    ]
    moved = await dav.request(
        "MOVE", url + "box", auth=auth, headers={"Destination": url + "crate"}
    )
    assert moved.status_code == 201, moved.text
    assert url + "crate/kept.bin" in await listing(dav, url, auth, "crate/")
    restored = await client.post(f"/trash/{entries[0]['id']}/restore")
    assert restored.status_code == 200, restored.text
    assert restored.json()["path"].endswith("/box/gone.bin")
    assert url + "crate/gone.bin" not in await listing(dav, url, auth, "crate/")
    assert url + "box/gone.bin" in await listing(dav, url, auth, "box/")


async def test_put_counts_against_daily_upload_volume(client, storage, dav, make_user):
    await client.patch(
        "/telegram/guard/config", json={"daily_upload_gb": 10 / 1024**3 + 1e-12}
    )
    user = await make_user(
        "davuser", "user", {"path": f"tcloud/{storage['id']}", "can_upload": True}
    )
    url, auth = await drive_of(user, storage["id"], "davuser")
    assert (await put(dav, url, auth, "a.bin", b"x" * 8)).status_code == 201
    over = await put(dav, url, auth, "b.bin", b"x" * 8)
    assert over.status_code == 429, over.text
    await settle(main.app.state.runtime.store)


async def test_root_switch_turns_drives_off_for_everyone(
    client, storage, root_drive, dav, make_user
):
    url, auth = root_drive
    user = await make_user("viewer")
    assert (await user.get("/account")).json()["webdav_enabled"] is True
    own = await user.patch("/account/settings", json={"webdav": {"enabled": False}})
    assert own.status_code == 200
    assert (await client.get("/account")).json()["webdav_enabled"] is True
    off = await client.patch("/account/settings", json={"webdav": {"enabled": False}})
    assert off.status_code == 200, off.text
    assert (await user.get("/account")).json()["webdav_enabled"] is False
    assert (await client.get("/account")).json()["webdav_enabled"] is False
    for method in ("OPTIONS", "GET", "HEAD", "PUT", "PROPFIND", "MKCOL", "DELETE"):
        for target in (url, url + "a.txt", "/dav/"):
            response = await dav.request(method, target, auth=auth)
            assert response.status_code == 404, (method, target)
            assert "DAV" not in response.headers
            assert "WWW-Authenticate" not in response.headers
    for response in (
        await client.get("/webdav/drives"),
        await client.get(f"/webdav/drives/{storage['id']}/password"),
        await client.post(f"/webdav/drives/{storage['id']}/password"),
    ):
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "webdav_disabled"
    on = await client.patch("/account/settings", json={"webdav": {"enabled": True}})
    assert on.status_code == 200
    assert (await user.get("/account")).json()["webdav_enabled"] is True
    assert (await dav.options(url)).headers["DAV"] == "1, 2"
    assert url in await listing(dav, url, auth, depth="0")
    password = await client.get(f"/webdav/drives/{storage['id']}/password")
    assert password.json()["password"] == auth[1]
