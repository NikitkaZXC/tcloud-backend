import asyncio
import io
import time
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import text

import main
from src.application.services import pipeline
from src.config import settings
from tests.api.conftest import path, wait_task
from tests.api.test_shares import anonymous, code, public, share, world

__all__ = ["anonymous", "world"]


def names(response) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        return sorted(archive.namelist())


async def start(client, token: str, **body):
    return await client.post(public(token, "/archives"), json={"format": "zip", **body})


async def finish(client, token: str, task_id: str, timeout: float = 30) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response = await client.get(public(token, f"/archives/{task_id}"))
        assert response.status_code == 200, response.text
        if response.json()["status"] in ("done", "failed", "cancelled"):
            return response.json()
        await asyncio.sleep(0.02)
    raise AssertionError(f"archive {task_id} did not finish")


async def built(client, token: str, **body) -> tuple[dict, object]:
    response = await start(client, token, **body)
    assert response.status_code == 202, response.text
    task = await finish(client, token, response.json()["id"])
    assert task["status"] == "done", task
    return task, await client.get(public(token, f"/archives/{task['id']}/download"))


async def test_folder_link_archives_its_whole_subtree(world):
    token = (await share(world.owner, path=path(world.storage, "docs")))["token"]
    task, response = await built(world.anonymous, token)
    assert set(task) == {
        "id",
        "status",
        "stage",
        "progress",
        "queue_position",
        "error",
        "archive",
        "created_at",
        "updated_at",
    }
    assert task["archive"]["name"] == "docs.zip" and task["archive"]["files"] == 2
    assert "path" not in task["archive"]
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert names(response) == ["docs/a.txt", "docs/sub/b.txt"]
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.read("docs/sub/b.txt") == b"docs/sub/b.txt" * 3
    _, response = await built(world.anonymous, token, folders=["sub"])
    assert names(response) == ["sub/b.txt"]
    _, response = await built(
        world.anonymous,
        token,
        folders=["sub"],
        files=[world.files["docs/a.txt"]],
    )
    assert names(response) == ["a.txt", "sub/b.txt"]
    owned = await world.owner.get(f"/tasks/{task['id']}")
    assert owned.status_code == 200 and owned.json()["user_id"] == world.owner.user_id


async def test_storage_link_archives_everything_without_leaking_ids(world):
    token = (await share(world.owner, path=path(world.storage)))["token"]
    task, response = await built(world.anonymous, token)
    assert task["archive"]["name"] == "shared.zip"
    assert world.storage["id"] not in response.headers["content-disposition"]
    assert names(response) == [
        "docs/a.txt",
        "docs/sub/b.txt",
        "secret/c.txt",
        "top.txt",
    ]


@pytest.mark.parametrize(
    "body",
    [
        {"folders": [".."]},
        {"folders": ["../secret"]},
        {"folders": ["sub/../.."]},
        {"folders": ["/secret"]},
        {"folders": ["sub/"]},
        {"folders": ["a\\b"]},
    ],
)
async def test_archive_paths_cannot_leave_the_link(world, body):
    token = (await share(world.owner, path=path(world.storage, "docs")))["token"]
    response = await start(world.anonymous, token, **body)
    assert response.status_code == 422 and code(response) == "invalid_path"


async def test_archive_selection_stays_inside_the_link(world):
    token = (await share(world.owner, path=path(world.storage, "docs")))["token"]
    for name in ("secret/c.txt", "top.txt"):
        response = await start(world.anonymous, token, files=[world.files[name]])
        assert response.status_code == 404 and code(response) == "file_not_found"
    response = await start(world.anonymous, token, folders=["missing"])
    assert response.status_code == 404 and code(response) == "folder_not_found"
    assert world.storage["id"] not in response.text
    response = await world.anonymous.post(
        public(token, "/archives"), json={"folders": [], "path": "x"}
    )
    assert response.status_code == 422


