import asyncio
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

import main
from src.config import settings
from tests.api.conftest import path, upload, wait_task
from tests.factories import PDF

ACTORS = [
    "anonymous",
    "pending",
    "owner",
    "other",
    "outsider",
    "reader",
    "admin",
    "root",
]
FULL = {"owner", "admin", "root"}
SIGNED_OUT = {"anonymous", "pending"}


def code(response) -> str:
    return response.json()["error"]["code"]


@pytest.fixture
async def world(client, make_user, remote):
    owner = await make_user("owner")
    other = await make_user("other")
    outsider = await make_user("outsider")
    reader = await make_user("reader")
    admin = await make_user("boss", "admin")
    response = await owner.post("/storages", json={"name": "Mine"})
    assert response.status_code == 201, response.text
    storage = response.json()
    assert storage["owner_id"] == owner.user_id
    foreign = (await other.post("/storages", json={"name": "Theirs"})).json()
    await other.put(
        f"/storages/{foreign['id']}/grants",
        json={"login": "outsider", "path": path(foreign), "can_read": True},
    )
    docs = await upload(owner, path(storage, "docs/a.pdf"), PDF)
    secret = await upload(owner, path(storage, "secret/b.pdf"), PDF)
    assert docs["status"] == secret["status"] == "done", (docs, secret)
    granted = await owner.put(
        f"/storages/{storage['id']}/grants",
        json={"login": "READER", "path": path(storage, "docs"), "can_read": True},
    )
    assert granted.status_code == 200, granted.text
    assert granted.json()["login"] == "reader"
    anonymous = AsyncClient(
        transport=ASGITransport(main.app), base_url="http://test/api"
    )
    pending = AsyncClient(transport=ASGITransport(main.app), base_url="http://test/api")
    yield SimpleNamespace(
        clients={
            "anonymous": anonymous,
            "pending": pending,
            "owner": owner,
            "other": other,
            "outsider": outsider,
            "reader": reader,
            "admin": admin,
            "root": client,
        },
        storage=storage,
        foreign=foreign,
        docs=docs["file"]["uuid"],
        secret=secret["file"]["uuid"],
        docs_task=docs["id"],
        remote=remote,
    )
    await anonymous.aclose()
    await pending.aclose()


def expect(actor: str, allowed: set[str], ok: int, denied: int = 403) -> int:
    if actor in SIGNED_OUT:
        return 401
    return ok if actor in allowed else denied


READS = [
    (
        "storage",
        lambda w: ("GET", f"/storages/{w.storage['id']}"),
        FULL | {"reader"},
        200,
    ),
    (
        "storage photo",
        lambda w: ("GET", f"/storages/{w.storage['id']}/photo"),
        FULL | {"reader"},
        404,
    ),
    (
        "storage grants",
        lambda w: ("GET", f"/storages/{w.storage['id']}/grants"),
        FULL,
        200,
    ),
    (
        "root listing",
        lambda w: ("GET", "/folders", {"path": path(w.storage)}),
        FULL | {"reader"},
        200,
    ),
    (
        "granted listing",
        lambda w: ("GET", "/folders", {"path": path(w.storage, "docs")}),
        FULL | {"reader"},
        200,
    ),
    (
        "secret listing",
        lambda w: ("GET", "/folders", {"path": path(w.storage, "secret")}),
        FULL,
        200,
    ),
    (
        "granted file",
        lambda w: ("GET", f"/files/{w.docs}"),
        FULL | {"reader"},
        200,
        404,
    ),
    ("secret file", lambda w: ("GET", f"/files/{w.secret}"), FULL, 200, 404),
    (
        "granted download",
        lambda w: ("GET", f"/files/{w.docs}/download"),
        FULL | {"reader"},
        200,
        404,
    ),
    (
        "secret download",
        lambda w: ("GET", f"/files/{w.secret}/download"),
        FULL,
        200,
        404,
    ),
    (
        "secret by path",
        lambda w: ("GET", "/files/by-path", {"path": path(w.storage, "secret/b.pdf")}),
        FULL,
        200,
    ),
    (
        "storage mimes",
        lambda w: ("GET", "/files/search/mimes", {"path": path(w.storage)}),
        FULL | {"reader"},
        200,
    ),
    (
        "storage activity map",
        lambda w: ("GET", "/files/activity", {"path": path(w.storage)}),
        FULL | {"reader"},
        200,
    ),
    (
        "secret search",
        lambda w: (
            "GET",
            "/files/search",
            {"q": "b", "path": path(w.storage, "secret")},
        ),
        FULL,
        200,
    ),
    (
        "upload task",
        lambda w: ("GET", f"/tasks/{w.docs_task}"),
        {"owner", "admin", "root"},
        200,
        404,
    ),
]


