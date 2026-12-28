# Security

## Access

- Users with the roles `root`/`admin`/`user`, sign-in by login and password (argon2), JWT RS256 in HttpOnly cookies with refresh
  rotation and reuse detection, lockout after wrong passwords, per-user API keys in `X-API-Key`. Refresh tokens and
  keys are stored only as HMAC-SHA256 with `APP_SECRET_KEY`. Details in flows/users.md. The JWT keys (`certs/`)
  are read and parsed once per process (`security/jwt.py`, `_private_key`/`_public_key` are
  `cryptography` objects, not PEM strings): signing a token at sign-in and refresh takes ~0.8 ms instead of ~72 ms, verifying ~83 µs
  instead of ~100 µs. New keys are picked up by a restart.
- Rights are checked on every request against the DB (role, blocking, folder grants), not from the token contents.
- Default deny (flows/users.md "Folder grants"): a `user` reaches a storage only as its owner, through a grant covering
  the path (recursive = folder and below, otherwise only the files directly in it; whole-segment prefix matching) or
  through a valid public link; admins and root see everything; a storage whose owner was deleted (`owner_id NULL`) is
  admin-only; a demoted admin keeps only grants, a pending or blocked user nothing; an API key acts exactly as its user.
  Files the caller cannot read answer `404 file_not_found` like unknown ids; path and storage checks run before any
  lookup and answer `403` for unknown and foreign alike, so neither leaks existence. Regression tests:
  `tests/api/test_default_deny.py`, `tests/api/test_ownership.py`, `tests/api/test_isolation_*.py`. Workers re-read the
  task user's current rights (`user_auth.current_actor`): an upload checks `upload` (+ `delete` for `replace`) right
  before it writes to Telegram and fails with `forbidden` otherwise, an archive keeps only files the user can still read
  (others count as missing), and a missing, blocked or pending user fails the task. Task views (`GET /api/tasks/{id}`,
  `?ids=`, batches) drop the `file` block when the caller can no longer see that file. `GET /api/shares` lists only the
  caller's links on storages they still manage. Known limits: a finished archive stays downloadable by its builder
  until `UPLOAD_ARCHIVE_TTL`; an upload-only grantee learns that a name exists from `409 conflict` (by design: a drop box must report name clashes).
- Self-registration (`POST /api/auth/register`) is always on and approval-gated: a new account is a `user` with
  `pending=true` and no rights, it cannot sign in (`403 user_pending` after the right password; token, refresh and API key checks
  reject pending users next to blocked ones, `user_auth.check_active`) until an admin or root approves it
  (flows/users.md, "Registration"). Logins are case-insensitive (`ux_users_login_lower`). Telegram sessions (`/api/telegram`) are root-only.
- Registration abuse layers, cheapest first: a stateless proof-of-work challenge (HMAC-signed with a key derived from
  `APP_SECRET_KEY`, single use in Redis), then the per-IP limit `REGISTER_IP`, then the DB-counted cap
  `APP_MAX_PENDING_USERS` (works without Redis), argon2 and the insert. A body without a valid proof-of-work never
  reaches the rate limits or the password hash.
- Registration does not reveal whether a login exists: a new login, a login of any existing account (any role or state,
  pending ones included, the configured `ROOT_LOGIN` in any case) and a full pending queue all answer the same
  `202 {"status": "pending"}`. Every path consumes the proof-of-work, counts pending users, runs argon2 and looks the login
  up; only a new login is inserted (a taken one changes nothing, a pending user's password is never overwritten; the
  reason is logged server-side). The residual difference is one `INSERT` + commit (well under a millisecond next to
  argon2). The person registering learns nothing until an admin approves and they can sign in.
- Sign-in answers `401 invalid_credentials` for a wrong password whatever the account state (unknown, blocked,
  pending): `403 user_pending` comes only after the right password, and unknown logins lock like real ones.
- Sign-in is limited per IP and per login (rate limiting, below) on top of the account lockout.
- Account lockout: after `JWT_MAX_FAILED_LOGINS` (5) wrong passwords in a row, sign-in to that account is closed for
  `JWT_LOCK_MINUTES` (15) min (`429 account_locked`) from any IP, the owner's included. Cookies and
  API keys already issued keep working, an API restart does not lift the lock. That is why **in prod `ROOT_LOGIN` must be a non-obvious login,
  not `root`/`admin`**: anyone who knows the login can lock root again every 15 min with five attempts. To lift it earlier:
  change `ROOT_LOGIN` in `.env` and restart the API (root is renamed, the login is synced at startup) or run
  `UPDATE users SET locked_until = NULL WHERE role = 'root'`. The API logs a `WARNING` at every start while `ROOT_LOGIN` is `root`
  or `admin` (any case). The failure counter is incremented atomically (`UPDATE … RETURNING`,
  `UserRepository.add_failed_login`), so parallel wrong passwords all count. Rotating `ROOT_PASSWORD` revokes root's
  sessions and deletes root's API keys, like any other password change.
