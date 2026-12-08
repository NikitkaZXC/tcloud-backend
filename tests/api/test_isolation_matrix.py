from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

import main
from tests.api.conftest import path, upload

FAKE = "0190a0a0-0000-7000-8000-000000000000"


def code(response) -> str:
    return response.json()["error"]["code"]


@pytest.fixture
async def anonymous():
    client = AsyncClient(transport=ASGITransport(main.app), base_url="http://test/api")
    yield client
    await client.aclose()


@pytest.fixture
async def pair(client, make_user, anonymous):
    alice = await make_user("alice")
    bob = await make_user("bob")
    carol = await make_user("carol")
    for sharer in (alice, bob):
        allowed = await client.patch(
            f"/users/{sharer.user_id}", json={"can_share": True}
        )
        assert allowed.status_code == 200, allowed.text
    mine = (await alice.post("/storages", json={"name": "Alice"})).json()
    theirs = (await bob.post("/storages", json={"name": "Bob"})).json()
    files = {}
    tasks = {}
    for name in ("docs/a.txt", "docs/sub/b.txt", "secret/c.txt"):
        task = await upload(alice, path(mine, name), name.encode() * 4)
        assert task["status"] == "done", task
        files[name], tasks[name] = task["file"]["uuid"], task["id"]
    granted = await alice.put(
        f"/storages/{mine['id']}/grants",
        json={"login": "carol", "path": path(mine, "docs"), "can_read": True},
    )
    assert granted.status_code == 200, granted.text
    link = await alice.post("/shares", json={"path": path(mine, "docs")})
    assert link.status_code == 201, link.text
    session = await alice.post(
        "/uploads/sessions", params={"path": path(mine, "docs/big.bin"), "size": 10}
    )
    assert session.status_code == 201, session.text
    archive = await alice.post(
        "/folders/archive", params={"path": path(mine, "docs"), "format": "zip"}
    )
    assert archive.status_code == 202, archive.text
    sessions = (await alice.get("/auth/sessions")).json()
    return SimpleNamespace(
        root=client,
        alice=alice,
        bob=bob,
        carol=carol,
        anonymous=anonymous,
        mine=mine,
        theirs=theirs,
        files=files,
        tasks=tasks,
        grant=granted.json(),
        link=link.json(),
        session=session.json()["session_id"],
        archive=archive.json()["id"],
        login_session=sessions[0]["id"],
    )


def no_alice_data(text: str, pair) -> None:
    for name in ("a.txt", "b.txt", "c.txt", "secret", "big.bin", "Alice"):
        assert name not in text, name


async def test_bob_cannot_reach_alices_tasks(pair):
    bob = pair.bob
    for task_id in [*pair.tasks.values(), pair.archive]:
        for method, url in (
            ("GET", f"/tasks/{task_id}"),
            ("POST", f"/tasks/{task_id}/cancel"),
            ("POST", f"/tasks/{task_id}/retry"),
            ("GET", f"/tasks/{task_id}/archive"),
        ):
            response = await bob.request(method, url)
            assert response.status_code == 404, (url, response.text)
            assert code(response) == "task_not_found"
        response = await bob.post(
            f"/tasks/{task_id}/priority", json={"priority": "high"}
        )
        assert response.status_code == 404
    listed = await bob.get("/tasks", params={"ids": list(pair.tasks.values())})
    assert listed.status_code == 200 and listed.json()["items"] == []
    assert listed.json()["summary"]["total"] == 0
    assert (await bob.get("/tasks/counts")).json()["total"] == 0


async def test_bob_cannot_reach_alices_upload_session(pair):
    bob, sid = pair.bob, pair.session
    for method in ("GET", "HEAD", "DELETE"):
        response = await bob.request(method, f"/uploads/sessions/{sid}")
        assert response.status_code == 404, method
    response = await bob.put(
        f"/uploads/sessions/{sid}", params={"offset": 0}, content=b"0123456789"
    )
    assert response.status_code == 404
    assert code(response) == "upload_session_not_found"
    assert (await bob.get("/uploads/sessions")).json() == []
    response = await bob.get(
        "/uploads/sessions", params={"user_id": pair.alice.user_id}
    )
    assert response.status_code == 404
    state = await pair.alice.get(f"/uploads/sessions/{sid}")
    assert state.status_code == 200 and state.json()["offset"] == 0


