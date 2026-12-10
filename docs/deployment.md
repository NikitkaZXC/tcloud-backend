# Deployment

`docker-compose.prod.yml`: `migrate` (one-shot), `app` (API), `worker-download`, `worker-prepare`, `worker-telegram`,
`flower`, `postgres:19`, `rabbitmq:4`, `redis:8`, `clamav`, `torrent` (aria2 BitTorrent daemon from the same image on its
own networks, flows/torrents.md "Deployment"). Service images and the `Dockerfile` base images are pinned by
digest (`name:tag@sha256:…`, the tag stays readable in the reference); Dependabot (`.github/dependabot.yml`, ecosystems
`docker` and `docker-compose`, monthly, one grouped PR each, no major bumps of Postgres/Redis/RabbitMQ) moves tag and
digest together.
One image for the API, the workers and `torrent`: `python:3.14-slim` + ffmpeg + aria2 + uv, runtime dependencies only, user `appuser`. No compiler in the image: every dependency must install from a prebuilt wheel (the only sdist is pure-Python `pyaes`); `tests/unit/test_image_wheels.py` checks `uv.lock` has a cp wheel for the image's Python on x86_64 and aarch64 and that the base image Python equals the CI one, so bumping the base image before wheels exist fails the tests instead of the release build.
`scripts/docker-entrypoint.sh` with `RUN_MIGRATIONS=1` applies migrations and then creates or updates the app database
role (`python -m src.infrastructure.database.roles`, below), then runs the service command. In prod only the one-shot
`migrate` service does this (as the schema owner); `app` starts after it exits successfully, and `app` and the workers run
with `RUN_MIGRATIONS=0` as the app role.

```bash
make env            # fill in TELEGRAM_API_ID / TELEGRAM_API_HASH in .env; Postgres, RabbitMQ, Redis and Flower passwords and TORRENT_RPC_SECRET are generated (rerun after an update: prod compose needs every one of them)
make up             # pull the image and start (nothing is built on the server)
sudo make torrent-firewall   # Linux host: keep the torrent container off LAN, loopback and the host (flows/torrents.md "Host firewall"); rerun after reboot
make logs
```

The server never builds: every app service (`app`, the workers, `flower`) runs the published image
`ghcr.io/nikitkazxc/tcloud-backend:${TCLOUD_VERSION:-latest}` (published by `release.yml` for every release, development.md).
Pin a release with `TCLOUD_VERSION=X.Y.Z` (or `X.Y`) in `.env`. `make up` and `make update` both run `pull` + `up -d`
(an update recreates the containers whose image changed); `make down` stops, `make logs` follows the API and workers, `make help` lists the commands.
The GHCR package must be public, otherwise run `docker login ghcr.io` once with a GitHub token that has `read:packages`.
Fallback without the registry: `make build-local` builds `ghcr.io/nikitkazxc/tcloud-backend:local` from the sources and
starts it with `TCLOUD_VERSION=local`. There is no frontend in this compose: the image is only the API and the workers.

The compose network is `tcloud_default` with the fixed subnet `172.31.251.0/24`; `tcloud-frontend` joins it (as an external
network) to reach `app:8000`. A network created before the subnet was fixed keeps its old one: run `make down` in
`tcloud-frontend` and here, then `make up` here and in the frontend, so the network is recreated.

Before the first start set a non-obvious `ROOT_LOGIN` in `.env` (not `root`): after 5 wrong passwords in a row, sign-in to
the account is closed for 15 min for everyone, and with a known login root can be kept locked (security.md,
"Access"). `ROOT_PASSWORD` must be at least 12 characters, `make env` generates 24.

Then sign in as root (`ROOT_LOGIN`/`ROOT_PASSWORD`) on the frontend and sign in to Telegram on its `/telegram` page,
separately for the `api`, `upload` and `download` sessions (flows/auth.md). Session files live in the `session` volume and survive rebuilds; you only need to sign in again if
the volume was deleted or the session was terminated in Telegram. Without sign-in the app works, but Telegram requests answer
`503 telegram_unauthorized`.