@pytest.mark.parametrize("actor", ACTORS)
@pytest.mark.parametrize(
    "name,request_of,allowed,ok,denied",
    [(*item, 403) if len(item) == 4 else item for item in READS],
    ids=[item[0] for item in READS],
)
async def test_read_matrix(world, actor, name, request_of, allowed, ok, denied):
    method, url, *params = request_of(world)
    response = await world.clients[actor].request(
        method, url, params=params[0] if params else None
    )
    assert response.status_code == expect(actor, allowed, ok, denied), (
        name,
        response.text,
    )


async def write(world, actor: str, op: str):
    client, storage = world.clients[actor], world.storage
    target = path(storage, f"in/{actor}-{op}.txt")
    match op:
        case "rename":
            return await client.patch(f"/storages/{storage['id']}", json={"name": "x"})
        case "photo delete":
            return await client.delete(f"/storages/{storage['id']}/photo")
        case "photo set":
            return await client.put(f"/storages/{storage['id']}/photo", content=PDF)
        case "folder create":
            return await client.post("/folders", json={"path": path(storage, actor)})
        case "upload":
            return await client.post("/uploads", params={"path": target}, content=b"x")
        case "from url":
            return await client.post(
                "/uploads/from-url", json={"path": target, "url": world.remote + "/f"}
            )
        case "session":
            return await client.post(
                "/uploads/sessions", params={"path": target, "size": 1}
            )
        case "archive":
            return await client.post("/folders/archive", params={"path": path(storage)})
        case "selection archive":
            return await client.post(
                "/folders/archive/selection",
                json={"files": [world.secret]},
            )
        case "file delete":
            return await client.delete(f"/files/{world.secret}")
        case "folder delete":
            return await client.delete(
                "/folders", params={"path": path(storage, "secret")}
            )
        case "grant":
            return await client.put(
                f"/storages/{storage['id']}/grants",
                json={"login": "other", "path": path(storage), "can_read": True},
            )


WRITES = {
    "rename": 200,
    "photo delete": 200,
    "photo set": 415,
    "folder create": 201,
    "upload": 202,
    "from url": 202,
    "session": 201,
    "archive": 202,
    "selection archive": 202,
    "file delete": 204,
    "folder delete": 200,
    "grant": 200,
}


@pytest.mark.parametrize("actor", ACTORS)
@pytest.mark.parametrize("op", list(WRITES))
async def test_write_matrix(world, actor, op):
    response = await write(world, actor, op)
    allowed = FULL | {"reader"} if op == "archive" else FULL
    denied = 404 if op in ("selection archive", "file delete") else 403
    assert response.status_code == expect(
        actor, allowed, WRITES[op], denied
    ), response.text
    if op == "archive" and actor == "reader":
        assert response.json()["archive"]["files"] == 1
    if actor not in FULL:
        listing = await world.clients["owner"].get(f"/files/{world.secret}")
        assert listing.status_code == 200


