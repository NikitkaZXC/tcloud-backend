import asyncio
import hashlib
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

import main
from src.config import settings
from src.config.models import RateLimitRule
from tests.api.conftest import invite, listing, path, settle, upload
from tests.factories import make_image


def code(response) -> str:
    return response.json()["error"]["code"]


def future(seconds: int = 3600) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


@pytest.fixture
async def anonymous():
    client = AsyncClient(transport=ASGITransport(main.app), base_url="http://test/api")
    yield client
    await client.aclose()


@pytest.fixture
async def world(client, make_user, anonymous):
    owner = await make_user("owner")
    allowed = await client.patch(f"/users/{owner.user_id}", json={"can_share": True})
    assert allowed.status_code == 200 and allowed.json()["can_share"] is True
    reader = await make_user("reader")
    other = await make_user("other")
    admin = await make_user("boss", "admin")
    storage = (await owner.post("/storages", json={"name": "Shared"})).json()
    files = {}
    for name in ("docs/a.txt", "docs/sub/b.txt", "secret/c.txt", "top.txt"):
        task = await upload(owner, path(storage, name), name.encode() * 3)
        assert task["status"] == "done", task
        files[name] = task["file"]["uuid"]
    await invite(
        owner,
        reader,
        storage["id"],
        login="reader",
        path=path(storage),
        can_read=True,
        can_upload=True,
        can_delete=True,
    )
    return SimpleNamespace(
        root=client,
        owner=owner,
        reader=reader,
        other=other,
        admin=admin,
        anonymous=anonymous,
        storage=storage,
        files=files,
    )