- Swagger, ReDoc and `/openapi.json` are disabled in prod: compose passes `app` empty `APP_DOCS_URL`, `APP_REDOC_URL`,
  `APP_OPENAPI_URL` (an empty value means no route, `404`). To sign in to Telegram through Swagger temporarily without
  the frontend, set `APP_DOCS_URL=/docs` and `APP_OPENAPI_URL=/openapi.json` in `.env`, run
  `docker compose -f docker-compose.prod.yml up -d app`, look up the container address with
  `docker inspect -f '{{(index .NetworkSettings.Networks "tcloud_default").IPAddress}}' tcloud-app-1` and open
  `http://<that address>:8000/docs` through `ssh -L 8000:<that address>:8000 <server>` as `http://127.0.0.1:8000/docs`,
  without publishing it through the proxy; then remove the variables and recreate `app` the same way.
- **`FORWARDED_ALLOW_IPS`** (in `.env`, compose passes it to the API, default `172.31.251.0/24,172.31.250.0/24`): the
  addresses from which uvicorn trusts `X-Forwarded-For`: the backend network `tcloud_default` (the frontend nginx) and
  `tcloud-edge` (the `tcloud-nginx` TLS edge, created by `tcloud-frontend`). Both subnets are fixed, so this value needs no
  lookup; **never `*`**. Otherwise the API sees one proxy IP for all
  clients: the IP limits (`SIGNIN_IP`, `REFRESH_IP`, `HEALTH_IP`) are shared by everyone, and one password brute force
  locks everyone out of sign-in (security.md, "Rate limiting").
- Port 8000 is not published in prod (only the dev compose publishes `127.0.0.1:8000`). For a quick look on the server use
  `docker compose -f docker-compose.prod.yml exec app python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8000/api/health').read())"`
  (the image has no curl) or the container address from `docker inspect` as above. Outside access goes through `tcloud-frontend` (its nginx proxies `/api/*` to `app:8000`, keeping `Host`, otherwise the `Origin` check rejects requests, see security.md) behind the `tcloud-nginx` TLS edge; start order: this repo, `tcloud-frontend`, `tcloud-nginx`, each with `make up`.
- `make env` puts the RS256 JWT keys into `certs/` (they never get into git or the image), compose mounts them into `/certs` read-only.
  Cookies are `Secure` (`JWT_SECURE=true`): TLS is required outside. The app in the container is uid 1000: on Linux, if you are not uid 1000,
  run `sudo chown 1000 certs/jwt-private.pem`, otherwise the API does not start (`JWT key ... is not readable`).
- `worker-telegram` is exactly one replica (one session; Telegram pacing and FloodWait pauses are shared by all processes in Redis, telegram-guard.md), it listens on `uploads.telegram` and
  `archives.build` (folder archive builds); parallelism is
  `TELEGRAM_CONCURRENCY` and `TELEGRAM_UPLOAD_WORKERS`. `worker-download` and `worker-prepare` can be scaled
  with replicas (`docker compose up --scale worker-prepare=2`), threads per replica are `UPLOAD_DOWNLOAD_CONCURRENCY` and
  `UPLOAD_PREPARE_CONCURRENCY`.
- Worker memory is capped: `mem_limit: ${WORKER_MEM_LIMIT:-2g}` on `worker-download`, `worker-prepare` and
  `worker-telegram` (a variable in `.env` or the compose environment, Docker format: `1g`, `3g`). A file bomb for Pillow,
  ffprobe or an archive build kills only the worker container (OOM), not the whole host; after the worker restarts the task
  is retried or marked lost (background-tasks.md, "Failures"). With many threads
  (`*_CONCURRENCY`) raise the limit.