- The lockout does not reveal which logins exist: wrong passwords for an unknown login are counted in Redis
  (`rate_limit:signin_fail:{sha256(lower(login))}`, redis.md) and lock the same way after `JWT_MAX_FAILED_LOGINS`
  (`429 account_locked` with `retry_after`), and a locked sign-in still runs argon2 (against a dummy hash), so locked and
  unlocked, known and unknown answers take the same time. Known limits: the unknown-login counter expires 24 h after the
  last failure (a real user's counter lives until a successful sign-in), and if Redis is down unknown logins just get `401`
  (fail open).
- `user` accounts cannot create or delete storages: every storage is a channel of the single Telegram account, so each account gets
  one personal storage on approval, and only admins (under `STORAGE_CREATE_USER`) create more (flows/storages.md).
- The port is published only on `127.0.0.1`. Postgres and ClamAV are not exposed.

## Rate limiting

- Redis, sliding window (request log): one Lua script `RATE_LIMIT_SCRIPT` (`infrastructure/cache/limits.py`,
  `RateLimitStore`) keeps a sorted set per key with the Redis time (`TIME`) of every accepted request. Entries older than the window
  are removed, rejected requests are not recorded, `Retry-After` is when the oldest entry leaves the window. A key of another
  type (for example, an old counter) is replaced. Keys are `{REDIS_PREFIX}:rate_limit:{scope}:{ip|user}:{id}` (redis.md).
- In code (`src/api/dependencies/rate_limit.py`): the dependencies `rate_limit_by_ip(scope, rule)` /
  `rate_limit_by_user(scope, rule)` (the user is `actor.user_id`, so requests with `X-API-Key` count towards the
  key owner together with their cookies) or `RateLimiter.hit` for keys from the body (sign-in uses the lowercased login).
  `rate_limit_api` is the shared rule `API_USER`.
- Rules are `RateLimitRule(limit, window)` in `RateLimitSettings` (`src/config/models/rate_limit.py`), variables
  `RATE_LIMIT_<RULE>__LIMIT` and `RATE_LIMIT_<RULE>__WINDOW` (set as a pair: one without the other fails startup).
  Switch everything off: `RATE_LIMIT_ENABLED=false`.
- Exceeding a limit gives `429 rate_limited`, body `{"error": {"code": "rate_limited", "message": ..., "retry_after": N}}` and the
  header `Retry-After: N` (seconds, ≥ 1). If Redis is down, the request passes (fail open, logged as
  `Rate limit check failed`); the account lockout keeps working.
- Endpoint limits are set in the routes (or when the router is included in `endpoints.py`), values are `RATE_LIMIT_*`.

| Rule | Default | Key | Where |
|---|---|---|---|
| `SIGNIN_IP` | 20 / 60 s | IP | `POST /api/auth/signin` |
| `SIGNIN_LOGIN` | 10 / 900 s | login | `POST /api/auth/signin` (`RateLimiter.hit` from the body) |
| `SIGNIN_LOGIN` | 10 / 900 s | user | `POST /api/auth/password`, every attempt counts, checked before argon2 (separate counter: it never blocks sign-in) |
| `REGISTER_IP` | 5 / 3600 s | IP | `POST /api/auth/register`, checked after the proof-of-work (`RateLimiter.hit`) |
| `REGISTER_CHALLENGE_IP` | 30 / 60 s | IP | `GET /api/auth/register/challenge` |
| `REFRESH_IP` | 60 / 60 s | IP | `POST /api/auth/refresh`, `POST /api/auth/logout` (separate counters) |
| `HEALTH_IP` | 120 / 60 s | IP | `GET /api/health` |
| `TELEGRAM_LOGIN_USER` | 10 / 600 s | user | `POST /api/telegram/{session}/qr`, `/code`, `/sign-in`, `/password` |
| `UPLOAD_USER` | 300 / 60 s | user | `POST /api/uploads`, `/uploads/from-url`, `/uploads/sessions`, every `PUT /uploads/sessions/{id}` (shared counter; 429 before the body is read) |
| `UPLOAD_BATCH_USER` | 30 / 60 s | user | `POST /api/uploads/batch` |
| `TELEGRAM_SEND_MINUTE_USER` | 15 / 60 s | user (except root) | Telegram messages (parts of big files count each): taken when a file is ready to go to Telegram; over it the upload is accepted and waits on the server (`waiting.code = send_quota`), never `429` (flows/uploads.md, "Telegram send quota") |
| `TELEGRAM_SEND_DAY_USER` | 1000 / 86400 s | user (except root) | the same, per day |
| guard `daily_upload_gb` | 50 GB / 86400 s | user (admins and root exempt; public uploads count against the link creator) | accepted upload bytes, `429 daily_upload_limit` (flows/uploads.md "Daily upload volume"); set by root with `PATCH /api/telegram/guard/config`, not `RATE_LIMIT_*` |
| `TELEGRAM_WRITE_USER` | 60 / 600 s | user (except root, like the send quota) | one shared budget for every other Telegram write a user triggers: `PATCH /api/storages/{id}` (title/about), `PUT`/`DELETE /api/storages/{id}/photo`, `DELETE /api/storages/{id}` (channel delete), `POST /api/storages/{id}/clear`, `DELETE /api/files/{id}`, `DELETE /api/folders` (`rate_limit_telegram_write`) |
| `INVITE_USER` | 20 / 3600 s | user | `PUT /api/storages/{id}/grants` (invitations by login, flows/storages.md "Invitations") |
| `STORAGE_CREATE_USER` | 5 / 3600 s | user | `POST /api/storages` (each one is a new Telegram channel; Telegram bans frequent channel creation) |
| `ARCHIVE_USER` | 30 / 3600 s | user | `POST /api/folders/archive`, `/folders/archive/selection` |
| `PREVIEWS_BACKFILL_USER` | 3 / 3600 s | user | `POST /api/files/previews/backfill` |
| `TASK_CLEAR_USER` | 30 / 60 s | user | `DELETE /api/tasks` (clear finished tasks) |
| `PREVIEWS_CLEAR_USER` | 3 / 3600 s | user | `DELETE /api/files/previews` |
| `FILE_READ_USER` | 3000 / 60 s | user | `GET /api/files/{id}/download`, `/files/{id}/thumb`, `/tasks/{id}/archive`, instead of the shared rule, so that the grid of a big folder does not hit 429 |
| `SHARE_IP` | 600 / 60 s | IP | every `/api/public/shares/{token}/*` route |
| `SHARE_UPLOAD_IP` | 60 / 60 s | IP | `POST /api/public/shares/{token}/uploads`, on top of `SHARE_IP` |
| `SHARE_ARCHIVE_IP` | 10 / 3600 s | IP | `POST /api/public/shares/{token}/archives`, on top of `SHARE_IP` |
| `SHARE_UNLOCK_IP` | 10 / 60 s | IP | `POST /api/public/shares/{token}/unlock` (every attempt counts) |
| `DAV_USER` | 3000 / 60 s | user | every authenticated `/dav/…` request (flows/webdav.md) |
| `DAV_PASSWORD_USER` | 60 / 600 s | user | `GET`/`POST /api/webdav/drives/{id}/password` |
| `API_USER` | 1200 / 60 s | user | every other signed-in endpoint (routers users, telegram, settings, storages, folders, uploads/tasks, files; `GET /api/account`; `/auth/logout/all`, `/auth/sessions*`, `/auth/password`), on top of their own rules |

Wrong share-link passwords also back off exponentially (`RateLimiter.wait`/`back_off`, `RateLimitStore.backoff`): per IP
and per link (`sha256(token)`) a failure counter lives 1 h; after `RATE_LIMIT_SHARE_UNLOCK_FREE` (5) free failures each
further one locks the next attempt for `2^(n-5)` s, capped at `SHARE_UNLOCK_LINK_MAX_DELAY` (60 s) per link and
`SHARE_UNLOCK_IP_MAX_DELAY` (3600 s) per IP. A locked attempt answers `429 rate_limited` with `retry_after` before the
password is checked. The per-link cap is short on purpose: a stranger with the token can slow real visitors by at most
a minute instead of locking the link (the old fixed per-link window), while guessing stays at about one try per minute
per link plus the per-IP limits; passwords of new links need at least 8 characters.

Public downloads and archive downloads hold one of `RATE_LIMIT_SHARE_LINK_STREAMS` (4) slots per link while they talk to Telegram
and stream (Redis zset `share_streams:{link}`, members refreshed every second and expiring after 5 s, so a dead process
frees its slots): more at once answer `429 rate_limited` (`retry_after` 5). All public uploads count against the
creator's Telegram send quota, also when the creator is root (`UploadService._send_rules(public=True)`), so an
anonymous drop box cannot spend the account's send budget unchecked. Thumbnails take no slot, like
`/api/files/{id}/thumb` in the app: a listing shows dozens of them at once, so a slot each starved them and the full-size
preview into `429`s; they are small, encrypted ones come from the DB, Telegram ones from the Redis cache or through the
account-wide download lease of the Telegram guard, and `SHARE_IP` still limits each IP.

Argon2 (sign-in, registration, password changes, share unlock) runs on its own bounded pool
(`security/hashing._pool`, half the CPUs, at least 2 threads), so a flood of sign-ins from many `/64`s queues there
instead of starving the default thread pool used by Pillow probing and other `to_thread` work.

The client IP is `request.client.host`; IP limits key IPv6 clients by their `/64` network (one end site usually owns a
whole `/64`, so per-address keys would be free to rotate) and IPv4-mapped IPv6 (`::ffff:a.b.c.d`) as the IPv4 address
(`rate_limit.ip_bucket`). Sessions still store the full address. uvicorn takes it from `X-Forwarded-For` only from the addresses in
`FORWARDED_ALLOW_IPS` (`127.0.0.1` in the image). `docker-compose.prod.yml` defaults it to the fixed subnets of the
backend network and `tcloud-edge` (`172.31.251.0/24,172.31.250.0/24`), where the frontend nginx and the TLS edge live; **never `*`**: otherwise a client forges its IP through `X-Forwarded-For`
and bypasses the IP limits. Until it is set, all clients behind the proxy share one IP (IP limits are shared by everyone).

Wrong WebDAV drive passwords (Basic auth on `/dav/…`) back off the same way per IP and per login
(`sha256(lower(login))`): `RATE_LIMIT_DAV_AUTH_FREE` (5) free failures, then `2^(n-5)` s capped at
`DAV_AUTH_IP_MAX_DELAY` (3600 s) and `DAV_AUTH_LOGIN_MAX_DELAY` (900 s); the comparison is constant-time and runs for
unknown drives and logins too. This is the only brute-force protection for drives: the nginx layers do not limit Basic
auth (flows/webdav.md "Security").

## Files

Files are never executed and never opened by anything except validating decoders and ClamAV.
The honest limit: ClamAV catches the known and the typical, not everything. That is why whatever cannot be checked is rejected by default.

Media and any other files are accepted, including executables, scripts and installers (exe, dmg, sh, apk…):
there is no list of forbidden types. The protection against them is that non-media is never opened in a browser on our address
("Downloads") and ClamAV. The checks in order:

1. The type is detected by magic bytes (`filetype`); the extension and `Content-Type` are ignored.
2. Media is checked by a decoder: Pillow (`verify` + `load`, a pixel limit against decompression bombs),
   ffprobe in a subprocess without a shell, with a timeout and `-protocol_whitelist file` (the ffmpeg preview too, before `-i`):
   an HLS playlist or concat inside a file cannot make the decoder go to the network. Video/audio are told apart by streams, not by container.
3. The extension must match the real type (`extension_mismatch`): media only with a media extension,
   non-media cannot be called `.jpg`/`.mp4`/… (otherwise Telegram would show it as a photo or video).
4. ClamAV (`clamd INSTREAM`) with the strict `docker/clamd.conf`: `AlertExceedsMax` (without it a file that hits a limit
   passes unchecked), `AlertEncrypted`, `AlertOLE2Macros`, `AlertBrokenExecutables`, `DetectPUA`, `HeuristicAlerts`,
   `MaxRecursion 16`, `MaxFiles 10000`, `MaxScanTime` 30 min, `MaxFileSize` = the ClamAV ceiling of 2147483645 bytes,
   `MaxScanSize`/`StreamMaxLength 4000M`. A virus, PUA or broken executable → `infected`.
   Encrypted content, Office with macros, a content limit exceeded → `unscannable` (see integrations.md).
   A file bigger than `CLAMAV_MAX_FILE_SIZE` (= `MaxFileSize`) cannot be checked by ClamAV at all: it is not sent to clamd and
   is accepted with the warning `too_big_to_scan` even without `allow_unscannable` (the owner's decision; the honest limit is that
   such files pass only the type check and decoders). Downloading non-media stays sandboxed ("Downloads"). ClamAV down → the upload
   is rejected (fail-closed), after `UPLOAD_RETRIES` retries, since ClamAV may simply be restarting.
5. `allow_unscannable=true` on an upload accepts `unscannable` with a warning in the task. It does not let viruses through:
   a matched signature wins over heuristics (`HeuristicScanPrecedence no`).
   `allow_unscannable` and `skip_scan` are admin/root only (`403 scan_bypass_forbidden` for `user`, whose `uploads.allow_unscannable`
   setting is ignored), since self-registered users can now upload into their own storages.
   `skip_scan=true` (admin/root, own upload) or root's `uploads.antivirus=false` (everyone) skip ClamAV entirely (owner's decision);
   the task carries the warning `scan_skipped`, the type check and decoders remain.
