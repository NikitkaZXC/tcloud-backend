import asyncio
import itertools

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

import main
from src.application.services import user_auth
from src.config import settings
from src.infrastructure.security import new_challenge, solved
from tests.api.conftest import sign_in


def code(response) -> str:
    return response.json()["error"]["code"]


def solve(challenge: str) -> str:
    bits = int(challenge.split(".")[2])
    return next(
        str(index) for index in itertools.count() if solved(challenge, str(index), bits)
    )


@pytest.fixture
async def anonymous(client):
    other = AsyncClient(transport=ASGITransport(main.app), base_url="http://test/api")
    yield other
    await other.aclose()


async def register(
    client: AsyncClient, login: str, password: str | None = None, **extra
):
    challenge = (await client.get("/auth/register/challenge")).json()["challenge"]
    return await client.post(
        "/auth/register",
        json={
            "login": login,
            "password": password or f"{login}-password",
            "challenge": challenge,
            "solution": solve(challenge),
            **extra,
        },
    )


async def user_id(client: AsyncClient, login: str) -> str:
    users = (await client.get("/users")).json()
    return next(user["id"] for user in users if user["login"] == login)


async def test_register_waits_for_approval(client, anonymous, make_user):
    response = await register(anonymous, "Newbie")
    assert response.status_code == 202 and response.json() == {"status": "pending"}
    wrong = await anonymous.post(
        "/auth/signin", json={"login": "newbie", "password": "wrong-password"}
    )
    assert wrong.status_code == 401 and code(wrong) == "invalid_credentials"
    right = await anonymous.post(
        "/auth/signin", json={"login": "newbie", "password": "Newbie-password"}
    )
    assert right.status_code == 403 and code(right) == "user_pending"
    assert "set-cookie" not in right.headers
    pending = (await client.get("/users", params={"pending": "true"})).json()
    assert [user["login"] for user in pending] == ["Newbie"]
    assert pending[0]["pending"] is True and pending[0]["role"] == "user"
    approved = (await client.get("/users", params={"pending": "false"})).json()
    assert "Newbie" not in {user["login"] for user in approved}
    new_id = pending[0]["id"]
    user = await make_user("plain")
    assert (await user.post(f"/users/{new_id}/approve")).status_code == 403
    admin = await make_user("approver", "admin")
    response = await admin.post(f"/users/{new_id}/approve")
    assert response.status_code == 200 and response.json()["pending"] is False
    again = await admin.post(f"/users/{new_id}/approve")
    assert again.status_code == 409 and code(again) == "user_not_pending"
    missing = await admin.post("/users/0190a000-0000-7000-8000-000000000000/approve")
    assert missing.status_code == 404
    await sign_in(anonymous, "NEWBIE", "Newbie-password")
    me = (await anonymous.get("/users/me")).json()
    assert me["login"] == "Newbie" and me["role"] == "user" and me["grants"] == []


async def test_register_rejects_extra_fields_and_missing_pow(anonymous, client):
    for extra in ({"role": "admin"}, {"pending": False}, {"blocked": False}):
        response = await register(anonymous, "sneaky", **extra)
        assert response.status_code == 422
    response = await anonymous.post(
        "/auth/register", json={"login": "nopow", "password": "nopow-password"}
    )
    assert response.status_code == 422
    response = await register(anonymous, "shorty", "short")
    assert response.status_code == 422
    assert (await client.get("/users", params={"pending": "true"})).json() == []


async def test_logins_are_case_insensitive(anonymous, client):
    assert (await register(anonymous, "Taken")).status_code == 202
    for login in ("taken", "TAKEN", "Root", "root"):
        response = await register(anonymous, login)
        assert response.status_code == 409 and code(response) == "login_taken"
    response = await client.post(
        "/users", json={"login": "tAKEN", "password": "x-password"}
    )
    assert response.status_code == 409 and code(response) == "user_exists"
    await sign_in(anonymous, "ROOT", "root-password")


async def test_rejecting_frees_the_login(anonymous, client):
    assert (await register(anonymous, "rejected")).status_code == 202
    target = await user_id(client, "rejected")
    assert (await client.delete(f"/users/{target}")).status_code == 204
    assert (await register(anonymous, "Rejected")).status_code == 202


async def test_proof_of_work_is_checked(anonymous, client, monkeypatch):
    challenge = (await anonymous.get("/auth/register/challenge")).json()
    assert challenge["difficulty"] == settings.app.REGISTER_POW_BITS
    body = {"login": "worker", "password": "worker-password"}

    async def post(value: str, solution: str):
        return await anonymous.post(
            "/auth/register", json={**body, "challenge": value, "solution": solution}
        )

    value = challenge["challenge"]
    nonce, expires_at, bits, signature = value.split(".")
    wrong = next(
        str(index)
        for index in itertools.count()
        if not solved(value, str(index), int(bits))
    )
    response = await post(value, wrong)
    assert response.status_code == 400 and code(response) == "pow_invalid"
    for tampered in (
        f"{nonce}.{expires_at}.1.{signature}",
        f"{nonce}.{int(expires_at) + 600}.{bits}.{signature}",
        f"{'0' * 32}.{expires_at}.{bits}.{signature}",
        f"{nonce}.{expires_at}.{bits}.{'0' * 64}",
        "garbage",
        "a.b.c.d",
    ):
        response = await post(
            tampered,
            (
                solve(tampered)
                if tampered.count(".") == 3 and tampered.split(".")[2].isdigit()
                else "1"
            ),
        )
        assert response.status_code == 400 and code(response) == "pow_invalid"
    easy, _ = new_challenge(settings.app.REGISTER_POW_BITS - 1, 300)
    response = await post(easy, solve(easy))
    assert response.status_code == 400 and code(response) == "pow_invalid"
    expired, _ = new_challenge(settings.app.REGISTER_POW_BITS, -1)
    response = await post(expired, solve(expired))
    assert response.status_code == 400 and code(response) == "pow_expired"
    response = await post(value, solve(value))
    assert response.status_code == 202
    response = await anonymous.post(
        "/auth/register",
        json={
            "login": "worker2",
            "password": "worker-password",
            "challenge": value,
            "solution": solve(value),
        },
    )
    assert response.status_code == 409 and code(response) == "pow_reused"


