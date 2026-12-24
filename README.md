# tcloud-backend

[![CI](https://github.com/NikitkaZXC/tcloud-backend/actions/workflows/ci.yml/badge.svg)](https://github.com/NikitkaZXC/tcloud-backend/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/NikitkaZXC/tcloud-backend)](https://github.com/NikitkaZXC/tcloud-backend/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**English** | [Русский](README.ru.md)

File storage on top of Telegram with a REST API. Files of any type go to private channels (storages) through a
Telegram user account (Telethon). Every file has its own UUID and a path `tcloud/{storage}/{folders}/{file}`; the index lives in PostgreSQL.

- Uploads from a device (whole or in resumable chunks), from a URL or in batches of up to 100 URLs. Priority queues, progress, cancel and webhooks.
- Content-based type detection and ClamAV. AES-256-GCM encryption is on by default; files over the Telegram limit are stored in parts.
- Folders, search, previews, archives (zip, 7z, tar.*), a trash with restore and timed purge, users with roles, folder grants and API keys.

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
| Registration | `GET /auth/register/challenge`, `POST /auth/register`, `POST /users/{id}/approve` | proof-of-work, account waits for admin approval, which creates its personal storage |
| Telegram (root) | `POST /telegram/{api\|upload\|download}/qr\|code\|sign-in\|password` | sign in to Telegram sessions |
| Telegram guard | `GET /telegram/guard` (admin), `POST /telegram/guard/resume`, `PATCH /telegram/guard/config` (root) | account-wide Telegram rate limits, FloodWait pauses by kind, account restrictions (PEER_FLOOD) trip the circuit breaker, call counts per class and origin for 1/30/60 min ([docs/telegram-guard.md](docs/telegram-guard.md), [account safety](docs/account-safety.md)) |
| Users | `GET\|POST /users`, `PUT /users/{id}/grants`, `POST /users/{id}/api-keys`, `GET /users/{id}/sessions` | users, grants, API keys, sessions (root) |
| Storages | `GET\|POST /storages`, `PATCH\|DELETE /storages/{id}`, `POST /storages/{id}/clear`, `GET\|PUT /storages/{id}/grants` (invitations), `GET /invitations`, `POST /invitations/{id}/accept`, `GET /storages/activity` | Telegram channels: one personal storage per account, more are created by admins; clearing to the trash, owner grants, read and write indicators |
| Share links | `POST\|GET /shares`, `GET /storages/{id}/shares`, `GET /storages/{id}/access`, `PATCH\|DELETE /shares/{id}`, `POST /shares/close`; public `/public/shares/{token}[/items\|/unlock\|/uploads\|/files/{id}/download\|thumb\|/archives[/{id}[/download]]]` | links without an account to a storage, folder or file: view, folder archives, drop box or both, password, expiry, limits |
| WebDAV drives | `GET /webdav/drives`, `GET\|POST /webdav/drives/{id}/password`; drives at `/dav/<name>/` (outside `/api`) | every storage as a network drive (Finder, Windows, davfs2, rclone) with a per-user drive password and the user's web rights; root switches them on/off for everyone (`webdav.enabled`) ([docs/flows/webdav.md](docs/flows/webdav.md)) |
| Folders | `GET\|POST\|DELETE /folders?path=`, `POST /folders/archive[/selection]` | listing, create, delete, archive |
| Files | `GET /files/{id}`, `/files/{id}/download`, `/files/{id}/thumb`, `/files/search`, `DELETE /files/{id}` | metadata, download with `Range`, previews, search |
| Trash | `GET\|DELETE /trash`, `POST /trash/{id}/restore`, `DELETE /trash/{id}` | deleted files and folders, restore, delete forever, empty |
| Uploads | `POST /uploads`, `/uploads/sessions`, `/uploads/from-url`, `/uploads/batch` | whole, chunked, from a URL, in batches |
| Torrents | `POST /uploads/torrents`, `/uploads/torrents/file`, `GET /uploads/torrents/{id}`, `POST /uploads/torrents/{id}/start`, `DELETE /uploads/torrents/{id}` | magnet or `.torrent` → choose files → download into a folder ([docs/flows/torrents.md](docs/flows/torrents.md)) |
| Tasks | `GET /tasks[/{id}]`, `POST /tasks/{id}/cancel\|priority\|retry`, `GET /tasks/{id}/archive`, `DELETE /tasks?status=` | status, control, finished archive, clear finished |
| Settings | `GET\|PATCH\|DELETE /account/settings`, `GET /account`, `GET /account/webhook-secret` | user settings, Telegram account info, webhook signing key |
| Health | `GET /health` | DB, broker, workers, Telegram, ClamAV, Redis |

## Quick start

Development, everything in Docker from the sources:

```bash
make env          # .env from .env.example plus secrets; fill in TELEGRAM_API_ID / TELEGRAM_API_HASH
make dev-up-all   # API http://127.0.0.1:8000 (Swagger /docs), Flower 127.0.0.1:5555; run again to rebuild after changes
```

Sign in as root (`ROOT_LOGIN` / `ROOT_PASSWORD` from `.env`), then sign in to Telegram for the `api`, `upload` and
`download` sessions in `/docs`, section **Telegram** ([docs/flows/auth.md](docs/flows/auth.md)). Flower:
`FLOWER_USER` / `FLOWER_PASSWORD`. Local run without Docker: `make dev-up` + `make app` + `make worker-*`
([docs/development.md](docs/development.md)).

On a server nothing is built: `make up` pulls `ghcr.io/nikitkazxc/tcloud-backend:${TCLOUD_VERSION:-latest}`. Swagger is
disabled there and port 8000 is not published; Telegram sign-in happens on the frontend `/telegram` page. The prod
compose is hardened: migrations run in a one-shot `migrate` service as the DB owner, the API and workers use a DML-only
Postgres role and a restricted Redis ACL user, every container drops all capabilities and images are pinned by digest
([docs/deployment.md](docs/deployment.md), including the upgrade guide for an existing server). Start in this order:

```bash
cd tcloud-backend && make env && make up   # 1. API as `app` on tcloud_default
cd tcloud-frontend && make up              # 2. web UI, creates tcloud-edge
cd tcloud-nginx && make up                 # 3. HTTPS in front, joins tcloud-edge
```

## Commands

| Command | What it does |
|---|---|
| `make up` | pull the image and start the API, workers, Flower, Postgres, RabbitMQ, Redis, ClamAV, aria2 |
| `make update` | same as `up`: recreates the containers whose image changed |
| `make down` | stop and remove the containers (data stays in the volumes) |
| `make logs` | follow the API and worker logs |
| `make build-local` | build `:local` from the `Dockerfile` and run it |
| `make env` | `.env` from `.env.example` with generated secrets and JWT keys |
| `sudo make torrent-firewall` | Linux host: keep the torrent container off LAN, loopback and the host; `torrent-firewall-off` removes it ([docs/flows/torrents.md](docs/flows/torrents.md#host-firewall)) |
| `make dev-up-all` / `make dev-down` | everything in Docker from the sources |
| `make dev-up`, `make app`, `make worker-*`, `make flower` | local uvicorn and Celery against Postgres, RabbitMQ, Redis in Docker |
| `make test` / `make test-all` / `make test-docker` | unit tests / the whole suite / the whole suite in Docker with ffmpeg |
| `make format` / `make check` | black + isort / pip-audit + migration checks |
| `make help` | list the commands |

## Documentation

[docs/](docs/README.md): [overview](docs/overview.md) · [architecture](docs/architecture.md) ·
[background tasks](docs/background-tasks.md) · [flows](docs/flows) · [development, CI, releases](docs/development.md) ·
[testing](docs/testing.md) · [deployment and backups](docs/deployment.md) · [security](docs/security.md)

```
src/api/ routes · src/application/ services and tasks · src/infrastructure/ DB, Telegram, Celery, Redis · tests/ · docker/
```

[Changelog](CHANGELOG.md) · [Security](SECURITY.md) · [MIT License](LICENSE)
