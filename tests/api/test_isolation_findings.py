import hashlib
import io
import zipfile
from types import SimpleNamespace

import pytest

from src.application.services import folder as folder_module
from src.application.services import upload as upload_module
from tests.api.conftest import path, upload, wait_task


def code(response) -> str:
    return response.json()["error"]["code"]


@pytest.fixture
async def site(client, make_user):
    owner = await make_user("owner")
    stranger = await make_user("stranger")
    storage = (await owner.post("/storages", json={"name": "Private"})).json()
    files = {}
    for name in ("docs/a.txt", "docs/b.txt", "secret/c.txt"):
        task = await upload(owner, path(storage, name), name.encode() * 4)
        assert task["status"] == "done", task
        files[name] = task["file"]["uuid"]
    return SimpleNamespace(
        root=client, owner=owner, stranger=stranger, storage=storage, files=files
    )


async def grant(site, rest: str, **rights) -> dict:
    response = await site.owner.put(
        f"/storages/{site.storage['id']}/grants",
        json={"login": "stranger", "path": path(site.storage, rest), **rights},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def revoke(site, granted: dict) -> None:
    response = await site.owner.delete(
        f"/storages/{site.storage['id']}/grants/{granted['id']}"
    )
    assert response.status_code == 204, response.text


async def test_i1_foreign_file_ids_answer_404_like_unknown_ones(site):
    unknown = "0190a0a0-0000-7000-8000-000000000000"
    secret = site.files["secret/c.txt"]
    for file_id in (secret, unknown):
        for method, url, body in (
            ("GET", f"/files/{file_id}", None),
            ("GET", f"/files/{file_id}/download", None),
            ("GET", f"/files/{file_id}/thumb", None),
            ("DELETE", f"/files/{file_id}", None),
            ("POST", "/shares", {"file_id": file_id}),
            ("POST", "/shares/close", {"file_id": file_id}),
            ("POST", "/folders/archive/selection", {"files": [file_id]}),
        ):
            response = await site.stranger.request(method, url, json=body)
            assert response.status_code == 404, (method, url, response.text)
            assert code(response) == "file_not_found"


async def test_i2_task_view_stops_showing_a_file_after_access_is_lost(site):
    granted = await grant(site, "docs", can_upload=True, can_delete=True)
    mine = await upload(site.stranger, path(site.storage, "docs/mine.txt"), b"mine")
    assert mine["status"] == "done" and mine["file"]["size"] == 4
    await revoke(site, granted)
    secret = b"owner replaced this with something private" * 3
    replaced = await upload(
        site.owner,
        path(site.storage, "docs/mine.txt"),
        secret,
        on_conflict="replace",
    )
    assert replaced["status"] == "done", replaced
    assert replaced["file"]["uuid"] == mine["file"]["uuid"]
    view = (await site.stranger.get(f"/tasks/{mine['id']}")).json()
    assert view["file"] is None or (
        view["file"]["size"] == 4
        and view["file"]["sha256"] != hashlib.sha256(secret).hexdigest()
    ), view["file"]
    listed = (await site.stranger.get("/tasks", params={"ids": [mine["id"]]})).json()
    assert all(item["file"] is None for item in listed["items"]), listed


async def test_i3_archive_is_built_from_files_readable_when_it_runs(site, monkeypatch):
    granted = await grant(site, "docs")
    held = []

    async def hold(*args):
        held.append(args)

    original = folder_module.start_task
    monkeypatch.setattr(folder_module, "start_task", hold)
    response = await site.stranger.post(
        "/folders/archive", params={"path": path(site.storage, "docs"), "format": "zip"}
    )
    assert response.status_code == 202, response.text
    await revoke(site, granted)
    secret = b"written after the reader lost access"
    replaced = await upload(
        site.owner, path(site.storage, "docs/a.txt"), secret, on_conflict="replace"
    )
    assert replaced["status"] == "done"
    monkeypatch.setattr(folder_module, "start_task", original)
    await original(*held[0])
    task = await wait_task(site.stranger, response.json()["id"])
    if task["status"] != "done":
        return
    archive = await site.stranger.get(f"/tasks/{task['id']}/archive")
    if archive.status_code != 200:
        return
    with zipfile.ZipFile(io.BytesIO(archive.content)) as built:
        contents = b"".join(built.read(name) for name in built.namelist())
    assert secret not in contents


async def test_i4_a_demoted_creator_no_longer_lists_live_link_state(
    site, make_user, login_as
):
    admin = await make_user("boss", "admin")
    storage = (await site.root.post("/storages", json={"name": "Team"})).json()
    created = await admin.post(
        "/shares", json={"path": path(storage), "can_upload": True}
    )
    assert created.status_code == 201, created.text
    link = created.json()
    response = await site.root.patch(f"/users/{admin.user_id}", json={"role": "user"})
    assert response.status_code == 200
    changed = await site.root.patch(
        f"/shares/{link['id']}", json={"label": "board minutes Q3"}
    )
    assert changed.status_code == 200, changed.text
    demoted = await login_as("boss", "boss-password")
    mine = (await demoted.get("/shares")).json()
    leaked = [item for item in mine if item["id"] == link["id"]]
    assert not leaked or leaked[0]["label"] != "board minutes Q3", leaked


async def test_queued_upload_rechecks_rights_before_writing(site, monkeypatch):
    granted = await grant(site, "docs", can_upload=True, can_delete=True)
    held = []

    async def hold(*args):
        held.append(args)

    original = upload_module.start_task
    monkeypatch.setattr(upload_module, "start_task", hold)
    response = await site.stranger.post(
        "/uploads",
        params={"path": path(site.storage, "docs/a.txt"), "on_conflict": "replace"},
        content=b"overwritten after revocation",
    )
    assert response.status_code == 202, response.text
    await revoke(site, granted)
    monkeypatch.setattr(upload_module, "start_task", original)
    await original(*held[0])
    task = await wait_task(site.stranger, response.json()["id"])
    assert task["status"] == "failed" and task["error"]["code"] == "forbidden"
    body = await site.owner.get(f"/files/{site.files['docs/a.txt']}/download")
    assert body.content == b"docs/a.txt" * 4