async def test_pow_without_redis_still_registers(anonymous, client, monkeypatch):
    async def down(*args, **kwargs):
        raise ConnectionError("redis is down")

    limits = main.app.state.runtime.rate_limits
    challenge = (await anonymous.get("/auth/register/challenge")).json()["challenge"]
    monkeypatch.setattr(limits, "claim_once", down)
    monkeypatch.setattr(limits, "hit", down)
    for login in ("offline1", "offline2"):
        response = await anonymous.post(
            "/auth/register",
            json={
                "login": login,
                "password": "offline-password",
                "challenge": challenge,
                "solution": solve(challenge),
            },
        )
        assert response.status_code == 202
    monkeypatch.setattr(settings.app, "MAX_PENDING_USERS", 2)
    response = await anonymous.post(
        "/auth/register",
        json={
            "login": "offline3",
            "password": "offline-password",
            "challenge": challenge,
            "solution": solve(challenge),
        },
    )
    assert response.status_code == 503 and code(response) == "registration_closed"


async def test_pending_cap(anonymous, client, monkeypatch):
    monkeypatch.setattr(settings.app, "MAX_PENDING_USERS", 1)
    assert (await register(anonymous, "first")).status_code == 202
    response = await register(anonymous, "second")
    assert response.status_code == 503 and code(response) == "registration_closed"
    await client.post(f"/users/{await user_id(client, 'first')}/approve")
    assert (await register(anonymous, "second")).status_code == 202


async def test_register_is_rate_limited_by_ip(anonymous, client, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.REGISTER_IP, "limit", 2)
    response = await anonymous.post(
        "/auth/register",
        json={
            "login": "ratey",
            "password": "ratey-password",
            "challenge": "x.1.4.y",
            "solution": "1",
        },
    )
    assert response.status_code == 400
    for index in range(2):
        assert (await register(anonymous, f"ratey{index}")).status_code == 202
    response = await register(anonymous, "ratey9")
    assert response.status_code == 429 and code(response) == "rate_limited"


async def test_taken_answers_are_capped_system_wide(anonymous, client, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.REGISTER_TAKEN, "limit", 2)
    for _ in range(2):
        response = await register(anonymous, "root")
        assert response.status_code == 409 and code(response) == "login_taken"
    for login in ("root", "fresh-login"):
        response = await register(anonymous, login)
        assert (
            response.status_code == 429 and code(response) == "registration_throttled"
        )
        assert 0 < int(response.headers["retry-after"]) <= 3600
    assert (await client.get("/users", params={"pending": "true"})).json() == []


async def test_concurrent_registrations_of_one_login(anonymous, client, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.REGISTER_IP, "limit", 100)
    responses = await asyncio.gather(
        *(register(anonymous, login) for login in ("Racer", "racer", "RACER", "rAcEr"))
    )
    assert sorted(response.status_code for response in responses) == [
        202,
        409,
        409,
        409,
    ]


async def test_pending_flag_blocks_tokens_and_keys(
    client, make_user, engine, anonymous
):
    user = await make_user("demoted")
    key = (
        await client.post(f"/users/{user.user_id}/api-keys", json={"name": "k"})
    ).json()["key"]
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE users SET pending = true WHERE login = 'demoted'")
        )
    response = await user.get("/users/me")
    assert response.status_code == 403 and code(response) == "user_pending"
    response = await anonymous.get("/users/me", headers={"X-API-Key": key})
    assert response.status_code == 403 and code(response) == "user_pending"
    response = await user.post("/auth/refresh")
    assert response.status_code == 403 and code(response) == "user_pending"
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE users SET pending = false WHERE login = 'demoted'")
        )
    assert (await user.post("/auth/refresh")).status_code == 401


@pytest.mark.parametrize("known", [True, False])
async def test_lockout_does_not_reveal_logins(anonymous, make_user, monkeypatch, known):
    if known:
        await make_user("victim")
    checks = []
    original = user_auth.verify_password

    async def counted(password, password_hash):
        checks.append(password_hash)
        return await original(password, password_hash)

    monkeypatch.setattr(user_auth, "verify_password", counted)
    statuses = []
    for _ in range(settings.jwt.MAX_FAILED_LOGINS + 1):
        response = await anonymous.post(
            "/auth/signin", json={"login": "victim", "password": "wrong-password"}
        )
        statuses.append((response.status_code, code(response)))
    assert (
        statuses
        == [(401, "invalid_credentials")] * (settings.jwt.MAX_FAILED_LOGINS - 1)
        + [(429, "account_locked")] * 2
    )
    assert len(checks) == settings.jwt.MAX_FAILED_LOGINS + 1
    assert response.json()["error"]["retry_after"] > 0