6. Temp files: random names, mode `0600`, deleted on every outcome; the user's file name never reaches the file system,
   only its extension (Telethon decides photo vs document by it) and only if it is short and simple
   (`[a-z0-9]{1,16}` after lowercasing, `temp.SUFFIX`), otherwise a name without an extension: a long or
   unusual extension does not break the file name on disk.
7. Numbers from the request are bounded so they never cause a 500: at most 19 digits per bound in `Range` (otherwise `416 bad_range`),
   search `size_min`/`size_max` ≤ 2⁶³−1 (otherwise `422`).

## Request body size

FastAPI reads a JSON body in full before the sign-in and rate limit dependencies, so without a cap an anonymous request to
`/api/auth/signin` could push gigabytes into API memory. `BodyLimitMiddleware` (`src/api/middleware/body_limit.py`)
answers `413 body_too_large` (`{"error": {"code": "body_too_large", "message", "limit"}}`) before routing and sign-in:

- `Content-Length` above `APP_MAX_BODY_SIZE` (1 MiB): at once, the body is not read;
- a body without `Content-Length` (chunked): bytes are counted while reading, on overflow the same `413` is sent, and
  the app receives `http.disconnect` and reads or answers nothing more.

Exceptions are the endpoints that stream the body to disk with their own limits (`STREAMING`): `POST /api/uploads`
(`uploads.max_file_size`), `PUT /api/uploads/sessions/{id}` (`UPLOAD_CHUNK_SIZE`), `PUT /api/storages/{id}/photo`
(the Telegram photo limit). The test `test_only_body_streaming_routes_are_exempt` keeps this list equal to the streaming endpoints.
The biggest JSON body is `POST /api/folders/archive/selection` with `UPLOAD_ARCHIVE_MAX_ITEMS` long paths; if
thousands of folders with paths near 1024 characters are selected, raise `APP_MAX_BODY_SIZE`. The frontend nginx sets
`client_max_body_size 1m` for `/api/` separately, except for the same streaming endpoints.