async def test_modes_that_cannot_archive(world):
    upload_only = await share(
        world.owner, path=path(world.storage, "docs"), can_read=False, can_upload=True
    )
    response = await start(world.anonymous, upload_only["token"])
    assert response.status_code == 403 and code(response) == "share_forbidden"
    file_link = await share(world.owner, file_id=world.files["top.txt"])
    response = await start(world.anonymous, file_link["token"])
    assert response.status_code == 403 and code(response) == "share_forbidden"
    response = await start(world.anonymous, "nope")
    assert response.status_code == 404 and code(response) == "share_not_found"


async def test_archive_is_bound_to_its_link(world):
    first = await share(world.owner, path=path(world.storage, "docs"))
    second = await share(world.owner, path=path(world.storage, "docs"))
    task, _ = await built(world.anonymous, first["token"])
    for suffix in ("", "/download"):
        response = await world.anonymous.get(
            public(second["token"], f"/archives/{task['id']}{suffix}")
        )
        assert response.status_code == 404 and code(response) == "task_not_found"
    own = await world.owner.post(
        "/folders/archive", params={"path": path(world.storage, "docs")}
    )
    assert own.status_code == 202
    await wait_task(world.owner, own.json()["id"])
    for suffix in ("", "/download"):
        response = await world.anonymous.get(
            public(first["token"], f"/archives/{own.json()['id']}{suffix}")
        )
        assert response.status_code == 404, suffix
    for actor in (world.reader, world.other):
        response = await actor.get(f"/tasks/{task['id']}/archive")
        assert response.status_code == 404


async def test_password_link_needs_the_unlock_cookie_for_archives(world, anonymous):
    link = await share(
        world.owner, path=path(world.storage, "docs"), password="secret-pass"
    )
    token = link["token"]
    response = await start(anonymous, token)
    assert response.status_code == 401 and code(response) == "share_password_required"
    unlocked = await anonymous.post(
        public(token, "/unlock"), json={"password": "secret-pass"}
    )
    assert unlocked.status_code == 204
    cookie = unlocked.cookies["share_unlock"]
    response = await anonymous.post(
        public(token, "/archives"),
        json={},
        headers={"cookie": f"share_unlock={cookie}"},
    )
    assert response.status_code == 202, response.text
    task_id = response.json()["id"]
    headers = {"cookie": f"share_unlock={cookie}"}
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        state = await anonymous.get(
            public(token, f"/archives/{task_id}"), headers=headers
        )
        if state.json()["status"] == "done":
            break
        await asyncio.sleep(0.02)
    for suffix in ("", "/download"):
        response = await anonymous.get(
            public(token, f"/archives/{task_id}{suffix}"),
            headers={"cookie": "share_unlock=1.x"},
        )
        assert response.status_code == 401, suffix
    response = await anonymous.get(
        public(token, f"/archives/{task_id}/download"), headers=headers
    )
    assert response.status_code == 200 and names(response) == [
        "docs/a.txt",
        "docs/sub/b.txt",
    ]


async def test_one_archive_per_link_at_a_time(world, telegram):
    first = await share(world.owner, path=path(world.storage, "docs"))
    second = await share(world.owner, path=path(world.storage, "docs"))
    telegram.delay = 0.3
    running = await start(world.anonymous, first["token"])
    assert running.status_code == 202
    again = await start(world.anonymous, first["token"])
    assert again.status_code == 409 and code(again) == "archive_in_progress"
    other = await start(world.anonymous, second["token"])
    assert other.status_code == 202
    own = await world.owner.post(
        "/folders/archive", params={"path": path(world.storage, "docs")}
    )
    assert own.status_code == 202
    telegram.delay = 0
    for token, task in ((first["token"], running), (second["token"], other)):
        await finish(world.anonymous, token, task.json()["id"])
    await wait_task(world.owner, own.json()["id"])
    assert (await start(world.anonymous, first["token"])).status_code == 202


