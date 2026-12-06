import pytest

from tests.api.conftest import path, upload


def code(response) -> str:
    return response.json()["error"]["code"]


@pytest.fixture
async def mine(make_user):
    user = await make_user("uploader")
    storage = (await user.post("/storages", json={"name": "Own"})).json()
    return user, storage


@pytest.mark.parametrize(
    "flags", [{"skip_scan": "true"}, {"allow_unscannable": "true"}]
)
async def test_users_cannot_bypass_the_scan(mine, remote, flags):
    user, storage = mine
    target = path(storage, "x.7z")
    body = {key: True for key in flags}
    responses = [
        await user.post("/uploads", params={"path": target, **flags}, content=b"x"),
        await user.post(
            "/uploads/sessions", params={"path": target, "size": 1, **flags}
        ),
        await user.post(
            "/uploads/from-url", json={"path": target, "url": remote + "/f", **body}
        ),
    ]
    for response in responses:
        assert response.status_code == 403, response.text
        assert code(response) == "scan_bypass_forbidden"
    batch = await user.post(
        "/uploads/batch",
        json={"items": [{"path": target, "url": remote + "/f", **body}]},
    )
    assert batch.status_code == 202
    assert batch.json()["items"][0]["error"]["code"] == "scan_bypass_forbidden"


async def test_user_setting_does_not_relax_the_scan(mine):
    user, storage = mine
    response = await user.patch(
        "/account/settings", json={"uploads": {"allow_unscannable": True}}
    )
    assert response.status_code == 200
    task = await upload(user, path(storage, "secret.7z"), b"ENCRYPTED")
    assert task["status"] == "failed" and task["error"]["code"] == "unscannable"
    clean = await upload(user, path(storage, "clean.txt"), b"hello")
    assert clean["status"] == "done"


async def test_admins_may_bypass_the_scan(make_user, storage):
    admin = await make_user("scanboss", "admin")
    task = await upload(
        admin, path(storage, "secret.7z"), b"ENCRYPTED", skip_scan="true"
    )
    assert task["status"] == "done"
    assert task["warning_details"][0]["code"] == "scan_skipped"
