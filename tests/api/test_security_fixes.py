import asyncio

import pytest
from httpx import ASGITransport, AsyncClient
from loguru import logger
from pydantic import SecretStr

import main
from src.application.services import StorageService, UserAuthService, UserService
from src.config import settings
from src.config.models import RateLimitRule
from src.infrastructure.database.session import session_factory
from tests.api.conftest import own_storage, path, upload


def code(response) -> str:
    return response.json()["error"]["code"]


@pytest.fixture
async def anonymous():
    client = AsyncClient(transport=ASGITransport(main.app), base_url="http://test/api")
    yield client
    await client.aclose()


async def ensure_root() -> None:
    runtime = main.app.state.runtime
    async with session_factory() as session:
        await UserService(
            session,
            UserAuthService(session, runtime),
            StorageService(session, runtime),
            runtime,
        ).ensure_root()


async def test_root_password_rotation_deletes_root_api_keys(client, monkeypatch):
    me = (await client.get("/users/me")).json()
    created = await client.post(f"/users/{me['id']}/api-keys", json={"name": "ci"})
    assert created.status_code == 201, created.text
    monkeypatch.setattr(settings.root, "PASSWORD", SecretStr("rotated-password-1"))
    await ensure_root()
    async with AsyncClient(
        transport=ASGITransport(main.app),
        base_url="http://test/api",
        headers={"X-API-Key": created.json()["key"]},
    ) as keyed:
        assert (await keyed.get("/storages")).status_code == 401


async def test_guessable_root_login_logs_a_warning(client):
    assert settings.root.LOGIN == "root"
    seen = []
    sink = logger.add(lambda message: seen.append(str(message)), level="WARNING")
    try:
        await ensure_root()
    finally:
        logger.remove(sink)
    assert any("ROOT_LOGIN is root" in line for line in seen)


async def test_parallel_wrong_passwords_all_count(client, make_user, anonymous):
    await make_user("victim")
    limit = settings.jwt.MAX_FAILED_LOGINS
    responses = await asyncio.gather(
        *(
            anonymous.post(
                "/auth/signin", json={"login": "victim", "password": f"wrong-{n}"}
            )
            for n in range(limit)
        )
    )
    assert sorted(response.status_code for response in responses)[-1] == 429
    right = await anonymous.post(
        "/auth/signin", json={"login": "victim", "password": "victim-password"}
    )
    assert right.status_code == 429 and code(right) == "account_locked"


async def test_telegram_writes_share_one_budget_except_root(
    client, make_user, monkeypatch
):
    monkeypatch.setattr(
        settings.rate_limit, "TELEGRAM_WRITE_USER", RateLimitRule(limit=2, window=600)
    )
    user = await make_user("writer")
    storage = await own_storage(user)
    file = (await upload(user, path(storage, "a.txt"), b"a"))["file"]
    url = f"/storages/{storage['id']}"
    assert (await user.patch(url, json={"description": "x"})).status_code == 200
    assert (await user.delete(f"/files/{file['uuid']}")).status_code == 200
    for response in (
        await user.patch(url, json={"description": "y"}),
        await user.delete(f"{url}/photo"),
        await user.delete("/folders", params={"path": path(storage, "a")}),
        await user.post(f"{url}/clear"),
    ):
        assert response.status_code == 429 and code(response) == "rate_limited"
        assert int(response.headers["Retry-After"]) >= 1
    for name in ("r1", "r2", "r3"):
        assert (await client.patch(url, json={"description": name})).status_code == 200


