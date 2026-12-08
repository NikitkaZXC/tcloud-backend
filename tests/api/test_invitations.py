from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from src.config import settings
from tests.api.conftest import path, upload


def code(response) -> str:
    return response.json()["error"]["code"]


@pytest.fixture
async def site(client, make_user):
    owner = await make_user("owner")
    guest = await make_user("guest")
    storage = (await owner.post("/storages", json={"name": "Home"})).json()
    task = await upload(owner, path(storage, "docs/a.txt"), b"hello")
    assert task["status"] == "done", task
    return SimpleNamespace(
        root=client,
        owner=owner,
        guest=guest,
        storage=storage,
        file=task["file"]["uuid"],
        url=f"/storages/{storage['id']}/grants",
    )


async def offer(site, login: str, rest: str = "docs", **rights):
    return await site.owner.put(
        site.url,
        json={"login": login, "path": path(site.storage, rest), **rights},
    )


def shape(response) -> dict:
    body = response.json()
    return {
        key: value
        for key, value in body.items()
        if key not in ("id", "login", "expires_at")
    }


async def test_existing_and_unknown_logins_get_the_same_answer(site, client, make_user):
    blocked = await make_user("blocked")
    await client.patch(f"/users/{blocked.user_id}", json={"blocked": True})
    answers = [
        await offer(site, login) for login in ("guest", "nobody", "blocked", "root")
    ]
    assert {response.status_code for response in answers} == {202}
    assert all(shape(response) == shape(answers[0]) for response in answers)
    assert set(answers[0].json()) == set(answers[1].json())
    assert "user_id" not in answers[0].json()
    assert answers[0].json()["status"] == "invited"
    listed = (
        await site.owner.get(f"/storages/{site.storage['id']}/invitations")
    ).json()
    assert sorted(item["login"] for item in listed) == [
        "blocked",
        "guest",
        "nobody",
        "root",
    ]
    access = (await site.owner.get(f"/storages/{site.storage['id']}/access")).json()
    invited = [entry for entry in access if entry["kind"] == "invitation"]
    assert sorted(entry["invitation"]["login"] for entry in invited) == [
        "blocked",
        "guest",
        "nobody",
        "root",
    ]
    assert {entry["relation"] for entry in invited} == {"inside"}
    assert all(entry["user"] is None for entry in invited)
    assert (await site.owner.get(site.url)).json() == []


async def test_accept_turns_the_invitation_into_a_grant(site):
    response = await offer(site, "GUEST", can_upload=True)
    assert response.json()["login"] == "guest"
    assert (await site.guest.get(f"/files/{site.file}")).status_code in (403, 404)
    mine = (await site.guest.get("/invitations")).json()
    assert [item["id"] for item in mine] == [response.json()["id"]]
    assert mine[0]["inviter_login"] == "owner" and mine[0]["folder"] == "docs"
    accepted = await site.guest.post(f"/invitations/{mine[0]['id']}/accept")
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["folder"] == "docs" and accepted.json()["can_upload"]
    assert (await site.guest.get(f"/files/{site.file}")).status_code == 200
    assert (await site.guest.get("/invitations")).json() == []
    grants = (await site.owner.get(site.url)).json()
    assert [(item["login"], item["folder"]) for item in grants] == [("guest", "docs")]
    changed = await site.owner.patch(
        f"{site.url}/{grants[0]['id']}", json={"can_read": False}
    )
    assert changed.status_code == 200 and changed.json()["can_read"] is False
    assert (await site.guest.get(f"/files/{site.file}")).status_code in (403, 404)
    again = await site.guest.post(f"/invitations/{mine[0]['id']}/accept")
    assert again.status_code == 404 and code(again) == "invitation_not_found"


async def test_decline_and_revoke(site, make_user):
    first = (await offer(site, "guest")).json()
    declined = await site.guest.delete(f"/invitations/{first['id']}")
    assert declined.status_code == 204
    assert (
        await site.owner.get(f"/storages/{site.storage['id']}/invitations")
    ).json() == []
    second = (await offer(site, "guest")).json()
    stranger = await make_user("stranger")
    for client in (stranger, site.owner):
        response = await client.post(f"/invitations/{second['id']}/accept")
        assert response.status_code == 404
    revoked = await site.owner.delete(
        f"/storages/{site.storage['id']}/invitations/{second['id']}"
    )
    assert revoked.status_code == 204
    response = await site.guest.post(f"/invitations/{second['id']}/accept")
    assert response.status_code == 404 and code(response) == "invitation_not_found"


async def test_reinviting_updates_the_same_invitation(site):
    first = (await offer(site, "guest")).json()
    second = (await offer(site, "guest", can_delete=True)).json()
    assert second["id"] == first["id"] and second["can_delete"] is True
    assert len((await site.guest.get("/invitations")).json()) == 1


async def test_unknown_login_invitations_are_never_claimable(site, client, login_as):
    await offer(site, "latecomer")
    created = await client.post(
        "/users", json={"login": "latecomer", "password": "latecomer-password"}
    )
    assert created.status_code == 201
    latecomer = await login_as("latecomer", "latecomer-password")
    assert (await latecomer.get("/invitations")).json() == []


async def test_expired_invitations_disappear(site, engine):
    invitation = (await offer(site, "guest")).json()
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE grant_invitations SET expires_at = :at"),
            {"at": datetime.now(UTC) - timedelta(seconds=1)},
        )
    assert (await site.guest.get("/invitations")).json() == []
    response = await site.guest.post(f"/invitations/{invitation['id']}/accept")
    assert response.status_code == 404
    assert (
        await site.owner.get(f"/storages/{site.storage['id']}/invitations")
    ).json() == []


async def test_accept_needs_an_inviter_who_still_manages(site, client):
    invitation = (await offer(site, "guest")).json()
    await client.patch(f"/users/{site.owner.user_id}", json={"blocked": True})
    response = await site.guest.post(f"/invitations/{invitation['id']}/accept")
    assert response.status_code == 404 and code(response) == "invitation_not_found"
    assert (await client.get(site.url)).json() == []


async def test_invitations_are_rate_limited(site, monkeypatch):
    monkeypatch.setattr(settings.rate_limit.INVITE_USER, "limit", 2)
    assert (await offer(site, "invitee1")).status_code == 202
    assert (await offer(site, "invitee2")).status_code == 202
    response = await offer(site, "invitee3")
    assert response.status_code == 429 and code(response) == "rate_limited"
    assert int(response.headers["Retry-After"]) >= 1