- Flower is `127.0.0.1:5555` with basic auth (`FLOWER_USER` / `FLOWER_PASSWORD`); outside only through `tcloud-nginx` with `FLOWER_DOMAIN` and an IP allowlist `FLOWER_ALLOW`.
  `tcloud-nginx` reaches it over the dedicated network `tcloud-flower` (created here, only `flower` is on it), so the edge
  never joins `tcloud_default`. Flower gets neither `.env` nor volumes: compose passes it only `CELERY_BROKER_URL`
  (built from `RABBITMQ_USER` / `RABBITMQ_PASSWORD`) and `FLOWER_BASIC_AUTH` (`FLOWER_USER:FLOWER_PASSWORD`), which
  Celery and Flower read from the environment, so no password is in the process arguments (`ps` on the host,
  `docker inspect` `Args`); the command is `celery flower --port=5555` without `--app`: the tcloud
  app (and its settings with `APP_*`, `POSTGRES_*`, `TELEGRAM_*`) is not imported. Workers, tasks and `inspect` are visible
  through events and pidbox; task names come in the events. The RabbitMQ password must be URL-safe (`make env` generates
  such a one), the vhost is `/`.
- `GET /api/health` when signed in (cookie or `X-API-Key`) shows the full report: DB, broker, live workers per queue, session authorization
  (`telegram`, `telegram_upload`, `telegram_download`), ClamAV, Redis, the overall `ok` and `details` (the time of each check `latency_ms`, the age of worker heartbeats `last_seen_s`, background-tasks.md); the answer is always `200`. Without sign-in only
  `{"status": "ok"}` with `200` or `{"status": "degraded"}` with `503` (the same `ok`, no details), suitable for external
  monitoring and a load balancer. Wrong credentials → `401`, as on the other endpoints.
- The `tmp` volume is shared by the API and the workers and must fit the files waiting in the queue (the size is unlimited unless root set `uploads.max_file_size`; with encryption ≈ 2× the file size).
- RabbitMQ: `consumer_timeout` is raised to 24 h, otherwise the broker closes the channel during a long upload (30 min by default).
  Queues are durable, messages persistent; Redis runs with `appendonly yes`, so the queue and statuses survive a restart.
- A network drop between a worker and the broker (tested up to 3 min) does not kill the process: Celery reconnects by itself (the pidbox queue
  is not exclusive, background-tasks.md). The safety net is `restart: unless-stopped` on the API and workers in the prod and dev compose.
- Container logs (prod and dev compose): the `json-file` driver with rotation `max-size: 50m`, `max-file: "5"`, up to
  250 MB per container (the `x-logging` anchor), otherwise Docker logs grow without limit and fill the disk.
- The first ClamAV start downloads the databases for a few minutes; until then uploads answer `503 scanner_unavailable`.
- ClamAV (`docker/clamd.conf`, integrations.md): `MaxFileSize 2147483645` (the libclamav ceiling), `StreamMaxLength`/
  `MaxScanSize 4000M`, `MaxScanTime` 30 min; files bigger than `CLAMAV_MAX_FILE_SIZE` are not scanned (`too_big_to_scan`).
  When changing `MaxFileSize`, change `CLAMAV_MAX_FILE_SIZE` too. Memory: the signature databases take ≈ 1–1.5 GB RAM, during a database update
  (`ConcurrentDatabaseReload` by default) clamd briefly holds two copies, so plan 3–4 GB RAM for the container.
  `INSTREAM` writes the stream to a clamd temp file on disk (not to memory): every concurrent check needs up to
  2 GiB of space in the container plus the unpacked archive contents (up to `MaxScanSize`). There are never more concurrent checks than
  `worker-prepare` threads (`UPLOAD_PREPARE_CONCURRENCY` × replicas). Checking 2 GiB takes minutes; the client waits for the answer
  up to `CLAMAV_TIMEOUT` (1860 s).
