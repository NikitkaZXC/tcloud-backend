import io
import zipfile

from tests.api.conftest import invite, path, upload, wait_task

NAMES = ("docs/a.txt", "docs/sub/b.txt", "secret/c.txt", "top.txt")


def code(response) -> str:
    return response.json()["error"]["code"]


def names(response) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        return sorted(archive.namelist())


async def setup(make_user, **grant):
    owner = await make_user("owner")
    friend = await make_user("friend")
    storage = (await owner.post("/storages", json={"name": "Box"})).json()
    files = {}
    for name in NAMES:
        task = await upload(owner, path(storage, name), name.encode())
        assert task["status"] == "done", task
        files[name] = task["file"]["uuid"]
    await invite(
        owner,
        friend,
        storage["id"],
        login="friend",
        path=path(storage, "docs"),
        **grant,
    )
    return friend, storage, files


async def archived(client, response) -> tuple[dict, object]:
    assert response.status_code == 202, response.text
    task = await wait_task(client, response.json()["id"])
    assert task["status"] == "done", task
    return task, await client.get(f"/tasks/{task['id']}/archive")


async def test_recursive_grantee_archives_the_whole_subtree(make_user):
    friend, storage, files = await setup(make_user, can_read=True, recursive=True)
    _, response = await archived(
        friend,
        await friend.post(
            "/folders/archive", params={"path": path(storage, "docs"), "format": "zip"}
        ),
    )
    assert response.status_code == 200
    assert names(response) == ["a.txt", "sub/b.txt"]
    _, response = await archived(
        friend,
        await friend.post(
            "/folders/archive", params={"path": path(storage), "format": "zip"}
        ),
    )
    assert names(response) == ["docs/a.txt", "docs/sub/b.txt"]
    _, response = await archived(
        friend,
        await friend.post(
            "/folders/archive/selection",
            json={
                "folders": [path(storage, "docs/sub")],
                "files": [files["docs/a.txt"]],
                "format": "zip",
            },
        ),
    )
    assert names(response) == ["a.txt", "sub/b.txt"]


async def test_flat_grantee_archives_only_direct_files(make_user):
    friend, storage, files = await setup(make_user, can_read=True, recursive=False)
    _, response = await archived(
        friend,
        await friend.post(
            "/folders/archive", params={"path": path(storage, "docs"), "format": "zip"}
        ),
    )
    assert names(response) == ["a.txt"]
    _, response = await archived(
        friend,
        await friend.post(
            "/folders/archive/selection",
            json={"folders": [path(storage, "docs")], "format": "zip"},
        ),
    )
    assert names(response) == ["docs/a.txt"]
    response = await friend.post(
        "/folders/archive", params={"path": path(storage, "docs/sub")}
    )
    assert response.status_code == 403
    response = await friend.post(
        "/folders/archive/selection", json={"files": [files["docs/sub/b.txt"]]}
    )
    assert response.status_code == 404 and code(response) == "file_not_found"


async def test_upload_only_grantee_cannot_archive(make_user):
    friend, storage, files = await setup(
        make_user, can_read=False, can_upload=True, recursive=True
    )
    for target in ("docs", "docs/sub", ""):
        response = await friend.post(
            "/folders/archive", params={"path": path(storage, target)}
        )
        assert response.status_code == 403, target
    response = await friend.post(
        "/folders/archive/selection", json={"folders": [path(storage, "docs")]}
    )
    assert response.status_code == 403
    response = await friend.post(
        "/folders/archive/selection", json={"files": [files["docs/a.txt"]]}
    )
    assert response.status_code == 404 and code(response) == "file_not_found"


async def test_grantee_archive_is_downloadable_only_by_the_grantee(make_user):
    friend, storage, _ = await setup(make_user, can_read=True, recursive=True)
    stranger = await make_user("stranger")
    task, response = await archived(
        friend,
        await friend.post("/folders/archive", params={"path": path(storage, "docs")}),
    )
    assert response.status_code == 200
    other = await stranger.get(f"/tasks/{task['id']}/archive")
    assert other.status_code == 404
