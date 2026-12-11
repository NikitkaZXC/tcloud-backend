import main
from src.application.services import pipeline, quota
from tests.api.conftest import path, wait_task

GiB = 1024**3


def code(response) -> str:
    return response.json()["error"]["code"]


async def sends(user, scope: str = "telegram_send_minute") -> int:
    count, _ = await main.app.state.runtime.rate_limits.hit(
        f"{scope}:user:{user.user_id}", 10_000, 86400, False
    )
    return count - 1


async def test_dashboard_for_admins_controls_for_root(client, make_user):
    admin = await make_user("boss", "admin")
    user = await make_user("plain")
    status = (await admin.get("/telegram/guard")).json()
    assert set(status) == {
        "stats",
        "actions",
        "breaker",
        "restricted",
        "floods",
        "config",
    }
    assert set(status["stats"]["windows"]) == {"1", "30", "60"}
    assert status["stats"]["windows"]["60"]["actions"]["send"]["limit"] == 1200
    assert set(status["stats"]["windows"]["1"]["origins"]) >= {"api", "webdav"}
    assert len(status["stats"]["series"]["read"]) == 60
    assert status["actions"]["send"]["limit"] == 20
    assert status["actions"]["create"]["limit"] == 10
    assert status["actions"]["download"]["active"] == 0
    assert status["breaker"]["open"] is False and status["floods"] == []
    assert code(await user.get("/telegram/guard")) == "forbidden"
    assert (await user.get("/telegram/guard")).status_code == 403
    assert code(await admin.post("/telegram/guard/resume")) == "forbidden"
    assert (await admin.patch("/telegram/guard/config", json={})).status_code == 403
    await main.app.state.runtime.guard.flood("read", 400)
    status = (await client.get("/telegram/guard")).json()
    assert status["breaker"]["open"] and status["floods"][0]["seconds"] == 400
    assert status["actions"]["read"]["paused_until"]
    resumed = (await client.post("/telegram/guard/resume")).json()
    assert resumed["breaker"]["open"] is False
    assert resumed["actions"]["read"]["paused_until"]


async def test_root_changes_limits_for_every_process(client):
    response = await client.patch(
        "/telegram/guard/config", json={"send_per_minute": 5, "daily_upload_gb": 1}
    )
    assert response.status_code == 200
    assert response.json()["config"]["send_per_minute"] == 5
    assert response.json()["actions"]["send"]["limit"] == 5
    bad = await client.patch("/telegram/guard/config", json={"send_per_minute": 0})
    assert bad.status_code == 422 and code(bad) == "invalid_guard_config"
    unknown = await client.patch("/telegram/guard/config", json={"nope": 1})
    assert unknown.status_code == 422


async def test_daily_upload_volume_limit(client, storage, make_user):
    await client.patch(
        "/telegram/guard/config", json={"daily_upload_gb": 2000 / GiB + 1e-12}
    )
    user = await make_user(
        "heavy", "user", {"path": path(storage, "in"), "can_upload": True}
    )
    params = {"path": path(storage, "in/a.bin"), "encrypt": "false"}
    first = await user.post("/uploads", params=params, content=b"x" * 1500)
    assert first.status_code == 202, first.text
    await wait_task(user, first.json()["id"])
    params["path"] = path(storage, "in/b.bin")
    second = await user.post("/uploads", params=params, content=b"x" * 1500)
    assert second.status_code == 429 and code(second) == "daily_upload_limit"
    assert 0 < int(second.headers["retry-after"]) <= 86400
    assert second.json()["error"]["used"] == 1500
    session = await user.post(
        "/uploads/sessions", params={"path": path(storage, "in/c.bin"), "size": 600}
    )
    assert code(session) == "daily_upload_limit"
    small = await user.post(
        "/uploads", params={**params, "path": path(storage, "in/d.bin")}, content=b"y"
    )
    assert small.status_code == 202
    admin = await make_user("exempt", "admin")
    for name in ("e.bin", "f.bin"):
        response = await admin.post(
            "/uploads",
            params={"path": path(storage, name), "encrypt": "false"},
            content=b"z" * 1500,
        )
        assert response.status_code == 202
    limits = (await client.get("/telegram/guard")).json()["stats"]["windows"]["1"][
        "limits"
    ]
    assert limits["items"]["daily_upload"]["count"] == 2
    assert limits["users"][0]["login"] == "heavy"
    assert limits["users"][0]["limits"] == {"daily_upload": 2}
    stats = (await client.get("/telegram/guard")).json()["stats"]
    assert stats["limits_recent"]["daily_upload"] == 2


async def test_send_quota_counts_estimated_parts(
    client, storage, make_user, monkeypatch
):
    monkeypatch.setattr(quota, "file_limit", lambda premium: 1000)
    monkeypatch.setattr(pipeline, "file_limit", lambda premium: 1000)
    user = await make_user(
        "parted", "user", {"path": path(storage, "in"), "can_upload": True}
    )
    response = await user.post(
        "/uploads",
        params={"path": path(storage, "in/a.bin"), "encrypt": "false"},
        content=b"x" * 2500,
    )
    assert response.status_code == 202
    assert (await wait_task(user, response.json()["id"]))["status"] == "done"
    assert await sends(user) == 3
    assert await sends(user, "telegram_send_day") == 3


async def test_worker_counts_parts_the_estimate_missed(
    client, storage, make_user, monkeypatch
):
    monkeypatch.setattr(pipeline, "file_limit", lambda premium: 1000)
    user = await make_user(
        "split", "user", {"path": path(storage, "in"), "can_upload": True}
    )
    response = await user.post(
        "/uploads",
        params={"path": path(storage, "in/a.bin"), "encrypt": "false"},
        content=b"x" * 2500,
    )
    assert (await wait_task(user, response.json()["id"]))["status"] == "done"
    assert await sends(user) == 3