- The Postgres owner password (`POSTGRES_PASSWORD`) is set when the `pgdata` volume is first created; changing it in `.env` later
  means `ALTER ROLE` by hand (or recreating the volume). The app role password (`POSTGRES_APP_PASSWORD`) can change any
  time: `migrate` sets it on every start.

## Least privilege and container hardening

| Service | Credentials it gets | Rights |
|---|---|---|
| `migrate` | Postgres owner `POSTGRES_USER` (the image superuser, owns the schema) | DDL: `alembic upgrade head`, then creates/updates `POSTGRES_APP_USER` |
| `app`, workers | Postgres `POSTGRES_APP_USER` (default `tcloud_app`), Redis `REDIS_APP_USER`, RabbitMQ `RABBITMQ_USER` | Postgres: `CONNECT`, `USAGE` on `public`, `SELECT/INSERT/UPDATE/DELETE` on all tables, `USAGE/SELECT` on sequences; no DDL, no `TRUNCATE`, not a superuser. Redis: keys `tcloud:*` only, every command except `@dangerous` (`FLUSHALL`, `FLUSHDB`, `CONFIG`, `KEYS`, `DEBUG`, `SHUTDOWN`, `ACL`, `MONITOR`, `INFO`, …), no Pub/Sub channels |
| `flower` | RabbitMQ `RABBITMQ_USER` | the broker only |
| `torrent` | `TORRENT_RPC_SECRET` only | aria2 RPC on the internal `tcloud_torrent_rpc` (only `worker-download`), peers on `tcloud_torrent`; never on `tcloud_default` or `tcloud-flower`; no DB, Redis or broker |

- Compose overrides `POSTGRES_USER`/`POSTGRES_PASSWORD` and `REDIS_USER`/`REDIS_PASSWORD` for `app` and the workers, so the
  owner and the Redis `default` passwords from `.env` never reach those containers.
- The app role is managed by `src/infrastructure/database/roles.py` (`grant_app_role`): `CREATE ROLE` or `ALTER ROLE … PASSWORD`,
  then the grants, in one transaction, on every `migrate` run (a new table from a new migration is granted right away).
  `POSTGRES_APP_USER` must differ from `POSTGRES_USER` and have a password, otherwise `migrate` fails.
- Redis users come from an ACL file written to `/tmp` (tmpfs) by the service command from `REDIS_PASSWORD` (user `default`,
  all commands: the healthcheck and maintenance with `REDISCLI_AUTH`) and `REDIS_APP_USER` / `REDIS_APP_PASSWORD`. The
  server now starts through the image entrypoint, so it runs as `redis`, not root. The API test suite runs against the same
  ACL (`tests/fixtures/infrastructure.py`, `REDIS_APP_ACL`).
- RabbitMQ: the only user is `RABBITMQ_USER`, created on the first start with no tags (`-rabbit default_user_tags []`):
  not an administrator, full rights only on the vhost `/`. There is no `guest` (the image creates it only when no default
  user is set). Administer the broker with `docker compose -f docker-compose.prod.yml exec -u rabbitmq rabbitmq rabbitmqctl …`
  (as `rabbitmq`: the Erlang cookie is readable only by that user once capabilities are dropped).
- Every service has `cap_drop: [ALL]` and `no-new-privileges`. The app image needs no capabilities. Postgres, Redis,
  RabbitMQ and ClamAV start as root, fix the ownership of their data volume and drop to their own user, so they get back
  only `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETUID`, `SETGID` (Redis also `SETPCAP` for `setpriv --bounding-set`).
- Every service has a read-only root filesystem; writable paths are the volumes plus tmpfs: `/tmp` everywhere,
  `/var/run/postgresql` for Postgres, `/run` and `/var/log/clamav` for ClamAV.

## Upgrading an existing server to the hardened compose

Order matters only for the frontend and the edge (step 5). Steps on the server:

