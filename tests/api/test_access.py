from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from tests.api.conftest import listing, path, upload


@pytest.fixture
async def tree(client, make_user):
    owner = await make_user("owner")
    friend = await make_user("friend")
    stranger = await make_user("stranger")
    allowed = await client.patch(f"/users/{owner.user_id}", json={"can_share": True})
    assert allowed.status_code == 200, allowed.text
    storage = (await owner.post("/storages", json={"name": "Tree"})).json()
    files = {}
    for name in ("docs/sub/deep/a.txt", "docsx/b.txt", "top.txt", "plain/c.txt"):
        task = await upload(owner, path(storage, name), name.encode())
        assert task["status"] == "done", task
        files[name] = task["file"]["uuid"]
    return SimpleNamespace(
        root=client,
        owner=owner,
        friend=friend,
        stranger=stranger,
        storage=storage,
        files=files,
    )


async def grant(world, rest: str, **rights) -> dict:
    response = await world.owner.put(
        f"/storages/{world.storage['id']}/grants",
        json={"login": "friend", "path": path(world.storage, rest), **rights},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def link(world, **body) -> dict:
    response = await world.owner.post("/shares", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def marks(page: dict) -> dict:
    return {item["name"]: item["access"] for item in page["items"]}


async def storage_access(client, storage: dict):
    storages = (await client.get("/storages")).json()
    return next(item for item in storages if item["id"] == storage["id"])["access"]


async def test_nothing_shared_gives_empty_marks(tree):
    page = marks(await listing(tree.owner, path(tree.storage)))
    assert page["docs"] == {"people": None, "links": None}
    assert page["top.txt"] == {"people": None, "links": None}
    assert await storage_access(tree.owner, tree.storage) == {
        "people": None,
        "links": None,
    }


async def test_grants_mark_self_and_inside_without_prefix_leaks(tree):
    await grant(tree, "docs/sub")
    root = marks(await listing(tree.owner, path(tree.storage)))
    assert root["docs"] == {"people": "inside", "links": None}
    assert root["docsx"] == {"people": None, "links": None}
    assert root["top.txt"] == {"people": None, "links": None}
    docs = marks(await listing(tree.owner, path(tree.storage, "docs")))
    assert docs["sub"] == {"people": "self", "links": None}
    sub = marks(await listing(tree.owner, path(tree.storage, "docs/sub")))
    assert sub["deep"] == {"people": None, "links": None}
    assert await storage_access(tree.owner, tree.storage) == {
        "people": "inside",
        "links": None,
    }
    await grant(tree, "")
    assert (await storage_access(tree.owner, tree.storage))["people"] == "self"


async def test_links_mark_folders_files_and_storage(tree):
    await link(tree, path=path(tree.storage, "docs/sub/deep"))
    await link(tree, file_id=tree.files["top.txt"])
    root = marks(await listing(tree.owner, path(tree.storage)))
    assert root["docs"] == {"people": None, "links": "inside"}
    assert root["docsx"]["links"] is None
    assert root["top.txt"] == {"people": None, "links": "self"}
    deep = marks(await listing(tree.owner, path(tree.storage, "docs/sub")))
    assert deep["deep"]["links"] == "self"
    assert (await storage_access(tree.owner, tree.storage))["links"] == "inside"
    await link(tree, path=path(tree.storage))
    assert (await storage_access(tree.owner, tree.storage))["links"] == "self"


async def test_file_link_marks_its_folders_inside(tree):
    await link(tree, file_id=tree.files["docsx/b.txt"])
    root = marks(await listing(tree.owner, path(tree.storage)))
    assert root["docsx"]["links"] == "inside" and root["docs"]["links"] is None
    inner = marks(await listing(tree.owner, path(tree.storage, "docsx")))
    assert inner["b.txt"]["links"] == "self"


async def test_expired_links_do_not_count(tree, engine):
    created = await link(tree, path=path(tree.storage, "docs"))
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE share_links SET expires_at = :at WHERE id = :id"),
            {"at": datetime.now(UTC) - timedelta(minutes=1), "id": created["id"]},
        )
    root = marks(await listing(tree.owner, path(tree.storage)))
    assert root["docs"]["links"] is None
    response = await tree.owner.get(f"/storages/{tree.storage['id']}/access")
    assert response.json() == []


async def test_viewers_without_management_get_no_marks(tree, make_user):
    await grant(tree, "")
    await link(tree, path=path(tree.storage, "docs"))
    page = await listing(tree.friend, path(tree.storage))
    assert all(item["access"] is None for item in page["items"])
    assert await storage_access(tree.friend, tree.storage) is None
    admin = await make_user("boss", "admin")
    assert marks(await listing(admin, path(tree.storage)))["docs"]["links"] == "self"
    assert (await storage_access(tree.root, tree.storage))["people"] == "self"
    url = f"/storages/{tree.storage['id']}/access"
    for actor in (tree.friend, tree.stranger):
        response = await actor.get(url)
        assert response.status_code == 403
    assert (await admin.get(url)).status_code == 200


async def test_overview_lists_entries_on_below_and_above(tree):
    top = await grant(tree, "", recursive=True)
    flat = await grant(tree, "plain", recursive=False, can_upload=True)
    deep = await grant(tree, "docs/sub/deep")
    folder_link = await link(tree, path=path(tree.storage, "docs/sub"), label="sub")
    file_link = await link(tree, file_id=tree.files["docs/sub/deep/a.txt"])
    await link(tree, path=path(tree.storage, "docsx"))
    url = f"/storages/{tree.storage['id']}/access"

    everything = (await tree.owner.get(url)).json()
    assert len(everything) == 6
    assert {entry["relation"] for entry in everything} == {"self", "inside"}

    entries = (
        await tree.owner.get(url, params={"path": path(tree.storage, "docs/sub")})
    ).json()
    by_id = {entry["id"]: entry for entry in entries}
    assert set(by_id) == {top["id"], deep["id"], folder_link["id"], file_link["id"]}
    assert flat["id"] not in by_id
    assert by_id[top["id"]]["relation"] == "above"
    assert by_id[top["id"]]["type"] == "storage"
    assert by_id[top["id"]]["user"] == {
        "id": tree.friend.user_id,
        "login": "friend",
    }
    assert by_id[deep["id"]] | {"user": None} == {
        "kind": "user",
        "id": deep["id"],
        "type": "folder",
        "path": path(tree.storage, "docs/sub/deep"),
        "relative": "docs/sub/deep",
        "folder_id": None,
        "file_id": None,
        "relation": "inside",
        "recursive": True,
        "can_read": True,
        "can_upload": False,
        "can_delete": False,
        "user": None,
        "link": None,
    }
    sub = by_id[folder_link["id"]]
    assert sub["kind"] == "link" and sub["relation"] == "self"
    assert sub["type"] == "folder" and sub["relative"] == "docs/sub"
    assert sub["folder_id"] == folder_link["folder_id"]
    assert sub["link"]["label"] == "sub" and sub["user"] is None
    one = by_id[file_link["id"]]
    assert one["type"] == "file" and one["relation"] == "inside"
    assert one["relative"] == "docs/sub/deep/a.txt"
    assert one["file_id"] == tree.files["docs/sub/deep/a.txt"]
    assert one["recursive"] is False
    for entry in [*everything, *entries]:
        if entry["link"]:
            assert "token" not in entry["link"] and "token_hash" not in entry["link"]
            assert folder_link["token"] not in str(entry)

    plain = (
        await tree.owner.get(url, params={"path": path(tree.storage, "plain")})
    ).json()
    assert {entry["id"]: entry["relation"] for entry in plain} == {
        top["id"]: "above",
        flat["id"]: "self",
    }

    revoked = await tree.owner.delete(
        f"/storages/{tree.storage['id']}/grants/{deep['id']}"
    )
    assert revoked.status_code == 204
    assert (await tree.owner.delete(f"/shares/{file_link['id']}")).status_code == 204
    left = (
        await tree.owner.get(url, params={"path": path(tree.storage, "docs/sub")})
    ).json()
    assert {entry["id"] for entry in left} == {top["id"], folder_link["id"]}


async def test_overview_path_must_be_in_the_storage(tree):
    other = (await tree.root.post("/storages", json={"name": "Other"})).json()
    response = await tree.owner.get(
        f"/storages/{tree.storage['id']}/access", params={"path": path(other)}
    )
    assert response.status_code == 422