async def test_bob_cannot_reach_alices_links_grants_sessions_keys(pair):
    bob, mine, theirs = pair.bob, pair.mine, pair.theirs
    assert (await bob.get("/shares")).json() == []
    response = await bob.patch(f"/shares/{pair.link['id']}", json={"label": "x"})
    assert response.status_code == 404 and code(response) == "share_link_not_found"
    response = await bob.delete(f"/shares/{pair.link['id']}")
    assert response.status_code == 404
    for url in (
        f"/storages/{mine['id']}/shares",
        f"/storages/{mine['id']}/access",
        f"/storages/{mine['id']}/grants",
        f"/storages/{mine['id']}",
        f"/storages/{mine['id']}/photo",
    ):
        response = await bob.get(url)
        assert response.status_code == 403, url
        no_alice_data(response.text, pair)
    response = await bob.delete(f"/storages/{theirs['id']}/grants/{pair.grant['id']}")
    assert response.status_code == 404 and code(response) == "grant_not_found"
    response = await bob.delete(f"/storages/{mine['id']}/grants/{pair.grant['id']}")
    assert response.status_code == 403
    response = await bob.get(
        f"/storages/{theirs['id']}/shares", params={"file_id": pair.files["docs/a.txt"]}
    )
    assert response.status_code == 200 and response.json() == []
    response = await bob.get(
        f"/storages/{theirs['id']}/access", params={"path": path(mine, "docs")}
    )
    assert response.status_code == 422
    response = await bob.delete(f"/auth/sessions/{pair.login_session}")
    assert response.status_code == 404 and code(response) == "user_session_not_found"
    assert len((await pair.alice.get("/auth/sessions")).json()) >= 1
    for url in (
        f"/users/{pair.alice.user_id}",
        f"/users/{pair.alice.user_id}/grants",
        f"/users/{pair.alice.user_id}/api-keys",
        f"/users/{pair.alice.user_id}/sessions",
        "/users",
    ):
        response = await bob.get(url)
        assert response.status_code == 403, url
    response = await bob.post(
        f"/users/{pair.alice.user_id}/api-keys", json={"name": "steal"}
    )
    assert response.status_code == 403
    alice_secret = (await pair.alice.get("/account/webhook-secret")).json()
    bob_secret = (await bob.get("/account/webhook-secret")).json()
    assert alice_secret["secret"] != bob_secret["secret"]
    assert bob_secret["user_id"] == bob.user_id


async def test_aggregates_never_count_alices_files(pair):
    bob = pair.bob
    for url in ("/storages", "/storages/activity", "/files/search/mimes"):
        response = await bob.get(url)
        assert response.status_code == 200, url
        no_alice_data(response.text, pair)
    activity = (await bob.get("/files/activity")).json()
    assert activity["files"] == 0 and activity["size"] == 0
    found = await bob.get("/files/search", params={"q": "txt"})
    assert found.json()["total"] == 0 and found.json()["folders"] == []
    for wildcard in ("%", "_", "a%", "\\"):
        found = await bob.get("/files/search", params={"q": wildcard})
        assert found.json()["total"] == 0, wildcard


async def test_carols_docs_grant_does_not_open_siblings_by_prefix(pair, make_user):
    carol, mine = pair.carol, pair.mine
    sibling = await upload(pair.alice, path(mine, "docsx/d.txt"), b"sibling")
    assert sibling["status"] == "done"
    response = await carol.get("/folders", params={"path": path(mine, "docsx")})
    assert response.status_code == 403
    response = await carol.get(f"/files/{sibling['file']['uuid']}")
    assert response.status_code == 404
    found = (await carol.get("/files/search", params={"q": "d.txt"})).json()
    assert found["total"] == 0
    stats = next(
        s for s in (await carol.get("/storages")).json() if s["id"] == mine["id"]
    )
    assert stats["files"] == 2
    for raw in ("docs/../secret", "docs/./sub", "docs/", "DOCS", "docs%2f..%2fsecret"):
        response = await carol.get(
            "/folders", params={"path": f"tcloud/{mine['id']}/{raw}"}
        )
        assert response.status_code in (403, 404, 422), raw
    response = await carol.get(
        "/files/by-path", params={"path": path(mine, "secret/c.txt")}
    )
    assert response.status_code == 403
    response = await carol.post(
        "/folders/archive/selection",
        json={"files": [pair.files["docs/a.txt"], pair.files["secret/c.txt"]]},
    )
    assert response.status_code == 404 and code(response) == "file_not_found"


async def test_a_link_to_docs_never_reaches_secret(pair):
    anonymous, token = pair.anonymous, pair.link["token"]
    base = f"/public/shares/{token}"
    for file_id in (pair.files["secret/c.txt"], FAKE):
        for suffix in ("/download", "/thumb"):
            response = await anonymous.get(f"{base}/files/{file_id}{suffix}")
            assert response.status_code == 404, suffix
            assert code(response) == "file_not_found"
    for bad in ("..", "../secret", "sub/../../secret", "/secret", "%2e%2e"):
        response = await anonymous.get(f"{base}/items", params={"path": bad})
        assert response.status_code in (404, 422), bad
        assert "c.txt" not in response.text
    other = await pair.bob.post("/shares", json={"path": path(pair.theirs)})
    assert other.status_code == 201
    response = await anonymous.get(
        f"/public/shares/{other.json()['token']}/files/{pair.files['docs/a.txt']}/download"
    )
    assert response.status_code == 404


async def test_pending_and_blocked_users_get_nothing(pair, client, make_user):
    blocked = await make_user("mallory")
    response = await client.patch(f"/users/{blocked.user_id}", json={"blocked": True})
    assert response.status_code == 200
    for url in ("/storages", f"/files/{pair.files['docs/a.txt']}", "/tasks/counts"):
        response = await blocked.get(url)
        assert response.status_code in (401, 403), url
        no_alice_data(response.text, pair)


async def test_a_demoted_admin_loses_alices_storage(pair, client, make_user, login_as):
    admin = await make_user("boss", "admin")
    assert (await admin.get(f"/files/{pair.files['secret/c.txt']}")).status_code == 200
    response = await client.patch(f"/users/{admin.user_id}", json={"role": "user"})
    assert response.status_code == 200
    assert (await admin.get("/storages")).status_code == 401
    demoted = await login_as("boss", "boss-password")
    response = await demoted.get(f"/files/{pair.files['secret/c.txt']}")
    assert response.status_code == 404
    assert (await demoted.get("/storages")).json() == []
