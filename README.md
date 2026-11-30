# tcloud-backend

[![CI](https://github.com/NikitkaZXC/tcloud-backend/actions/workflows/ci.yml/badge.svg)](https://github.com/NikitkaZXC/tcloud-backend/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/NikitkaZXC/tcloud-backend)](https://github.com/NikitkaZXC/tcloud-backend/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**English** | [Русский](README.ru.md)

File storage on top of Telegram with a REST API. Files of any type go to private channels (storages) through a
Telegram user account (Telethon). Every file has its own UUID and a path `tcloud/{storage}/{folders}/{file}`; the index lives in PostgreSQL.

- Uploads from a device (whole or in resumable chunks), from a URL or in batches of up to 100 URLs. Priority queues, progress, cancel and webhooks.
- Content-based type detection and ClamAV. AES-256-GCM encryption is on by default; files over the Telegram limit are stored in parts.
- Folders, search, previews, archives (zip, 7z, tar.*), users with roles, folder grants and API keys.

All features are described in [docs/overview.md](docs/overview.md).

```mermaid
flowchart LR
    client["Frontend, scripts"] --> api["FastAPI API"]
    api --> pg[("PostgreSQL")]
    api --> redis[("Redis")]
    api --> mq[["RabbitMQ"]]
    mq --> workers["worker-download, worker-prepare,<br/>worker-telegram"]
    workers --> redis
    workers --> pg
    workers --> clam["ClamAV"]
    api & workers --- tmp[/"tmp volume"/]
    api -- "api, download sessions" --> tg(("Telegram"))
    workers -- "upload session" --> tg
```

Upload from a device. A URL upload runs `uploads.download` on `worker-download` before `uploads.prepare`.

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant R as Redis
    participant P as worker-prepare
    participant T as worker-telegram
    C->>A: POST /api/uploads?path=… (body)
    A->>A: body → tmp volume
    A->>R: task queued
    A->>P: uploads.prepare (task_id, generation)
    A-->>C: 202 task
    P->>P: type by content, ClamAV, encryption
    P->>T: uploads.telegram
    T->>T: send to Telegram, files row in PostgreSQL
    T->>R: status done
    T-->>C: webhook callback_url (if set)
    C->>A: GET /api/tasks/{id}
```

More in [docs/architecture.md](docs/architecture.md) and [docs/background-tasks.md](docs/background-tasks.md).

## Main endpoints

All endpoints are under `/api`. Auth is the `access` cookie or `X-API-Key`. The full list is in Swagger `/docs`; flows are described in [docs/flows/](docs/flows).

| Group | Endpoints | What they do |
|---|---|---|
| Sign-in | `POST /auth/signin`, `/auth/refresh`, `/auth/logout`, `GET\|DELETE /auth/sessions` | JWT in HttpOnly cookies, own sessions |
| Telegram (root) | `POST /telegram/{api\|upload\|download}/qr\|code\|sign-in\|password` | sign in to Telegram sessions |
| Users | `GET\|POST /users`, `PUT /users/{id}/grants`, `POST /users/{id}/api-keys`, `GET /users/{id}/sessions` | users, grants, API keys, sessions (root) |
| Storages | `GET\|POST /storages`, `PATCH\|DELETE /storages/{id}`, `GET /storages/activity` | Telegram channels, read and write indicators |
| Folders | `GET\|POST\|DELETE /folders?path=`, `POST /folders/archive[/selection]` | listing, create, delete, archive |
| Files | `GET /files/{id}`, `/files/{id}/download`, `/files/{id}/thumb`, `/files/search`, `DELETE /files/{id}` | metadata, download with `Range`, previews, search |
| Uploads | `POST /uploads`, `/uploads/sessions`, `/uploads/from-url`, `/uploads/batch` | whole, chunked, from a URL, in batches |
| Tasks | `GET /tasks[/{id}]`, `POST /tasks/{id}/cancel\|priority\|retry`, `GET /tasks/{id}/archive` | status, control, finished archive |
| Settings | `GET\|PATCH\|DELETE /account/settings`, `GET /account`, `GET /account/webhook-secret` | user settings, Telegram account info, webhook signing key |
| Health | `GET /health` | DB, broker, workers, Telegram, ClamAV, Redis |

## Quick start

```bash
make env                # .env from .env.example plus secrets; fill in TELEGRAM_API_ID / TELEGRAM_API_HASH
make dev-up-all         # everything in Docker: API http://127.0.0.1:8000 (Swagger /docs), Flower 127.0.0.1:5555
docker compose -f docker-compose.dev.yml logs -f app worker-download worker-prepare worker-telegram
# sources are not mounted: rebuild after changes
docker compose -f docker-compose.dev.yml --profile app up -d --build app worker-download worker-prepare worker-telegram flower
make install && make test-all   # tests (uv sync, then pytest)
```

Sign in as root (`ROOT_LOGIN` / `ROOT_PASSWORD` from `.env`), then sign in to Telegram for the `api`, `upload` and
`download` sessions in `/docs`, section **Telegram** ([docs/flows/auth.md](docs/flows/auth.md)). Flower: `FLOWER_USER` / `FLOWER_PASSWORD`.

Production: `make up && make logs` pulls `ghcr.io/nikitkazxc/tcloud-backend:${TCLOUD_VERSION:-latest}` and starts it, nothing
is built on the server (`make update` pulls a new release, `make build-local` builds from the sources as a fallback). The GHCR
package must be public, or run `docker login ghcr.io` with a token that has `read:packages`. Full start: `make up` in
`tcloud-backend`, then `tcloud-frontend`, then `tcloud-nginx`. Swagger is disabled there; Telegram sign-in happens on the frontend `/telegram` page
([docs/deployment.md](docs/deployment.md)). Local run without Docker: `make dev-up` + `make app` + `make worker-*`.

Releases: Conventional Commits on `main` → release-please PR (`fix` → patch, `feat` → minor, `!` → major) → merge → tag, GitHub release and GHCR image `X.Y.Z`, `X.Y`, `latest`. `.env`, CI, releases and migrations are described in [docs/development.md](docs/development.md). Tests and load testing are in [docs/testing.md](docs/testing.md), production in [docs/deployment.md](docs/deployment.md). Docs index: [docs/README.md](docs/README.md).

## License

[MIT](LICENSE). Security issues: see [SECURITY.md](SECURITY.md).