## Temp files: quotas

Upload bodies sit on the shared `tmp` volume, and one user could fill it (many chunked sessions without
chunks, big `size` values). So, on top of the global `UPLOAD_MIN_FREE_DISK_MB`, every user except root has:

- `UPLOAD_USER_MAX_SESSIONS` (10) open chunked sessions → `429 too_many_upload_sessions`;
- `UPLOAD_USER_DISK_QUOTA_MB` (51200) of bytes in temp files (live sessions in full + the full size of their tasks until
  they finish, `disk:usage`, including ready archives until they expire) → `507 temp_quota_exceeded` (like `insufficient_storage`:
  space ran out, but the user's own); archives are checked too;
- a short life for an abandoned session: `UPLOAD_SESSION_IDLE_TTL` (1 h) without chunks, `UPLOAD_SESSION_TTL` (24 h) at most;
- root and admin cancel the sessions of the users they manage (`DELETE /api/uploads/sessions/{id}`), blocking and deleting
  a user cancels all their sessions and unfinished tasks.

Details in flows/uploads.md, "From a device in chunks".

## CSRF and headers

- `OriginCheckMiddleware`: POST/PUT/PATCH/DELETE with an `Origin` header whose host does not match the request `Host` and
  which is not in `APP_ALLOWED_ORIGINS` get `403 cross_site_request`. Requests without `Origin` (scripts, curl) pass.
  If the proxy changes `Host`, add the external address to `APP_ALLOWED_ORIGINS`. Together with `SameSite=lax` this closes
  CSRF on cookies.
- `SecurityHeadersMiddleware` on every response: `nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `X-Robots-Tag: noindex, nofollow`,
  COOP/CORP, `Permissions-Policy`; CSP `default-src 'none'` and `Cache-Control: no-store` unless the route set its own
  (except the Swagger paths, `settings.app.docs_paths`, since Swagger would not load otherwise); HSTS with `JWT_SECURE=true`.

## CORS (frontend)

- Deployment layout: the frontend on `site.com`, the backend on `site.com/api`. That is one origin, the browser needs no CORS,
  `APP_ALLOWED_ORIGINS` is empty. The proxy sends `/api/*` to the backend and keeps `Host`. Swagger (`APP_DOCS_URL`,
  `APP_REDOC_URL`, `APP_OPENAPI_URL`, by default `/docs`, `/redoc`, `/openapi.json`) is disabled in the prod compose with empty
  values (empty means no route) and is not published through the proxy (deployment.md).
- `CORSMiddleware` (in `main.py`, the outermost one, as in nextgate) is configured by `APP_ALLOWED_ORIGINS`,
  `APP_IS_ALLOWED_CREDENTIALS`, `APP_ALLOWED_METHODS`, `APP_ALLOWED_HEADERS`. It is needed for the frontend dev server on another
  port (`["http://localhost:3000"]`). The list is empty by default: foreign browser JS cannot see responses.
  `OriginCheckMiddleware` lets the same list through, so the frontend address is added in one place.
- Headers exposed to the frontend (`APP_EXPOSED_HEADERS`): `Accept-Ranges`, `Content-Disposition`, `Content-Range`, `Retry-After`, `Upload-Offset`.
- The frontend must be on the same site (for example `app.example.com` and `api.example.com`): `SameSite=lax` cookies and
  `Cross-Origin-Resource-Policy: same-site` do not work across different sites. Another site would need `JWT_SAME_SITE=none`
  (only with `JWT_SECURE=true`) and a CORP change; that weakens protection and is a separate decision.
- fetch with cookies: `credentials: "include"`.

## Downloads

Download only: anything that is not a photo, video, audio or GIF reaches the browser as a file, and nothing is executed or
shown on the tcloud address.

- `GET /api/files/{uuid}/download` (both `200` and `206` with `Range`) always sends `X-Content-Type-Options: nosniff` and
  `Content-Security-Policy: sandbox`. Non-media (`kind = document`, any stored MIME, including `text/html`,
  `image/svg+xml`, `application/pdf`, `.exe`) gets `Content-Type: application/octet-stream` and
  `Content-Disposition: attachment; filename*=UTF-8''…` (RFC 5987). HTML, SVG, JS, XML or PDF will not open inline and
  will not run a script. Media is `inline` with its own MIME (it comes from the decoder: only JPEG/PNG/WebP/HEIC/GIF and audio/video from
  the list; SVG is never media), also with `nosniff` and `sandbox`.
- `GET /api/tasks/{id}/archive`: `attachment`, the archive MIME, `nosniff`, `Content-Security-Policy: sandbox`.
- `/thumb` and `/storages/{id}/photo` serve only JPEG that we got from Telegram or made ourselves, with `nosniff`.

## Public share links

Links give people without an account access to a storage, folder or file (flows/shares.md). Threat model and answers:

- Token guessing: `secrets.token_urlsafe(32)` (256 bits), only its SHA-256 is stored (`UNIQUE token_hash`), so a DB leak
  does not give working links; the token is shown once. Plain SHA-256 is enough for a 256-bit random value (no HMAC/argon2 needed).
- Probing: unknown, expired, revoked, used-up upload-only and orphaned links answer the same `404 share_not_found`; all public routes
  are limited per IP (`SHARE_IP`).
- Stale rights: the link is checked in the DB on every request, including that its creator is active and still owner/admin/root.
  Blocking, demoting, deleting the creator, revoking the link or deleting its target take effect on the next request.
- Password brute force: argon2 hash; at least 8 characters for new or changed passwords (unlock accepts any length,
  so older short passwords keep working); attempts limited per IP (`SHARE_UNLOCK_IP`) and backed off exponentially per
  IP and per link ("Rate limiting"). The unlock cookie is an
  HMAC bound to the link id and the current password hash, HttpOnly, `SameSite=Strict`, `Path` = the link's API path, 1 h; changing
  the password or deleting the link invalidates it; a malformed cookie (non-ASCII digits, oversized expiry) is just
invalid. Passwords are never logged; tokens are replaced by `***` in every log line, uvicorn access log included
(`logger.setup.redact`, a loguru patcher over `/public/shares/<token>`). The edge Nginx access logs of `tcloud-nginx`
and `tcloud-frontend` (`/s/<token>`, `/api/public/shares/<token>`) are outside the backend and must be configured there.
Only admins, root and the storage owner manage links; a demoted creator loses that too.
- Escaping the subtree: relative paths are validated segment by segment (`check_segment`) and appended to the link folder;
  file requests check the file row is the link's file or below its folder before any access check, so ids of other files,
in any storage, answer the same `404 file_not_found` (no existence oracle). Downloads are not limited: a view link
works until it expires or is revoked, so revoke links that should stop working.
- Name disclosure in drop boxes: upload-only links cannot list, download or get thumbnails, uploads never replace
  (`keep_both`) and answer only `{status, size}`. A collision with an upload running at the same moment answers
  `409 upload_in_progress` without the path; it tells the uploader only that someone is uploading that very name right now.
- Who may publish: only admins, root and users with `can_share` (set by an admin at approval or later) create or edit
  links (`403 share_not_allowed`); links made before the flag was taken away keep working until they are revoked.
- Load on the single Telegram account: at most `SHARE_LINK_STREAMS` downloads/archive downloads per link at once (thumbnails are bounded by `SHARE_IP` and the guard's download lease), public
  uploads always count against the send quota ("Rate limiting"). Public archives: one unfinished archive per link,
  `SHARE_ARCHIVE_IP` per IP, the usual `UPLOAD_ARCHIVE_MAX_*` caps and the creator's temp quota.
- Public archives (flows/shares.md "Archives"): the task is the creator's and carries `share_id`; the public routes serve
  it only to the same link (another token, even of the same folder, gets `404 task_not_found`) and only after the
  usual link resolution and unlock cookie. Selections are confined like downloads (relative paths through
  `check_segment`, file ids checked with `Share.holds` before anything else). Revoking or closing a link cancels its
  unfinished archives and deletes finished files; expiry or loss of the creator's rights cancels a running build at
  the next worker check (≤ 5 s). Residual risk: a finished archive of an expired link stays on disk (unreachable for
  the public) until `UPLOAD_ARCHIVE_TTL`; root-created links are exempt from the temp quota, so each such link can hold
  one archive of up to `UPLOAD_ARCHIVE_MAX_SIZE_MB` at a time (`UPLOAD_MIN_FREE_DISK_MB` still guards the disk).
- Abuse of uploads: antivirus is forced (`force_scan`, root's `uploads.antivirus=false` and admin bypasses do not apply), files above
  the ClamAV limit are refused, `max_file_size`/`max_upload_bytes` are enforced by atomic SQL, `SHARE_UPLOAD_IP`, plus the
  creator's temp quota and Telegram send quota (the task is the creator's). Residual risk: root is exempt from temp
  quotas, so a slow upload through a root-created link without `max_upload_bytes` holds its declared size in the disk
  budget while it trickles; set `max_upload_bytes`/`max_file_size` on drop boxes and a body timeout on the edge.
- Leaking via Referer, caches and search engines: `Referrer-Policy: no-referrer`, `X-Robots-Tag: noindex, nofollow`,
  `Cache-Control: no-store` for JSON and `private, no-cache` for bodies. Downloads keep the sandboxed rules ("Downloads").
- Responses never contain owner logins, storage ids or Telegram details. The token is in the page URL `/s/<token>`, so
  anyone with the URL has the link: that is the design; use a password or expiry for sensitive data.

## Outgoing requests (URLs and webhooks)

- Downloads by URL accept only an identity body: any `Content-Encoding` other than empty/`identity` fails the task
  with `download_failed` before a byte is decoded (a nested gzip bomb would otherwise inflate in memory).
  Site-local IPv6 (`fec0::/10`, deprecated but still routed in some networks) counts as private.
- Only `http`/`https`. A webhook address (`callback_url` and the `uploads.webhook_url` setting) is checked already on input:
  an IP literal of a non-public address is `422 unsafe_url` at once (`integrations/web.check_webhook`).
- DNS is resolved once, **all** addresses must be public (`is_global`): no localhost, LAN, link-local,
  CGNAT, cloud metadata, IPv4-mapped IPv6. For IPv6 with an embedded IPv4 (IPv4-compatible `::/96`, NAT64
  `64:ff9b::/96` and `64:ff9b:1::/48`, `EMBEDDED_V4`) the IPv4 from the low 32 bits goes through the same check
  (`is_global`, not multicast): behind DNS64 public sites resolve to `64:ff9b::a.b.c.d` and stay reachable, while
  `64:ff9b::7f00:1` (127.0.0.1) or `64:ff9b::a9fe:a9fe` (cloud metadata) are rejected. 6to4 `2002::/16`
  and Teredo `2001::/32` are rejected entirely (already not `is_global`). The connection goes to the checked IP, Host and SNI stay the original ones:
  DNS rebinding between the check and the request is impossible.
- Ports: only 80, 443 and ≥ 1024 (`check_scheme`, for both URLs and webhooks), otherwise `422 unsafe_url`, so nobody can
  knock on SSH, SMTP and other system services of other hosts.
- URL downloads send `Accept-Encoding: identity`: we do not ask for a compressed body, and the size limit is counted
  on decompressed bytes anyway.
- At most 5 redirects, each checked again. Proxies from the environment are ignored.
- Timeouts, a hard size limit while reading.
- A refused or dropped connection, a TLS error, a timeout, an invalid `Location` or a 3xx without `Location` fails a URL
  upload with `download_failed`. For httpx errors the message names only the error type, never the URL or the address.
- A webhook is signed with the user's key: `X-Tcloud-Signature: sha256=HMAC(HKDF(APP_SECRET_KEY, "tcloud-webhook:{user_id}"), "{timestamp}." + body)`,
  `X-Tcloud-Timestamp` is the send time (Unix seconds, fresh on every attempt), the owner is in `X-Tcloud-User`; the key is at
  `GET /api/account/webhook-secret`. Receivers reject timestamps more than 5 min away and repeated signatures
  (background-tasks.md, "Verifying the signature").

## Torrents

The BitTorrent daemon (aria2) runs in its own container on its own networks without access to `tcloud_default`
(trackers, DHT and web seeds can point at internal addresses), its RPC is reachable only from `worker-download`
over an internal network with `TORRENT_RPC_SECRET`, `make torrent-firewall` keeps it off LAN, loopback and the host, seeding stops when the download completes, file names are
sanitized and every finished file is checked to be inside its task directory. Details and residual risks:
flows/torrents.md "Security and isolation".

## Container and secrets

- The app runs as `appuser` (uid 1000), read-only rootfs, writes go only to the volumes `session`, `tmp` and the tmpfs `/tmp`.
  Every prod service drops all capabilities (datastores get back only what their entrypoint needs) and has
  `no-new-privileges`; images are pinned by digest (deployment.md, "Least privilege and container hardening").
- Least privilege: the app connects to Postgres as a DML-only role (migrations run as the owner in the one-shot `migrate`),
  to Redis as an ACL user limited to `tcloud:*` without `@dangerous` commands, to RabbitMQ as a user without tags on vhost `/`.
  A SQL injection could not run DDL or `COPY … TO PROGRAM`, a Redis compromise of the app could not `FLUSHALL` or `CONFIG SET`.
- Port 8000 is not published in prod, so host-local processes cannot reach the API with a forged `X-Forwarded-For`
  through the bridge gateway (it is inside `FORWARDED_ALLOW_IPS`); a manual `ssh -L` to the container address still can, keep it for debugging only.
- `.env` and Telegram session files are not committed and do not get into the image (`.dockerignore`: `.env*`, `data/`, `*.session*`);
  `make env` sets `.env` to mode `0600`. Every session file is as good as the account password: mode `0600`,
  sign-in and sign-out only through `/api/telegram` and only for root, the 2FA password is never logged or stored (flows/auth.md).
- loguru is configured with `diagnose=False`: tracebacks carry no variable values, otherwise passwords and keys would end up there.
- An unknown login at sign-in is logged only as `sha256:` + 12 hex characters (a typo in the login is often
  the password), a webhook only as `scheme://host`, without path and query (they may hold tokens).
- Secret lengths are checked when settings load: `APP_SECRET_KEY` ≥ 32 characters, `ROOT_PASSWORD` ≥ 12, otherwise
  the API and workers do not start (`src/config/models/app.py`, `root.py`). `make env` generates both with a margin
  (43 and 24 characters). Values are hidden in settings validation errors (`hide_input_in_errors` in `src/config/base.py`).
- RabbitMQ and Redis have no exposed ports and use passwords (`make env`); Redis holds only task statuses, not files.
  The Flower broker URL and basic auth are passed in the environment (`CELERY_BROKER_URL`, `FLOWER_BASIC_AUTH`), not in arguments.
- Dependencies are locked in `uv.lock`, `pip-audit` runs in `make check` and in CI. `CVE-2026-137940` (Pillow `ImageMath`, not used here, no fixed release yet) is ignored; drop the ignore after updating Pillow.
- Files with `encrypt=false` and media (`send_as=media`) sit in the channels as plaintext, so the channels must be private (no username);
  this is checked when connecting from `.env`.

## File encryption

On by default for every upload with `send_as=file`; `send_as=media` without an explicit `encrypt` goes as plaintext,
`encrypt=false` turns it off (flows/uploads.md). It protects against a leak of the Telegram channel or account,
but not against someone who has the server and `.env`: the key is there, and the type checks and ClamAV run on the plaintext file.

- `APP_ENCRYPTION_KEY` is 32 bytes in base64 (`make env` generates it). A wrong format stops the app from starting; empty means
  encryption is off (`503 encryption_unavailable`). The key is never logged. Losing or changing the key makes encrypted
  files unreadable: keep a copy separately; there is no rotation. What to back up and how, and what is lost without each part:
  [deployment.md, "Backups and restore"](deployment.md#backups-and-restore).
- Every file has its own random key (DEK), stored only wrapped by the server key (AES-256-GCM).
- File layout: a 71-byte header (`TCE1`, nonce and the wrapped DEK, a 7-byte random nonce prefix), then blocks of 64 KiB
  of plaintext, each AES-256-GCM with a 16-byte tag. A block nonce = prefix + block number (4 bytes) + a last-block
  flag: reordering, substituting and truncating blocks are detected. Code: `infrastructure/security/encryption.py`.
- The header is both at the start of the file in Telegram and in `files.encryption_header`, so the file can be decrypted without
  the DB (future restore from Telegram).
- In Telegram the name is `{uuid}.bin`, without previews or media attributes; the real name, MIME and `sha256` of the plaintext file live only in
  the DB. `sha256` lets one tell from the DB that two files are identical (the owner's decision).
- A file bigger than one Telegram message (flows/uploads.md, "Big files in parts") is encrypted the same way as a whole, with one
  DEK and one stream, and cut **at block boundaries** (64 KiB + 16-byte tag) when sent: part 0 holds the header and
  the first blocks, the next ones only blocks, named `{uuid}.part{N}.bin` in Telegram. A block nonce contains its number within the whole
  file, so any part can be decrypted alone with the header from the DB and its `offset` (that is how `Range` works), and
  reordering parts breaks the tags. A truncated part is caught by comparing its size with `file_parts.size`, the end of the file by the
  last-block flag.
- Old files are not re-encrypted.
- Previews of encrypted photos, GIFs and videos (≤ 320 px JPEG) are made on the server from the plaintext file and stored only in the DB
  (`files.thumbnail`): `nonce (12 bytes) + AES-256-GCM` with the same file DEK, a random nonce and AAD `TCE1-thumbnail`
  (it does not overlap with the body blocks). The preview never goes to Telegram; it cannot be opened without the server key.