1. `cd tcloud-backend && git pull` (or copy the new `docker-compose.prod.yml`, `Makefile`, `scripts/`, `.env.example`).
2. `make env`: appends the new secrets `POSTGRES_APP_PASSWORD` and `REDIS_APP_PASSWORD` to `.env` (existing values are kept).
   Optionally add `POSTGRES_APP_USER=tcloud_app` and `REDIS_APP_USER=tcloud_app` (these are the compose defaults).
3. RabbitMQ: drop the administrator tag of the existing user and make sure there is no `guest`:

   ```bash
   docker compose -f docker-compose.prod.yml exec rabbitmq rabbitmqctl set_user_tags tcloud
   docker compose -f docker-compose.prod.yml exec rabbitmq rabbitmqctl list_users      # only tcloud, tags []
   docker compose -f docker-compose.prod.yml exec rabbitmq rabbitmqctl delete_user guest # only if it is listed
   ```

   (run before step 4, while the old container still has its capabilities; use your `RABBITMQ_USER` if it is not `tcloud`).
4. `make up`: pulls, runs `migrate` (migrations + the app role), recreates `app`, the workers, Redis (ACL), Flower (new
   network `tcloud-flower`) and the datastores with the new hardening. Check: `docker compose -f docker-compose.prod.yml ps`
   (`migrate` exited 0, the rest healthy/running), `docker compose -f docker-compose.prod.yml logs migrate | grep "app role"`,
   and `GET /api/health` signed in as root shows `db`, `redis`, `queue` true.
5. Frontend and edge together (the frontend now listens on 8080 and the edge proxies to `tcloud-frontend:8080`; an old
   edge with a new frontend, or the other way round, answers 502): `cd ../tcloud-frontend && git pull && make up && cd ../tcloud-nginx && git pull && make up`.
   Use frontend and edge releases that both contain the change (pinned `FRONTEND_VERSION` / `NGINX_VERSION`).
   If Flower is published (`FLOWER_DOMAIN`), the new edge joins `tcloud-flower` instead of `tcloud_default`; remove
   `BACKEND_NETWORK` from `tcloud-nginx/.env`.
6. Port 8000 is no longer published: replace any host-side `curl 127.0.0.1:8000` (monitoring, scripts) by the public
   `https://<domain>/api/health` or `docker compose exec` (above).
7. Webhook receivers must verify the new signature over `{X-Tcloud-Timestamp}.{body}` (background-tasks.md,
   "Verifying the signature") before this release is deployed, otherwise they reject every webhook.

Rollback: the previous compose still works with the new `.env` (it ignores the new variables); the app role and the
Redis ACL file are harmless to an older release. After `pg_restore` of a dump run `make up` (or
`docker compose -f docker-compose.prod.yml up migrate`) again so the grants are applied to the restored tables.
- Request body size at the proxy: a plain `POST /api/uploads` carries the whole file, so the frontend nginx has
  `client_max_body_size 0` and `proxy_request_buffering off` for `/api/` (the other endpoints are fine with 1 MiB: the API itself cuts bodies
  above `APP_MAX_BODY_SIZE`, security.md). If the proxy limits the body (your own nginx, a CDN with
  a ~100 MB limit), upload big files with chunked sessions (flows/uploads.md): the body of one `PUT` is at most
  `UPLOAD_CHUNK_SIZE` (64 MiB), so the proxy limit must be ≥ `UPLOAD_CHUNK_SIZE`, otherwise lower it.
- Reverse proxy in front of the API (the frontend nginx): file bodies must not be compressed; `GET /api/files/{id}/download` and
  `GET /api/tasks/{id}/archive` send `Cache-Control: no-transform` and an exact `Content-Length` (`Range`
  and browser progress rely on it). nginx ignores `no-transform`, and `gzip_proxied` only looks at requests with `Via`,
  so gzip for these paths is turned off by a separate `location` with the same proxying as `/api/`:

  ```nginx
  location ~ ^/api/(files/[^/]+/(download|thumb)|tasks/[^/]+/archive)$ {
      gzip off;
      proxy_pass ${API_UPSTREAM};
      # the same proxy_set_header / proxy_buffering off / timeouts as in location /api/
  }
  ```

  Documents already come as `application/octet-stream`, and media and archives are not `application/json`, so with
  `gzip_types application/json` none of them is compressed today; the `location` is a safety net in case
  `gzip_types` is extended.

