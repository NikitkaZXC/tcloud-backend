from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

import main
from tests.api.conftest import invite, listing, own_storage, path, upload, wait_task

NAMES = ("docs/sub/deep/a.txt", "docs/b.txt", "docsx/c.txt", "top.txt", "flat/d.txt")


def code(response) -> str:
    return response.json()["error"]["code"]


@pytest.fixture
async def site(client, make_user):
    owner = await make_user("owner")
    stranger = await make_user("stranger")
    storage = await own_storage(owner)
    files = {}
    for name in NAMES:
        task = await upload(owner, path(storage, name), name.encode() * 4)
        assert task["status"] == "done", task
        files[name] = task["file"]["uuid"]
    return SimpleNamespace(
        owner=owner, stranger=stranger, storage=storage, files=files, task=task
    )


async def test_a_user_without_grants_gets_nothing(site):
    stranger, storage, files = site.stranger, site.storage, site.files
    sid = storage["id"]
    own = (await own_storage(stranger))["id"]
    listed = (await stranger.get("/storages")).json()
    active = (await stranger.get("/storages/activity")).json()
    assert [item["id"] for item in listed] == [own]
    assert [item["storage_id"] for item in active] == [own]
    for url in (
        f"/storages/{sid}",
        f"/storages/{sid}/photo",
        f"/storages/{sid}/grants",
        f"/storages/{sid}/shares",
        f"/storages/{sid}/access",
    ):
        response = await stranger.get(url)
        assert response.status_code == 403, url
    for target in ("", "docs", "docs/sub"):
        response = await stranger.get(
            "/folders", params={"path": path(storage, target)}
        )
        assert response.status_code == 403
    for file_id in files.values():
        for suffix in ("", "/download", "/thumb"):
            response = await stranger.get(f"/files/{file_id}{suffix}")
            assert response.status_code == 404, suffix
            assert code(response) == "file_not_found"
        response = await stranger.delete(f"/files/{file_id}")
        assert response.status_code == 404 and code(response) == "file_not_found"
    response = await stranger.get(
        "/files/by-path", params={"path": path(storage, "top.txt")}
    )
    assert response.status_code == 403
    found = await stranger.get("/files/search", params={"q": "txt"})
    assert found.status_code == 200
    assert found.json()["items"] == [] and found.json()["folders"] == []
    assert found.json()["total"] == 0
    for url in ("/files/search", "/files/search/mimes", "/files/activity"):
        response = await stranger.get(url, params={"q": "a", "path": path(storage)})
        assert response.status_code == 403, url
    assert (await stranger.get("/files/search/mimes")).json() == []
    assert (await stranger.get("/files/activity")).json()["files"] == 0
    response = await stranger.post("/folders/archive", params={"path": path(storage)})
    assert response.status_code == 403
    response = await stranger.post(
        "/folders/archive/selection", json={"files": [files["top.txt"]]}
    )
    assert response.status_code == 404 and code(response) == "file_not_found"
    response = await stranger.post(
        "/folders/archive/selection", json={"folders": [path(storage, "docs")]}
    )
    assert response.status_code == 403
    response = await stranger.post("/folders", json={"path": path(storage, "new")})
    assert response.status_code == 403
    response = await stranger.delete("/folders", params={"path": path(storage, "docs")})
    assert response.status_code == 403
    response = await stranger.post(
        "/uploads", params={"path": path(storage, "x.txt")}, content=b"x"
    )
    assert response.status_code == 403
    response = await stranger.post(
        "/uploads/sessions", params={"path": path(storage, "x.txt"), "size": 1}
    )
    assert response.status_code == 403
    response = await stranger.post(
        "/uploads/from-url",
        json={"path": path(storage, "x.txt"), "url": "https://example.com/x"},
    )
    assert response.status_code == 403
    response = await stranger.post("/shares", json={"file_id": files["top.txt"]})
    assert response.status_code == 404 and code(response) == "file_not_found"
    response = await stranger.post("/shares", json={"path": path(storage)})
    assert response.status_code == 403
    response = await stranger.post("/shares/close", json={"file_id": files["top.txt"]})
    assert response.status_code == 404
    assert (await stranger.get(f"/tasks/{site.task['id']}")).status_code == 404


