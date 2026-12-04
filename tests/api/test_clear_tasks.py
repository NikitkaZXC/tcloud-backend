from pathlib import Path
from uuid import uuid4, uuid7

import main
from tests.api.conftest import build_archive, path, upload
from tests.factories import make_image


def store():
    return main.app.state.runtime.store


async def put_task(user_id, status: str, batch_id=None) -> str:
    task_id = str(uuid7())
    await store().create(
        {
            "id": task_id,
            "user_id": str(user_id),
            "status": status,
            "stage": "downloading",
            "priority": "normal",
            "bytes_done": 0,
            "path": f"tcloud/{uuid4()}/x.bin",
            "params": {"source": "url"},
            "batch_id": batch_id,
        }
    )
    return task_id


async def me(client) -> str:
    return (await client.get("/users/me")).json()["id"]


async def exists(task_id: str) -> bool:
    return await store().get(task_id) is not None


async def test_clear_own_finished_tasks_by_status(client):
    user = await me(client)
    batch = str(uuid4())
    failed = await put_task(user, "failed", batch)
    cancelled = await put_task(user, "cancelled", batch)
    done = await put_task(user, "done")
    queued = await put_task(user, "queued", batch)
    running = await put_task(user, "running")
    response = await client.delete("/tasks", params={"status": ["failed", "cancelled"]})
    assert response.status_code == 200, response.text
    assert response.json() == {"deleted": 2}
    assert not await exists(failed) and not await exists(cancelled)
    assert await exists(done) and await exists(queued) and await exists(running)
    assert set(await store().user_task_ids(user)) == {done, queued, running}
    assert await store().batch(batch) == [queued]
    listed = await client.get("/tasks", params={"batch_id": batch})
    assert [item["id"] for item in listed.json()["items"]] == [queued]


async def test_clear_never_removes_unfinished(client):
    user = await me(client)
    queued = await put_task(user, "queued")
    running = await put_task(user, "running")
    response = await client.delete(
        "/tasks", params={"status": ["failed", "cancelled", "done"]}
    )
    assert response.json() == {"deleted": 0}
    assert await exists(queued) and await exists(running)


async def test_clear_skips_task_that_changed_state(client):
    user = await me(client)
    task_id = await put_task(user, "failed")
    task = await store().get(task_id, ("user_id", "status", "batch_id"))
    await store().update(task_id, status="queued")
    assert not await store().drop_finished(task, ["failed"])
    assert await exists(task_id)


async def test_clear_touches_only_own_tasks(client, make_user):
    other = await make_user("clear-other")
    theirs = await put_task(other.user_id, "failed")
    mine = await put_task(await me(client), "failed")
    response = await other.delete("/tasks", params={"status": "failed"})
    assert response.json() == {"deleted": 1}
    assert not await exists(theirs) and await exists(mine)


async def test_root_clears_all_users(client, make_user):
    other = await make_user("clear-all")
    theirs = await put_task(other.user_id, "done")
    mine = await put_task(await me(client), "done")
    kept = await put_task(other.user_id, "running")
    response = await client.delete(
        "/tasks", params={"status": "done", "all_users": "true"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["deleted"] >= 2
    assert not await exists(theirs) and not await exists(mine)
    assert await exists(kept)


async def test_all_users_is_root_only(client, make_user):
    for role in ("user", "admin"):
        other = await make_user(f"clear-{role}", role)
        theirs = await put_task(await me(client), "failed")
        response = await other.delete(
            "/tasks", params={"status": "failed", "all_users": "true"}
        )
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "forbidden"
        assert await exists(theirs)


async def test_clear_rejects_bad_status(client):
    for params in ({}, {"status": "queued"}, {"status": ["done", "running"]}):
        response = await client.delete("/tasks", params=params)
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == "validation_error"


async def test_clear_done_archive_removes_file(client, storage):
    await upload(client, path(storage, "a/1.jpg"), make_image())
    task, _ = await build_archive(client, path(storage, "a"))
    assert task["status"] == "done"
    raw = await store().get(task["id"])
    archive = raw["archive"]["path"]
    assert Path(archive).is_file()
    usage = await store()._redis.hget(
        store()._key("disk", "usage"), f"archive:{task['id']}"
    )
    assert usage
    response = await client.delete("/tasks", params={"status": "done"})
    assert response.json()["deleted"] >= 1
    assert not Path(archive).exists()
    assert archive not in await store().archives()
    assert not await store()._redis.hget(
        store()._key("disk", "usage"), f"archive:{task['id']}"
    )
    assert (await client.get(f"/tasks/{task['id']}")).status_code == 404