async def test_batch_and_foreign_sessions_and_storage_delete(world):
    storage, owner = world.storage, world.clients["owner"]
    target = path(storage, "in/batch.txt")
    for actor in ("other", "reader"):
        response = await world.clients[actor].post(
            "/uploads/batch",
            json={"items": [{"path": target, "url": world.remote + "/f"}]},
        )
        assert response.status_code == 202
        assert [item["error"]["code"] for item in response.json()["items"]] == [
            "forbidden"
        ], response.text
    created = await owner.post(
        "/uploads/sessions", params={"path": path(storage, "in/s.txt"), "size": 2}
    )
    assert created.status_code == 201, created.text
    session = created.json()["session_id"]
    for actor in ("other", "reader"):
        client = world.clients[actor]
        assert (await client.get(f"/uploads/sessions/{session}")).status_code == 404
        assert (await client.head(f"/uploads/sessions/{session}")).status_code == 404
        response = await client.put(
            f"/uploads/sessions/{session}", params={"offset": 0}, content=b"ab"
        )
        assert response.status_code == 404
        assert (await client.delete(f"/uploads/sessions/{session}")).status_code == 404
        assert (await client.get(f"/tasks/{world.docs_task}")).status_code == 404
    assert (await owner.delete(f"/uploads/sessions/{session}")).status_code == 204
    for actor in ("other", "reader"):
        response = await world.clients[actor].delete(f"/storages/{storage['id']}")
        assert response.status_code == 403
    assert (await owner.delete(f"/storages/{storage['id']}")).status_code == 204
    reader_grants = (await world.clients["reader"].get("/users/me")).json()["grants"]
    assert reader_grants == []


async def test_lists_and_stats_never_count_others_files(world):
    owner, other, reader = (
        world.clients[name] for name in ("owner", "other", "reader")
    )
    mine = {item["id"]: item for item in (await owner.get("/storages")).json()}
    assert set(mine) == {world.storage["id"]}
    assert mine[world.storage["id"]]["files"] == 2
    theirs = {item["id"] for item in (await other.get("/storages")).json()}
    assert theirs == {world.foreign["id"]}
    seen = {item["id"]: item for item in (await reader.get("/storages")).json()}
    assert (
        set(seen) == {world.storage["id"]} and seen[world.storage["id"]]["files"] == 1
    )
    for client, count in ((owner, 2), (reader, 1), (other, 0)):
        found = (await client.get("/files/search", params={"q": "pdf"})).json()
        assert found["total"] == count, found
    activity = {
        item["storage_id"] for item in (await other.get("/storages/activity")).json()
    }
    assert activity == {world.foreign["id"]}


async def test_storage_cap_and_hourly_limit(world, monkeypatch):
    owner = world.clients["owner"]
    monkeypatch.setattr(settings.app, "USER_MAX_STORAGES", 2)
    assert (await owner.post("/storages", json={"name": "Two"})).status_code == 201
    response = await owner.post("/storages", json={"name": "Three"})
    assert response.status_code == 409 and code(response) == "storage_limit"
    admin = world.clients["admin"]
    for index in range(3):
        assert (
            await admin.post("/storages", json={"name": f"A{index}"})
        ).status_code == 201
    monkeypatch.setattr(settings.app, "USER_MAX_STORAGES", 100)
    monkeypatch.setattr(settings.rate_limit.STORAGE_CREATE_USER, "limit", 3)
    response = await owner.post("/storages", json={"name": "Four"})
    assert response.status_code == 429 and code(response) == "rate_limited"


async def test_deleted_owner_leaves_storage_to_admins(world):
    root, storage = world.clients["root"], world.storage
    owner_id = world.clients["owner"].user_id
    assert (await root.delete(f"/users/{owner_id}")).status_code == 204
    found = await root.get(f"/storages/{storage['id']}")
    assert found.status_code == 200 and found.json()["owner_id"] is None
    reader = world.clients["reader"]
    assert (await reader.get(f"/files/{world.docs}")).status_code == 200
    response = await reader.patch(f"/storages/{storage['id']}", json={"name": "x"})
    assert response.status_code == 403