async def test_sharing_needs_the_can_share_flag(client, make_user, anonymous):
    user = await make_user("sharer")
    storage = await own_storage(user)
    target = {"path": path(storage)}
    assert (await user.get("/users/me")).json()["can_share"] is False
    response = await user.post("/shares", json=target)
    assert response.status_code == 403 and code(response) == "share_not_allowed"
    allowed = await client.patch(f"/users/{user.user_id}", json={"can_share": True})
    assert allowed.json()["can_share"] is True
    link = await user.post("/shares", json=target)
    assert link.status_code == 201, link.text
    listed = (await client.get("/users")).json()
    assert {item["login"]: item["can_share"] for item in listed}["sharer"] is True
    await client.patch(f"/users/{user.user_id}", json={"can_share": False})
    response = await user.patch(f"/shares/{link.json()['id']}", json={"label": "x"})
    assert response.status_code == 403 and code(response) == "share_not_allowed"
    opened = await anonymous.get(f"/public/shares/{link.json()['token']}")
    assert opened.status_code == 200
    assert (await user.delete(f"/shares/{link.json()['id']}")).status_code == 204


async def test_approval_can_grant_sharing(client, make_user, engine):
    from sqlalchemy import text

    user = await make_user("fresh")
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE users SET pending = true WHERE login = 'fresh'")
        )
        await connection.execute(text("DELETE FROM storages"))
    approved = await client.post(
        f"/users/{user.user_id}/approve", json={"can_share": True}
    )
    assert approved.status_code == 200 and approved.json()["can_share"] is True
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE users SET pending = true WHERE login = 'fresh'")
        )
        await connection.execute(text("DELETE FROM storages"))
    approved = await client.post(f"/users/{user.user_id}/approve")
    assert approved.status_code == 200 and approved.json()["can_share"] is False


async def test_short_share_passwords_are_rejected(client, storage):
    response = await client.post(
        "/shares", json={"path": path(storage), "password": "1234567"}
    )
    assert response.status_code == 422


async def test_public_streams_are_capped_per_link(
    client, storage, anonymous, monkeypatch
):
    file = (await upload(client, path(storage, "a.txt"), b"hello", encrypt="false"))[
        "file"
    ]
    link = (await client.post("/shares", json={"path": path(storage)})).json()
    url = f"/public/shares/{link['token']}/files/{file['uuid']}/download"
    monkeypatch.setattr(settings.rate_limit, "SHARE_LINK_STREAMS", 1)
    for _ in range(3):
        response = await anonymous.get(url)
        assert response.status_code == 200 and response.content == b"hello"
    monkeypatch.setattr(settings.rate_limit, "SHARE_LINK_STREAMS", 0)
    response = await anonymous.get(url)
    assert response.status_code == 429 and code(response) == "rate_limited"
    thumb = await anonymous.get(
        f"/public/shares/{link['token']}/files/{file['uuid']}/thumb"
    )
    assert thumb.status_code == 404 and code(thumb) == "thumbnail_not_found"


async def test_public_uploads_count_against_the_send_quota_even_for_root(
    client, storage, anonymous, monkeypatch
):
    monkeypatch.setattr(
        settings.rate_limit,
        "TELEGRAM_SEND_MINUTE_USER",
        RateLimitRule(limit=1, window=60),
    )
    link = (
        await client.post(
            "/shares",
            json={"path": path(storage), "can_read": False, "can_upload": True},
        )
    ).json()
    url = f"/public/shares/{link['token']}/uploads"
    first = await anonymous.post(url, params={"name": "a.txt"}, content=b"a")
    assert first.status_code == 202, first.text
    second = await anonymous.post(url, params={"name": "b.txt"}, content=b"b")
    assert second.status_code == 202, second.text
    for name in ("c.txt", "d.txt"):
        assert (await upload(client, path(storage, name), b"x"))["status"] == "done"
    store = main.app.state.runtime.store
    parked = []
    for _ in range(600):
        users = await store.send_users()
        parked = await store.send_parked(users[0]) if users else []
        if parked:
            break
        await asyncio.sleep(0.05)
    assert len(parked) == 1
    task = (await client.get(f"/tasks/{parked[0]}")).json()
    assert task["waiting"]["code"] == "send_quota"
    cancelled = await client.post(f"/tasks/{parked[0]}/cancel")
    assert cancelled.json()["status"] == "cancelled"