async def test_archive_requests_are_rate_limited_per_ip(world, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.SHARE_ARCHIVE_IP, "limit", 1)
    token = (await share(world.owner, path=path(world.storage, "docs")))["token"]
    await built(world.anonymous, token)
    response = await start(world.anonymous, token)
    assert response.status_code == 429 and code(response) == "rate_limited"


async def test_archive_download_takes_a_stream_slot(world):
    link = await share(world.owner, path=path(world.storage, "docs"))
    task, _ = await built(world.anonymous, link["token"])
    store = main.app.state.runtime.store
    members = [
        await store.take_slot(
            "share_streams", link["id"], settings.rate_limit.SHARE_LINK_STREAMS
        )
        for _ in range(settings.rate_limit.SHARE_LINK_STREAMS)
    ]
    url = public(link["token"], f"/archives/{task['id']}/download")
    response = await world.anonymous.get(url)
    assert response.status_code == 429 and code(response) == "rate_limited"
    for member in members:
        await store.drop_slot("share_streams", link["id"], member)
    assert (await world.anonymous.get(url)).status_code == 200
    assert await store._redis.zcard(store._key("share_streams", link["id"])) == 0


async def test_revoking_a_link_cancels_and_removes_its_archives(world, telegram):
    link = await share(world.owner, path=path(world.storage, "docs"))
    done, _ = await built(world.anonymous, link["token"])
    archive = (await main.app.state.runtime.store.get(done["id"]))["archive"]["path"]
    telegram.delay = 0.5
    running = await start(world.anonymous, link["token"])
    assert running.status_code == 202
    assert (await world.owner.delete(f"/shares/{link['id']}")).status_code == 204
    telegram.delay = 0
    task = await wait_task(world.owner, running.json()["id"])
    assert task["status"] == "cancelled"
    for task_id in (done["id"], running.json()["id"]):
        response = await world.anonymous.get(
            public(link["token"], f"/archives/{task_id}/download")
        )
        assert response.status_code == 404 and code(response) == "share_not_found"
    assert not Path(archive).exists()
    response = await world.owner.get(f"/tasks/{done['id']}/archive")
    assert code(response) == "archive_expired"


async def test_closing_a_folder_cancels_archives_of_links_below(world, telegram):
    link = await share(world.owner, path=path(world.storage, "docs/sub"))
    telegram.delay = 0.5
    running = await start(world.anonymous, link["token"])
    assert running.status_code == 202
    closed = await world.owner.post(
        "/shares/close", json={"path": path(world.storage, "docs")}
    )
    assert closed.status_code == 200 and closed.json()["links"] == 1
    telegram.delay = 0
    task = await wait_task(world.owner, running.json()["id"])
    assert task["status"] == "cancelled"


async def test_an_expiring_link_stops_its_archive(world, telegram, engine, monkeypatch):
    monkeypatch.setattr(pipeline, "LINK_CHECK", 0)
    link = await share(world.owner, path=path(world.storage))
    telegram.delay = 0.3
    running = await start(world.anonymous, link["token"])
    assert running.status_code == 202
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "UPDATE share_links SET expires_at = now() - interval '1 second' "
                "WHERE id = :id"
            ),
            {"id": link["id"]},
        )
    telegram.delay = 0
    task = await wait_task(world.owner, running.json()["id"])
    assert task["status"] == "cancelled"
    response = await world.anonymous.get(
        public(link["token"], f"/archives/{running.json()['id']}")
    )
    assert response.status_code == 404 and code(response) == "share_not_found"


async def test_link_archives_skip_trashed_files_and_die_with_a_trashed_folder(world):
    token = (await share(world.owner, path=path(world.storage, "docs")))["token"]
    gone = await world.owner.delete(f"/files/{world.files['docs/a.txt']}")
    assert gone.status_code == 200 and gone.json()["trash_id"]
    _, response = await built(world.anonymous, token)
    assert names(response) == ["docs/sub/b.txt"]
    response = await world.owner.delete(
        "/folders", params={"path": path(world.storage, "docs")}
    )
    assert response.status_code == 200, response.text
    assert (await start(world.anonymous, token)).status_code == 404