async def test_owner_grant_rules(world, client, make_user, engine):
    owner, storage = world.clients["owner"], world.storage
    url = f"/storages/{storage['id']}/grants"
    grant = {"path": path(storage, "docs"), "can_read": True}
    response = await owner.put(url, json={**grant, "login": "owner"})
    assert response.status_code == 403
    for login in ("nobody", "boss", "root"):
        response = await owner.put(url, json={**grant, "login": login})
        assert response.status_code == 404 and code(response) == "user_not_found"
    blocked = await make_user("blocked")
    await client.patch(f"/users/{blocked.user_id}", json={"blocked": True})
    response = await owner.put(url, json={**grant, "login": "blocked"})
    assert response.status_code == 404 and code(response) == "user_not_found"
    async with engine.begin() as connection:
        from sqlalchemy import text

        await connection.execute(
            text("UPDATE users SET pending = true WHERE login = 'other'")
        )
    response = await owner.put(url, json={**grant, "login": "other"})
    assert response.status_code == 404 and code(response) == "user_not_found"
    response = await owner.put(
        url, json={"login": "outsider", "path": path(world.foreign), "can_read": True}
    )
    assert response.status_code == 422 and code(response) == "storage_mismatch"
    response = await owner.put(
        f"/storages/{world.foreign['id']}/grants",
        json={"login": "outsider", "path": path(world.foreign), "can_delete": True},
    )
    assert response.status_code == 403
    foreign_grants = (
        await client.get(f"/storages/{world.foreign['id']}/grants")
    ).json()
    assert (
        await owner.get(f"/storages/{world.foreign['id']}/grants")
    ).status_code == 403
    response = await owner.delete(
        f"/storages/{world.foreign['id']}/grants/{foreign_grants[0]['id']}"
    )
    assert response.status_code == 403
    response = await owner.delete(f"{url}/{foreign_grants[0]['id']}")
    assert response.status_code == 404 and code(response) == "grant_not_found"
    for extra in ({"role": "admin"}, {"user_id": world.clients["reader"].user_id}):
        response = await owner.put(url, json={**grant, "login": "reader", **extra})
        assert response.status_code == 422
    listed = (await owner.get(url)).json()
    assert [(item["login"], item["folder"]) for item in listed] == [("reader", "docs")]
    reader = world.clients["reader"]
    assert (await reader.get("/users")).status_code == 403
    assert (
        await reader.post("/users", json={"login": "xuser", "password": "x-password"})
    ).status_code == 403
    assert (await owner.get("/users")).status_code == 403
    assert (await owner.get(f"/users/{reader.user_id}/grants")).status_code == 403
    assert (await owner.post(f"/users/{reader.user_id}/approve")).status_code == 403
    assert (await owner.get("/telegram")).status_code == 403
    assert (await owner.post("/files/previews/backfill")).status_code == 403
    assert (await owner.delete(f"{url}/{listed[0]['id']}")).status_code == 204
    assert (await reader.get(f"/files/{world.docs}")).status_code == 404


async def test_admin_task_still_sees_foreign_task(world):
    task = await wait_task(world.clients["admin"], world.docs_task)
    assert task["status"] == "done"


def slow_channels(telegram, monkeypatch) -> None:
    create = telegram.create_channel

    async def slow(title: str, about: str) -> int:
        await asyncio.sleep(0.1)
        return await create(title, about)

    monkeypatch.setattr(telegram, "create_channel", slow)


async def test_global_cap_on_user_storages(world, telegram, monkeypatch):
    monkeypatch.setattr(settings.app, "USERS_MAX_STORAGES", 3)
    owner, outsider, reader, admin = (
        world.clients[name] for name in ("owner", "outsider", "reader", "admin")
    )
    assert (await owner.post("/storages", json={"name": "Third"})).status_code == 201
    response = await outsider.post("/storages", json={"name": "Over"})
    assert response.status_code == 409 and response.json()["error"] == {
        "code": "storages_full",
        "message": "users already own the maximum number of storages, ask an admin",
        "limit": 3,
    }
    assert (await admin.post("/storages", json={"name": "Admin"})).status_code == 201
    monkeypatch.setattr(settings.app, "USERS_MAX_STORAGES", 4)
    slow_channels(telegram, monkeypatch)
    responses = await asyncio.gather(
        outsider.post("/storages", json={"name": "Race1"}),
        reader.post("/storages", json={"name": "Race2"}),
    )
    assert sorted(response.status_code for response in responses) == [201, 409]
    assert {code(r) for r in responses if r.status_code == 409} == {"storages_full"}


async def test_per_user_cap_is_race_safe(world, telegram, monkeypatch):
    monkeypatch.setattr(settings.app, "USER_MAX_STORAGES", 2)
    slow_channels(telegram, monkeypatch)
    owner = world.clients["owner"]
    responses = await asyncio.gather(
        *(owner.post("/storages", json={"name": f"R{index}"}) for index in range(3))
    )
    assert sorted(response.status_code for response in responses) == [201, 409, 409]