async def test_unknown_and_foreign_files_look_the_same(site):
    unknown = "0190a0a0-0000-7000-8000-000000000000"
    for file_id in (site.files["top.txt"], unknown):
        response = await site.stranger.get(f"/files/{file_id}")
        assert response.status_code == 404 and code(response) == "file_not_found"


async def test_api_keys_get_no_more_than_their_user(site, client):
    created = await client.post(
        f"/users/{site.stranger.user_id}/api-keys", json={"name": "k"}
    )
    assert created.status_code == 201, created.text
    async with AsyncClient(
        transport=ASGITransport(main.app),
        base_url="http://test/api",
        headers={"X-API-Key": created.json()["key"]},
    ) as keyed:
        own = await own_storage(site.stranger)
        assert (await keyed.get("/storages")).json() == [own]
        response = await keyed.get(f"/files/{site.files['top.txt']}/download")
        assert response.status_code == 404


async def grant(site, rest: str, **rights) -> None:
    await invite(
        site.owner,
        site.stranger,
        site.storage["id"],
        login="stranger",
        path=path(site.storage, rest),
        **rights,
    )


async def test_a_subfolder_grant_opens_exactly_that_subtree(site):
    stranger, storage, files = site.stranger, site.storage, site.files
    await grant(site, "docs/sub")
    assert {item["id"] for item in (await stranger.get("/storages")).json()} == {
        storage["id"],
        (await own_storage(stranger))["id"],
    }
    root = await listing(stranger, path(storage))
    assert [item["name"] for item in root["items"]] == ["docs"]
    docs = await listing(stranger, path(storage, "docs"))
    assert [item["name"] for item in docs["items"]] == ["sub"]
    deep = await listing(stranger, path(storage, "docs/sub/deep"))
    assert [item["name"] for item in deep["items"]] == ["a.txt"]
    assert (
        await stranger.get(f"/files/{files['docs/sub/deep/a.txt']}/download")
    ).status_code == 200
    for name in ("docs/b.txt", "docsx/c.txt", "top.txt", "flat/d.txt"):
        response = await stranger.get(f"/files/{files[name]}")
        assert response.status_code == 404, name
    for target in ("docsx", "flat"):
        response = await stranger.get(
            "/folders", params={"path": path(storage, target)}
        )
        assert response.status_code == 403
    found = (await stranger.get("/files/search", params={"q": "txt"})).json()
    assert [item["name"] for item in found["items"]] == ["a.txt"]
    response = await stranger.post(
        "/uploads", params={"path": path(storage, "docs/sub/x.txt")}, content=b"x"
    )
    assert response.status_code == 403
    task, _ = await archive(stranger, path(storage, "docs"))
    assert task["status"] == "done"
    stats = next(
        item
        for item in (await stranger.get("/storages")).json()
        if item["id"] == storage["id"]
    )
    assert stats["files"] == 1


async def archive(client, target: str):
    response = await client.post("/folders/archive", params={"path": target})
    assert response.status_code == 202, response.text
    task = await wait_task(client, response.json()["id"])
    return task, await client.get(f"/tasks/{task['id']}/archive")


async def test_a_flat_grant_does_not_open_subfolders(site):
    stranger, storage, files = site.stranger, site.storage, site.files
    await grant(site, "docs", recursive=False)
    docs = await listing(stranger, path(storage, "docs"))
    assert [item["name"] for item in docs["items"]] == ["b.txt"]
    response = await stranger.get(
        "/folders", params={"path": path(storage, "docs/sub")}
    )
    assert response.status_code == 403
    response = await stranger.get(f"/files/{files['docs/sub/deep/a.txt']}")
    assert response.status_code == 404
    found = (await stranger.get("/files/search", params={"q": "txt"})).json()
    assert [item["name"] for item in found["items"]] == ["b.txt"]
    response = await stranger.delete("/folders", params={"path": path(storage, "docs")})
    assert response.status_code == 403


async def test_visible_but_not_allowed_is_still_403(site):
    await grant(site, "docs")
    response = await site.stranger.delete(f"/files/{site.files['docs/b.txt']}")
    assert response.status_code == 403 and code(response) == "forbidden"
    response = await site.stranger.post(
        "/shares", json={"file_id": site.files["docs/b.txt"]}
    )
    assert response.status_code == 403