## Backups and restore

Telegram holds only the file bodies. The index (paths, names, MIME, file keys) lives only in PostgreSQL, the keys only in
`.env`. The index cannot be rebuilt from the Telegram channels.

| What | How to back it up | What is lost without it |
|---|---|---|
| PostgreSQL | a regular `pg_dump` (below), an encrypted copy off the server | the whole index: the files stay in the channels, but without paths, names and wrapped keys they are effectively lost |
| `APP_ENCRYPTION_KEY` (`.env`) | an offline copy of `.env` (password manager, paper, a safe), separate from the DB dump | all encrypted files and their previews, forever: the file keys are wrapped by this key |
| `APP_SECRET_KEY` (`.env`) | the same place, with the same copy of `.env` | all API keys and refresh tokens (everyone signs in again, keys are issued again), every user's webhook signing key changes, so receivers must fetch the key again from `GET /api/account/webhook-secret` |
| `certs/` (JWT keys) | a copy together with `.env` | only user sessions: everyone signs in again |
| the `session` volume (Telegram sessions) | an **encrypted** archive (a session file is access to the Telegram account) | signing in to Telegram again for `api`, `upload`, `download` (flows/auth.md); no files are lost |
| Redis | not backed up | queued tasks and ready archives (`archives`): they are started again; statuses, caches and limits rebuild themselves |

The other `.env` secrets (Postgres, RabbitMQ, Redis, Flower passwords) can be restored by changing them, but a full copy of `.env`
is simpler. Keep the DB dump and `.env` apart: the dump holds the wrapped file keys, `.env` the key that opens them.

```bash
# dump (cron, for example once a day) and encryption
docker compose -f docker-compose.prod.yml exec -T postgres pg_dump -U tcloud -Fc tcloud \
  | gpg --symmetric --cipher-algo AES256 -o tcloud-$(date +%F).dump.gpg
# Telegram sessions
docker run --rm -v tcloud_session:/s:ro alpine tar czf - -C /s . \
  | gpg --symmetric --cipher-algo AES256 -o tcloud-session-$(date +%F).tgz.gpg
# DB restore (API and workers stopped)
gpg -d tcloud-2026-01-01.dump.gpg \
  | docker compose -f docker-compose.prod.yml exec -T postgres pg_restore -U tcloud -d tcloud --clean --if-exists
```

A restored dump does not know about files uploaded after it (they stay in the channels without DB rows), and files
deleted after it remain in the index without messages in Telegram. So dump often.

**Test restore**, right after setting up backups and regularly afterwards: start a separate `postgres:18`
(`docker run -d --name restore-test -e POSTGRES_PASSWORD=x postgres:18`), restore a fresh dump into it
(`pg_restore -U postgres -d postgres --no-owner`), check `SELECT count(*) FROM files` and
`SELECT max(created_at) FROM files` and delete the container. Compare the key from the offline copy of `.env` with the live one, for example by
the `sha256sum` of the `APP_ENCRYPTION_KEY` line. Treat an untested backup as missing.

- **There is no key rotation**: neither `APP_ENCRYPTION_KEY` nor `APP_SECRET_KEY` can be changed without the losses in the table above.
  If a key leaks, old files stay under it.
- **The `tmp` volume**: upload bodies before encryption and sending, and ready folder archives (until `UPLOAD_ARCHIVE_TTL`,
  24 h by default), sit there as plaintext. Keep the Docker volumes (`/var/lib/docker`) on an encrypted disk
  (LUKS/dm-crypt or cloud disk encryption); that also covers `session` and `pgdata`. `tmp` does not need a backup.