async def share(client, **body) -> dict:
    response = await client.post("/shares", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def public(token: str, rest: str = "") -> str:
    return f"/public/shares/{token}{rest}"


async def wait_name(client, target: str, name: str, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = {
            item["name"]: item for item in (await listing(client, target))["files"]
        }
        if name in found:
            return found
        await asyncio.sleep(0.05)
    raise AssertionError(f"{name} did not appear in {target}")


async def test_who_may_create_list_and_delete_links(world):
    target = {"path": path(world.storage, "docs")}
    for actor in (world.owner, world.admin, world.root):
        await share(actor, **target)
    for actor in (world.reader, world.other):
        response = await actor.post("/shares", json=target)
        assert response.status_code == 403 and code(response) == "forbidden"
        response = await actor.get(f"/storages/{world.storage['id']}/shares")
        assert response.status_code == 403
    response = await world.anonymous.post("/shares", json=target)
    assert response.status_code == 401
    listed = await world.owner.get(f"/storages/{world.storage['id']}/shares")
    assert listed.status_code == 200 and len(listed.json()) == 3
    assert {item["creator_login"] for item in listed.json()} == {
        "owner",
        "boss",
        "root",
    }
    link = listed.json()[0]
    for actor in (world.reader, world.other):
        response = await actor.delete(f"/shares/{link['id']}")
        assert response.status_code == 404 and code(response) == "share_link_not_found"
    assert (await world.admin.delete(f"/shares/{link['id']}")).status_code == 204
    mine = await world.owner.get("/shares")
    assert mine.status_code == 200 and mine.json() == []
    assert len((await world.root.get("/shares")).json()) == 1


async def test_token_is_shown_once_and_stored_hashed(world, engine):
    created = await share(world.owner, path=path(world.storage), label="all")
    token = created["token"]
    assert created["url"] == f"/s/{token}" and len(token) >= 43
    assert created["kind"] == "storage" and created["label"] == "all"
    listed = (await world.owner.get(f"/storages/{world.storage['id']}/shares")).json()
    assert "token" not in listed[0] and "token_hash" not in listed[0]
    async with engine.connect() as connection:
        rows = (await connection.execute(text("SELECT * FROM share_links"))).all()
    assert len(rows) == 1
    assert rows[0].token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert all(token not in str(value) for value in rows[0])


async def test_view_link_lists_and_downloads_only_its_subtree(world):
    token = (await share(world.owner, path=path(world.storage, "docs")))["token"]
    anonymous = world.anonymous
    info = await anonymous.get(public(token))
    assert info.status_code == 200, info.text
    assert info.json()["kind"] == "folder" and info.json()["name"] == "docs"
    assert info.json()["can_read"] and not info.json()["can_upload"]
    assert info.headers["x-robots-tag"].startswith("noindex")
    assert info.headers["referrer-policy"] == "no-referrer"
    assert info.headers["cache-control"] == "no-store"
    root = await anonymous.get(public(token, "/items"))
    assert root.status_code == 200, root.text
    body = root.text
    assert world.storage["id"] not in body and "owner" not in body
    assert "telegram" not in body and "chat_id" not in body
    names = {item["name"]: item for item in root.json()["items"]}
    assert set(names) == {"a.txt", "sub"} and root.json()["path"] == ""
    assert names["sub"]["path"] == "sub"
    sub = await anonymous.get(public(token, "/items"), params={"path": "sub"})
    assert [item["name"] for item in sub.json()["items"]] == ["b.txt"]
    download = await anonymous.get(
        public(token, f"/files/{world.files['docs/sub/b.txt']}/download")
    )
    assert download.status_code == 200 and download.content == b"docs/sub/b.txt" * 3
    assert download.headers["content-disposition"].startswith("attachment")
    assert download.headers["referrer-policy"] == "no-referrer"
    assert download.headers["x-robots-tag"].startswith("noindex")
    for name in ("secret/c.txt", "top.txt"):
        response = await anonymous.get(
            public(token, f"/files/{world.files[name]}/download")
        )
        assert response.status_code == 404 and code(response) == "file_not_found"
        response = await anonymous.get(
            public(token, f"/files/{world.files[name]}/thumb")
        )
        assert response.status_code == 404 and code(response) == "file_not_found"
    response = await anonymous.post(
        public(token, "/uploads"), params={"name": "x.txt"}, content=b"x"
    )
    assert response.status_code == 403 and code(response) == "share_forbidden"
    response = await anonymous.delete(f"/files/{world.files['docs/a.txt']}")
    assert response.status_code == 401


async def test_upload_only_link_hides_names_and_never_overwrites(world):
    token = (
        await share(
            world.owner,
            path=path(world.storage, "docs"),
            can_read=False,
            can_upload=True,
        )
    )["token"]
    anonymous = world.anonymous
    info = (await anonymous.get(public(token))).json()
    assert not info["can_read"] and info["can_upload"]
    response = await anonymous.get(public(token, "/items"))
    assert response.status_code == 403 and code(response) == "share_forbidden"
    response = await anonymous.get(
        public(token, f"/files/{world.files['docs/a.txt']}/download")
    )
    assert response.status_code == 403
    response = await anonymous.get(
        public(token, f"/files/{world.files['docs/a.txt']}/thumb")
    )
    assert response.status_code == 403
    accepted = await anonymous.post(
        public(token, "/uploads"), params={"name": "a.txt"}, content=b"new data"
    )
    assert accepted.status_code == 202, accepted.text
    assert accepted.json() == {"status": "accepted", "size": 8}
    fresh = await anonymous.post(
        public(token, "/uploads"), params={"name": "fresh.txt"}, content=b"fresh"
    )
    assert fresh.json() == {"status": "accepted", "size": 5}
    response = await anonymous.post(
        public(token, "/uploads"),
        params={"name": "b.txt", "path": "sub"},
        content=b"x",
    )
    assert response.status_code == 403 and code(response) == "share_forbidden"
    found = await wait_name(world.owner, path(world.storage, "docs"), "a-2.txt")
    await wait_name(world.owner, path(world.storage, "docs"), "fresh.txt")
    original = await world.owner.get(f"/files/{found['a.txt']['uuid']}/download")
    assert original.content == b"docs/a.txt" * 3
    copy = await world.owner.get(f"/files/{found['a-2.txt']['uuid']}/download")
    assert copy.content == b"new data"


async def test_view_upload_link_uploads_into_existing_subfolders(world):
    token = (
        await share(world.owner, path=path(world.storage, "docs"), can_upload=True)
    )["token"]
    response = await world.anonymous.post(
        public(token, "/uploads"), params={"name": "c.txt", "path": "sub"}, content=b"c"
    )
    assert response.status_code == 202, response.text
    await wait_name(world.owner, path(world.storage, "docs/sub"), "c.txt")
    response = await world.anonymous.post(
        public(token, "/uploads"),
        params={"name": "c.txt", "path": "nope"},
        content=b"c",
    )
    assert response.status_code == 404 and code(response) == "folder_not_found"


async def test_file_link_serves_only_its_file(world):
    response = await world.owner.post(
        "/shares", json={"file_id": world.files["docs/a.txt"], "can_upload": True}
    )
    assert response.status_code == 422 and code(response) == "share_invalid_mode"
    response = await world.owner.post(
        "/shares",
        json={"file_id": world.files["docs/a.txt"], "path": path(world.storage)},
    )
    assert response.status_code == 422
    token = (await share(world.owner, file_id=world.files["docs/a.txt"]))["token"]
    info = (await world.anonymous.get(public(token))).json()
    assert info["kind"] == "file" and info["name"] == "a.txt"
    assert info["file"]["id"] == world.files["docs/a.txt"]
    assert info["file"]["size"] == len(b"docs/a.txt" * 3)
    ok = await world.anonymous.get(
        public(token, f"/files/{world.files['docs/a.txt']}/download")
    )
    assert ok.status_code == 200
    sibling = await world.anonymous.get(
        public(token, f"/files/{world.files['docs/sub/b.txt']}/download")
    )
    assert sibling.status_code == 404
    response = await world.anonymous.get(public(token, "/items"))
    assert response.status_code == 403
    response = await world.anonymous.post(
        public(token, "/uploads"), params={"name": "x.txt"}, content=b"x"
    )
    assert response.status_code == 403


@pytest.mark.parametrize(
    "bad",
    [
        "..",
        "../secret",
        "sub/../../secret",
        "/secret",
        "sub/",
        "sub//b",
        ".",
        "./sub",
        "a\x00b",
        "..\\secret",
        "sub\\..\\..",
    ],
)
async def test_paths_cannot_leave_the_link(world, bad):
    token = (
        await share(world.owner, path=path(world.storage, "docs"), can_upload=True)
    )["token"]
    response = await world.anonymous.get(public(token, "/items"), params={"path": bad})
    assert response.status_code == 422 and code(response) == "invalid_path", bad
    response = await world.anonymous.post(
        public(token, "/uploads"), params={"name": "x.txt", "path": bad}, content=b"x"
    )
    assert response.status_code == 422, bad
    response = await world.anonymous.post(
        public(token, "/uploads"), params={"name": bad}, content=b"x"
    )
    assert response.status_code == 422, bad


async def test_encoded_dots_are_plain_names(world):
    token = (await share(world.owner, path=path(world.storage, "docs")))["token"]
    for raw in ("%2e%2e", "%252e%252e%252fsecret"):
        response = await world.anonymous.get(public(token, f"/items?path={raw}"))
        assert response.status_code in (404, 422), response.text
        assert "c.txt" not in response.text


async def test_invalid_links_all_answer_the_same_404(world, engine, client):
    owner = world.owner
    expired = (await share(owner, path=path(world.storage)))["token"]
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE share_links SET expires_at = now() - interval '1 second'")
        )
    revoked = await share(owner, path=path(world.storage))
    assert (await owner.delete(f"/shares/{revoked['id']}")).status_code == 204
    exhausted = await share(
        owner,
        path=path(world.storage),
        can_read=False,
        can_upload=True,
        max_upload_bytes=3,
    )
    first = await world.anonymous.post(
        public(exhausted["token"], "/uploads"), params={"name": "q.txt"}, content=b"abc"
    )
    assert first.status_code == 202, first.text
    bodies = []
    for token in (expired, revoked["token"], exhausted["token"], "x" * 43, "nope"):
        response = await world.anonymous.get(public(token))
        assert response.status_code == 404, response.text
        bodies.append(response.json())
        response = await world.anonymous.get(public(token, "/items"))
        assert response.status_code == 404
    assert all(body == bodies[0] for body in bodies)
    assert bodies[0]["error"]["code"] == "share_not_found"
    response = await owner.post(
        "/shares", json={"path": path(world.storage), "expires_at": future(-10)}
    )
    assert response.status_code == 422


async def test_links_die_when_the_creator_loses_the_right_to_share(world):
    owner_token = (await share(world.owner, path=path(world.storage)))["token"]
    admin_storage = (await world.root.post("/storages", json={"name": "Adm"})).json()
    admin_token = (await share(world.admin, path=path(admin_storage)))["token"]
    assert (await world.anonymous.get(public(admin_token))).status_code == 200
    response = await world.root.patch(
        f"/users/{world.owner.user_id}", json={"blocked": True}
    )
    assert response.status_code == 200
    assert (await world.anonymous.get(public(owner_token))).status_code == 404
    await world.root.patch(f"/users/{world.owner.user_id}", json={"blocked": False})
    assert (await world.anonymous.get(public(owner_token))).status_code == 200
    response = await world.root.patch(
        f"/users/{world.admin.user_id}", json={"role": "user"}
    )
    assert response.status_code == 200, response.text
    assert (await world.anonymous.get(public(admin_token))).status_code == 404
    response = await world.root.delete(f"/users/{world.owner.user_id}")
    assert response.status_code == 204, response.text
    assert (await world.anonymous.get(public(owner_token))).status_code == 404
    listed = await world.root.get(f"/storages/{world.storage['id']}/shares")
    assert listed.json() == []


async def test_deleting_the_target_deletes_its_links(world):
    owner = world.owner
    folder_link = await share(owner, path=path(world.storage, "docs"))
    file_link = await share(owner, file_id=world.files["top.txt"])
    kept = await share(owner, path=path(world.storage, "secret"))
    response = await owner.delete(
        "/folders", params={"path": path(world.storage, "docs")}
    )
    assert response.status_code == 200
    assert (await owner.delete(f"/files/{world.files['top.txt']}")).status_code == 200
    listed = (await owner.get(f"/storages/{world.storage['id']}/shares")).json()
    assert [item["id"] for item in listed] == [kept["id"]]
    for token in (folder_link["token"], file_link["token"]):
        assert (await world.anonymous.get(public(token))).status_code == 404


async def test_replacing_a_file_keeps_its_link(world):
    link = await share(world.owner, file_id=world.files["top.txt"])
    task = await upload(
        world.owner, path(world.storage, "top.txt"), b"replaced", on_conflict="replace"
    )
    assert task["status"] == "done" and task["file"]["uuid"] == world.files["top.txt"]
    response = await world.anonymous.get(
        public(link["token"], f"/files/{world.files['top.txt']}/download")
    )
    assert response.content == b"replaced"


async def test_password_unlock_is_bound_to_one_link(world, monkeypatch):
    owner = world.owner
    first = await share(owner, path=path(world.storage), password="pass-one")
    second = await share(owner, path=path(world.storage), password="pass-one")
    listed = (await owner.get(f"/storages/{world.storage['id']}/shares")).json()
    assert all(item["has_password"] for item in listed)
    anonymous = world.anonymous
    response = await anonymous.get(public(first["token"]))
    assert response.status_code == 401 and code(response) == "share_password_required"
    response = await anonymous.get(
        public(first["token"], f"/files/{world.files['top.txt']}/download")
    )
    assert response.status_code == 401
    wrong = await anonymous.post(
        public(first["token"], "/unlock"), json={"password": "nope"}
    )
    assert wrong.status_code == 401 and code(wrong) == "share_password_invalid"
    unknown = await anonymous.post(public("nope", "/unlock"), json={"password": "x"})
    assert unknown.status_code == 404
    right = await anonymous.post(
        public(first["token"], "/unlock"), json={"password": "pass-one"}
    )
    assert right.status_code == 204
    cookie = right.headers["set-cookie"]
    assert (
        "HttpOnly" in cookie and f"Path=/api/public/shares/{first['token']}" in cookie
    )
    assert "samesite=strict" in cookie.lower()
    value = anonymous.cookies["share_unlock"]
    assert (await anonymous.get(public(first["token"]))).status_code == 200
    assert (await anonymous.get(public(second["token"]))).status_code == 401
    stranger = AsyncClient(
        transport=ASGITransport(main.app), base_url="http://test/api"
    )
    async with stranger:
        response = await stranger.get(
            public(second["token"]), headers={"cookie": f"share_unlock={value}"}
        )
        assert response.status_code == 401
        response = await stranger.get(
            public(first["token"]), headers={"cookie": f"share_unlock={value}"}
        )
        assert response.status_code == 200
        response = await owner.patch(
            f"/shares/{first['id']}", json={"password": "pass-two"}
        )
        assert response.status_code == 200, response.text
        response = await stranger.get(
            public(first["token"]), headers={"cookie": f"share_unlock={value}"}
        )
        assert response.status_code == 401
        response = await stranger.get(
            public(first["token"]), headers={"cookie": f"share_unlock=1.{'0' * 64}"}
        )
        assert response.status_code == 401
        assert (await owner.delete(f"/shares/{first['id']}")).status_code == 204
        response = await stranger.get(
            public(first["token"]), headers={"cookie": f"share_unlock={value}"}
        )
        assert response.status_code == 404
    response = await owner.patch(f"/shares/{second['id']}", json={"password": None})
    assert response.status_code == 200 and not response.json()["has_password"]
    assert (await anonymous.get(public(second["token"]))).status_code == 200


async def test_wrong_passwords_back_off_per_ip_and_link(world, monkeypatch):
    monkeypatch.setattr(
        settings.rate_limit, "SHARE_UNLOCK_IP", RateLimitRule(limit=100, window=60)
    )
    link = await share(world.owner, path=path(world.storage), password="secret-pw")
    url = public(link["token"], "/unlock")
    statuses = [
        (await world.anonymous.post(url, json={"password": f"guess{n}"})).status_code
        for n in range(7)
    ]
    assert statuses == [401] * 6 + [429]
    response = await world.anonymous.post(url, json={"password": "secret-pw"})
    assert response.status_code == 429 and code(response) == "rate_limited"
    assert 1 <= response.json()["error"]["retry_after"] <= 2


async def test_view_links_serve_unlimited_downloads(world):
    link = await share(world.owner, path=path(world.storage))
    target = public(link["token"], f"/files/{world.files['top.txt']}/download")
    responses = [await world.anonymous.get(target) for _ in range(10)]
    responses += await asyncio.gather(
        *(
            world.anonymous.get(target)
            for _ in range(settings.rate_limit.SHARE_LINK_STREAMS)
        )
    )
    assert all(response.status_code == 200 for response in responses)
    assert all(response.content == b"top.txt" * 3 for response in responses)
    partial = await world.anonymous.get(target, headers={"range": "bytes=1-"})
    assert partial.status_code == 206 and partial.content == (b"top.txt" * 3)[1:]
    info = (await world.anonymous.get(public(link["token"]))).json()
    assert info["can_read"] and "downloads_left" not in info
    listed = (await world.owner.get(f"/storages/{world.storage['id']}/shares")).json()
    assert "downloads" not in listed[0] and "max_downloads" not in listed[0]
    response = await world.owner.post(
        "/shares", json={"path": path(world.storage), "max_downloads": 1}
    )
    assert response.status_code == 422


async def test_upload_limits_are_exact_under_concurrency(world):
    link = await share(
        world.owner,
        path=path(world.storage, "docs"),
        can_upload=True,
        max_upload_bytes=10,
        max_file_size=4,
    )
    token = link["token"]
    info = (await world.anonymous.get(public(token))).json()
    assert info["max_file_size"] == 4 and info["upload_bytes_left"] == 10
    response = await world.anonymous.post(
        public(token, "/uploads"), params={"name": "big.txt"}, content=b"12345"
    )
    assert response.status_code == 413 and code(response) == "too_large"
    responses = await asyncio.gather(
        *(
            world.anonymous.post(
                public(token, "/uploads"), params={"name": f"f{n}.txt"}, content=b"1234"
            )
            for n in range(6)
        )
    )
    statuses = sorted(response.status_code for response in responses)
    assert statuses == [202, 202, 413, 413, 413, 413]
    assert {
        code(response) for response in responses if response.status_code == 413
    } == {"share_quota_exceeded"}
    small = await world.anonymous.post(
        public(token, "/uploads"), params={"name": "s.txt"}, content=b"12"
    )
    assert small.status_code == 202
    listed = (await world.owner.get(f"/storages/{world.storage['id']}/shares")).json()
    assert listed[0]["uploaded_bytes"] == 10
    assert (await world.anonymous.get(public(token))).json()["can_upload"] is False


async def test_failed_upload_gives_the_bytes_back(world):
    link = await share(
        world.owner,
        path=path(world.storage, "docs"),
        can_upload=True,
        max_upload_bytes=10,
    )
    response = await world.anonymous.post(
        public(link["token"], "/uploads"),
        params={"name": "x.txt"},
        content=b"1234",
        headers={"content-length": "8"},
    )
    assert response.status_code >= 400
    listed = (await world.owner.get(f"/storages/{world.storage['id']}/shares")).json()
    assert listed[0]["uploaded_bytes"] == 0


async def test_public_uploads_are_always_scanned(world, client, scanner):
    response = await client.patch(
        "/account/settings", json={"uploads": {"antivirus": False}}
    )
    assert response.status_code == 200, response.text
    root_storage = (await client.post("/storages", json={"name": "Drop"})).json()
    skipped = await upload(client, path(root_storage, "own.txt"), b"EICAR")
    assert skipped["status"] == "done"
    link = await share(world.admin, path=path(root_storage), can_upload=True)
    for name, body in (
        ("virus.txt", b"EICAR"),
        ("zip.7z", b"ENCRYPTED"),
        ("ok.txt", b"ok"),
    ):
        response = await world.anonymous.post(
            public(link["token"], "/uploads"), params={"name": name}, content=body
        )
        assert response.status_code == 202, response.text
    await wait_name(client, path(root_storage), "ok.txt")
    await settle(main.app.state.runtime.store)
    names = {
        item["name"] for item in (await listing(client, path(root_storage)))["files"]
    }
    assert names == {"own.txt", "ok.txt"}
    counts = (await world.admin.get("/tasks/counts")).json()
    assert counts["by_status"].get("failed") == 2


async def test_close_folder_removes_links_and_grants_below_only(world, make_user):
    owner, storage = world.owner, world.storage
    for folder in ("docs", "docs/sub", "secret"):
        await invite(
            owner,
            world.other,
            storage["id"],
            login="other",
            path=path(storage, folder),
            can_read=True,
        )
    links = {
        name: await share(
            owner, path=path(storage, name) if name != "-" else path(storage)
        )
        for name in ("docs", "docs/sub", "secret", "-")
    }
    file_link = await share(owner, file_id=world.files["docs/sub/b.txt"])
    top_link = await share(owner, file_id=world.files["top.txt"])
    response = await world.reader.post(
        "/shares/close", json={"path": path(storage, "docs")}
    )
    assert response.status_code == 403
    response = await owner.post("/shares/close", json={"path": path(storage, "docs")})
    assert response.status_code == 200, response.text
    assert response.json() == {"links": 3, "grants": 2}
    listed = {
        item["id"]
        for item in (await owner.get(f"/storages/{storage['id']}/shares")).json()
    }
    assert listed == {links["secret"]["id"], links["-"]["id"], top_link["id"]}
    assert file_link["id"] not in listed
    grants = (await owner.get(f"/storages/{storage['id']}/grants")).json()
    assert sorted(grant["folder"] for grant in grants) == ["", "secret"]
    response = await owner.post(
        "/shares/close", json={"file_id": world.files["top.txt"]}
    )
    assert response.json() == {"links": 1, "grants": 0}
    response = await owner.post("/shares/close", json={"path": path(storage)})
    assert response.json() == {"links": 2, "grants": 2}
    assert (await owner.get(f"/storages/{storage['id']}/grants")).json() == []
    assert (await owner.get(f"/storages/{storage['id']}/shares")).json() == []


async def test_list_filters_by_target(world):
    owner, storage = world.owner, world.storage
    docs = await share(owner, path=path(storage, "docs"), label="d")
    root = await share(owner, path=path(storage))
    file = await share(owner, file_id=world.files["docs/a.txt"])
    url = f"/storages/{storage['id']}/shares"
    by_docs = (await owner.get(url, params={"path": path(storage, "docs")})).json()
    assert [item["id"] for item in by_docs] == [docs["id"]]
    assert by_docs[0]["kind"] == "folder" and by_docs[0]["path"] == path(
        storage, "docs"
    )
    by_root = (await owner.get(url, params={"path": path(storage)})).json()
    assert [item["id"] for item in by_root] == [root["id"]]
    by_file = (
        await owner.get(url, params={"file_id": world.files["docs/a.txt"]})
    ).json()
    assert [item["id"] for item in by_file] == [file["id"]]
    assert by_file[0]["path"] == path(storage, "docs/a.txt")
    other = (await world.root.post("/storages", json={"name": "O"})).json()
    response = await owner.get(url, params={"path": path(other)})
    assert response.status_code == 422


async def test_thumbnails_of_shared_photos(world):
    photo = await upload(
        world.owner, path(world.storage, "docs/p.jpg"), make_image(), encrypt="false"
    )
    assert photo["status"] == "done", photo
    token = (await share(world.owner, path=path(world.storage, "docs")))["token"]
    response = await world.anonymous.get(
        public(token, f"/files/{photo['file']['uuid']}/thumb")
    )
    assert (
        response.status_code == 200 and response.headers["content-type"] == "image/jpeg"
    )
    assert response.headers["cache-control"] == "private, no-cache, no-transform"
    again = await world.anonymous.get(
        public(token, f"/files/{photo['file']['uuid']}/thumb"),
        headers={"if-none-match": response.headers["etag"]},
    )
    assert again.status_code == 304
    download = await world.anonymous.get(
        public(token, f"/files/{photo['file']['uuid']}/download")
    )
    assert download.status_code == 200
    assert download.headers["content-disposition"].startswith("inline")
    assert download.headers["content-security-policy"] == "sandbox"


async def test_files_of_other_storages_look_missing(world):
    foreign = (await world.other.post("/storages", json={"name": "Foreign"})).json()
    task = await upload(world.other, path(foreign, "x.txt"), b"x")
    assert task["status"] == "done", task
    token = (await share(world.owner, path=path(world.storage)))["token"]
    for rest in ("download", "thumb"):
        response = await world.anonymous.get(
            public(token, f"/files/{task['file']['uuid']}/{rest}")
        )
        assert response.status_code == 404 and code(response) == "file_not_found"


async def test_a_demoted_creator_cannot_manage_old_links(world, login_as):
    storage = (await world.root.post("/storages", json={"name": "Adm"})).json()
    link = await share(world.admin, path=path(storage))
    response = await world.root.patch(
        f"/users/{world.admin.user_id}", json={"role": "user"}
    )
    assert response.status_code == 200, response.text
    demoted = await login_as("boss", "boss-password")
    response = await demoted.patch(f"/shares/{link['id']}", json={"label": "x"})
    assert response.status_code == 404 and code(response) == "share_link_not_found"
    response = await demoted.delete(f"/shares/{link['id']}")
    assert response.status_code == 404


@pytest.mark.parametrize(
    "cookie", [b"share_unlock=\xb2.x", ("share_unlock=" + "9" * 5000 + ".x").encode()]
)
async def test_garbage_unlock_cookies_are_rejected(world, cookie):
    link = await share(world.owner, path=path(world.storage), password="secret-pw")
    response = await world.anonymous.get(
        public(link["token"]), headers={"cookie": cookie}
    )
    assert response.status_code == 401 and code(response) == "share_password_required"


async def test_public_thumbnails_skip_stream_slots_like_in_the_app(world, monkeypatch):
    photo = (
        await upload(
            world.owner,
            path(world.storage, "docs/s.png"),
            make_image("PNG"),
            encrypt="true",
        )
    )["file"]
    doc = (
        await upload(
            world.owner, path(world.storage, "docs/d.txt"), b"x", encrypt="true"
        )
    )["file"]
    token = (await share(world.owner, path=path(world.storage, "docs")))["token"]
    monkeypatch.setattr(settings.rate_limit, "SHARE_LINK_STREAMS", 0)
    thumbs = await asyncio.gather(
        *(
            world.anonymous.get(public(token, f"/files/{photo['uuid']}/thumb"))
            for _ in range(8)
        )
    )
    own = await world.owner.get(f"/files/{photo['uuid']}/thumb")
    assert all(thumb.status_code == 200 for thumb in thumbs)
    assert all(thumb.content == own.content for thumb in thumbs)
    missing = await world.anonymous.get(public(token, f"/files/{doc['uuid']}/thumb"))
    assert missing.status_code == 404 and code(missing) == "thumbnail_not_found"
    download = await world.anonymous.get(
        public(token, f"/files/{photo['uuid']}/download")
    )
    assert download.status_code == 429 and code(download) == "rate_limited"
