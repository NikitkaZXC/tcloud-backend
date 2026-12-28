# WebDAV drives

Every storage (Telegram channel) is a separate network drive at `https://<domain>/dav/<name>/`. A user mounts it in
macOS Finder, Windows Explorer, davfs2, rclone and other WebDAV clients and reads and writes files with their normal
web rights. Code: `src/api/routes/webdav.py` (protocol, XML, auth), `src/application/services/webdav.py`
(`WebdavService`), `src/application/services/drive.py` (drive names and passwords), migration `0021`.

## Switch

Root's setting `webdav.enabled` (default `true`, flows/settings.md) turns drives on or off for the whole system. It is
read from root's settings on every request (router dependencies `dav_enabled` and `webdav_enabled` in
`routes/webdav.py`, `WebdavService.check_enabled`), so a change takes effect at once. Off:

- every request under `/dav` (all methods, `OPTIONS` too, with or without valid credentials) answers the plain
  `404` of an unknown route (`http_error`), with no `DAV`, `Allow` or `WWW-Authenticate` headers;
- `/api/webdav/drives` and both password routes answer `404 webdav_disabled`;
- `GET /api/account` → `webdav_enabled: false` for every user, so the web UI hides drives.

Nothing is deleted: `storages.dav_name` and `webdav_credentials` stay, new storages and grants still get passwords, and
switching back on restores every drive with the same passwords.

## Why our own implementation

Owner decision: read and write from the start, served by the API process, no compiled packages.

| | WsgiDAV | own handler on Starlette/FastAPI (chosen) |
|---|---|---|
| Server model | WSGI, synchronous: a provider returns file-like objects (`get_content`, `begin_write`) | ASGI, async end to end |
| Reading from Telegram | every GET would block a thread and bridge back into the Telethon event loop of the API | `FileService.body` streams pieces from Telegram as an async iterator, the same code as `/api/files/{id}/download` |
| Writing | the provider gets a sync file object; our upload path is an async iterator into `UploadService.upload` | `request.stream()` goes straight into `UploadService.upload` (disk budget, quotas, encryption, big files, antivirus, Telegram send quota) |
| Auth, rights, limits | its own domain controller and lock manager (in-memory or shelve) | our DB rights per request, Redis locks and rate limits shared with the rest of the API |
| Mounting | needs a WSGI bridge (Starlette's `WSGIMiddleware` is a thin compatibility layer) | a normal router (`dav_router`) |

The protocol surface a drive needs is small (RFC 4918 class 1 and 2: `OPTIONS`, `PROPFIND` depth 0/1, `GET`/`HEAD`
with `Range`, `PUT`, `MKCOL`, `DELETE`, `MOVE`, `LOCK`/`UNLOCK`, a no-op `PROPPATCH`), so about 500 lines of our code
replace a framework whose storage model does not fit async Telegram streaming. XML is parsed with the standard
`xml.etree.ElementTree` (pure Python, Expat). A body must be UTF-8 (a BOM is fine): one that does not decode or has a
zero byte (UTF-16, UTF-32) is rejected with `400`, and so is any body with `<!DOCTYPE` or `<!ENTITY`. The parser gets
the same decoded text that was checked and ignores the `encoding` of the XML declaration, so no other encoding can hide
a DTD and entity expansion attacks never reach the parser. Bodies other than `PUT` stay under `APP_MAX_BODY_SIZE`.

## Drive names and URLs

`storages.dav_name` (unique, migration `0021`) is a slug of the channel title: NFC, lowercase, every run of characters
other than letters, digits, `_`, `.` and `-` becomes `-`, at most 64 characters, `storage` if nothing is left, `-2`, `-3`…
on a clash. It is assigned once (storage create, or the first `GET /api/webdav/drives` for older storages and
those from `TELEGRAM_CHATS`; while Telegram cannot give the title, nothing is assigned and a drive without a name stays
out of the list until a later request) and **never
changes**, renaming the channel keeps the old drive name, so mounted drives keep working. The URL is
`/dav/<percent-encoded name>/` (`url` in the drive list); Cyrillic names are allowed. `/dav` and `/dav/` answer
`OPTIONS` and `404` otherwise: always map the full drive URL `https://<domain>/dav/<name>/`. Requests to `/` go to the
web UI (the frontend nginx answers `405` to WebDAV methods there), so a client that probes the site root must be given
the full drive URL.

## Passwords

Every user with access to a storage has their own password for its drive (`webdav_credentials`: `user_id`,
`storage_id`, `secret`; unique per pair; FK `CASCADE` on both). The login is the user's normal login (case-insensitive).

- Created automatically for the creator of a storage (the account for a personal one) and for a user when a grant is created for them (direct grant or an
  accepted invitation), and on the first `GET /api/webdav/drives/{id}/password` (older storages and users).
- Stored encrypted, never hashed only: AES-256-GCM with `APP_ENCRYPTION_KEY` (`security.seal_secret`), the
  associated data binds it to `webdav:{user_id}:{storage_id}`, so a row copied to another user or storage does not
  decrypt. Without `APP_ENCRYPTION_KEY` no password is issued (`503 encryption_unavailable`). Passwords are 32
  random URL-safe characters (`secrets.token_urlsafe(24)`) and never logged.
- `POST /api/webdav/drives/{id}/password` replaces it; the old one stops working at once.

## Who may use a drive

Rights are the user's current web rights, read from the DB on every request (`make_actor`), exactly as for the API:

- root, admin and the storage owner: everything;
- a grantee: what the grants allow (`can_read/can_upload/can_delete`, `recursive` = the folder and below, otherwise only
  files directly in it); folders above a grant are listed so the user can walk down to it (`leads_to_grant`), their
  files are not;
- anything the user cannot see answers `404`; a write the user may not do in a folder they can see answers `403`.

A request is authenticated only when the drive exists, the user exists and is active (not blocked, not pending), the
password matches (constant-time `hmac.compare_digest`; unknown drives and logins compare against random bytes) and the
user can still see the storage. So revoking the last grant, blocking or deleting the user or deleting the storage turns
the same password into `401` on the next request. A grant given back later revives the old password.

```mermaid
flowchart TD
    req["request to /dav/{name}/{path}"] --> on{"root's webdav.enabled?"}
    on -->|no| off["404 (plain, no DAV headers)"]
    on -->|yes| opt{"OPTIONS?"}
    opt -->|yes| dav["200 DAV: 1, 2 (no auth)"]
    opt -->|no| tls{"JWT_SECURE and APP_WEBDAV_REQUIRE_HTTPS<br/>and scheme != https?"}
    tls -->|yes| f403["403 forbidden"]
    tls -->|no| hdr{"Authorization: Basic?"}
    hdr -->|no| chal["401 + WWW-Authenticate: Basic"]
    hdr -->|yes| wait{"backoff lock for IP or login?"}
    wait -->|yes| r429["429 rate_limited + Retry-After"]
    wait -->|no| look["storages.dav_name → users.login → webdav_credentials<br/>open_secret, compare_digest"]
    look --> ok{"match, user active,<br/>storage still visible?"}
    ok -->|no| fail["back_off(IP, login)"] --> chal
    ok -->|yes| lim["DAV_USER rate limit"] --> handler["method handler with the user's Actor"]
```

## Methods

| Method | What happens |
|---|---|
| `OPTIONS` | `DAV: 1, 2`, `Allow`, `MS-Author-Via: DAV`; no auth |
| `PROPFIND` | depth `0` or `1` (`infinity` is served as `1`); properties from the DB only: `resourcetype`, `displayname`, `getcontentlength`, `getcontenttype`, `getetag` (Telegram message id), `getlastmodified` (UTC), `creationdate`, `supportedlock` (exclusive write), empty `lockdiscovery`; unknown requested properties come back in a `404` propstat. No Telegram call |
| `GET` / `HEAD` | files stream from Telegram with `Range`/`If-Range`/`If-None-Match` through the same code as the API download; `HEAD` and folders never touch Telegram |
| `PUT` | see below; `201` new, `204` overwritten |
| `MKCOL` | creates a folder; parent must exist (`409`), existing name `405`, a body `415` |
| `DELETE` | file or folder through `FileService.delete` / `FolderService.delete` (the same rights; with the storage owner's trash on the file or folder goes to the trash, flows/trash.md, otherwise Telegram deletes); trashed files and folders never show up in listings; the drive root `405`; a file still uploading `409` |
| `MOVE` | rename or move a file or folder inside one drive; `Destination` on another drive `502`; `Overwrite: F` onto an existing target `412`, otherwise the target is deleted first; into itself, onto a folder that contains the source (whatever `Overwrite` says, nothing is deleted) or while uploads run below the source or at the target `409`; needs delete rights where it leaves and upload rights where it lands. Only the DB changes: files keep their Telegram messages; a folder move rewrites `folders.path`, `files.folder_path` (trashed rows below keep their old path, so a restore puts them back where they were), `folder_grants.path` and `grant_invitations.path` below it (grants follow the folder; share links point to folder/file ids and follow too); when the same user (or invited login) already has a grant (or invitation) on the resulting path, left from the replaced or an earlier folder, the moved one wins and the old one is deleted |
| `COPY` | `501 Not Implemented`: a copy would be a new Telegram upload; copy by downloading and uploading in the client |
| `LOCK` / `UNLOCK` | see below |
| `PROPPATCH` | accepted and ignored: every property answers `200` (Windows and Finder set timestamps; we keep none) |

## Uploads

```mermaid
sequenceDiagram
    participant C as client
    participant A as API (WebdavService)
    participant R as Redis
    participant W as workers
    C->>A: PUT /dav/{name}/a/file.pdf (Content-Length or X-Expected-Entity-Length)
    alt OS junk (.DS_Store, ._*, Thumbs.db, ...)
        A->>A: read and discard the body
        A-->>C: 201
    else size 0
        A->>R: dav_pending: placeholder (1 h)
        A-->>C: 201
    else
        A->>R: take_slot dav_uploads:{user} (root's webdav.max_uploads)
        alt no free slot
            A-->>C: 503 + Retry-After: 10
        else
            A->>A: UploadService.upload (send_as=file, replace or error, no webhook)
            A->>R: task, path lock, disk ledger
            A->>R: dav_pending[a/file.pdf] = {task, size, user, at}
            A-->>C: 201 / 204
            W->>W: scan, encrypt, send to Telegram, commit files row
        end
    end
    C->>A: PROPFIND a/
    A->>R: dav_pending + task statuses
    A-->>C: file.pdf with the uploaded size (pending entries win over the DB row)
    Note over A,R: done / failed / cancelled / expired task → the entry is dropped;<br/>a failed upload disappears from the listing
```

- The body streams to the shared tmp volume through `UploadService.upload`: the same disk reservation, per-user temp
  quota (`507`), root's `uploads.max_file_size` (`413`), encryption by the user's settings, the Telegram send quota
  (over it the file waits on the server, `waiting.code = send_quota`) and the daily upload volume (`429 daily_upload_limit`, telegram-guard.md), antivirus and the big-file split into parts. Files go as documents (`send_as=file`) so they come back byte for
  byte. Existing name → `on_conflict=replace` (needs delete rights), new name → `error`. Changes the parallel branches
  make inside `UploadService` and the Telegram wrapper apply here automatically.
- Length: `Content-Length`, or `X-Expected-Entity-Length` (macOS Finder sends chunked bodies with this header and no
  `Content-Length`); neither → `411`. `Content-Range` on `PUT` → `400` (partial writes are not supported).
- Finder and some other clients create a 0-byte file first and then write the content; empty files cannot be stored in
  Telegram, so a 0-byte `PUT` is a placeholder in Redis for an hour: it lists with size 0, reads as empty and can be
  deleted, but is never sent.
- While a file is in the pipeline it is listed with its new size and ETag `"pending-{task}"`. A `GET` by the uploader
  streams the temp file while it is still on disk (before encryption removes it); others, and the uploader after that,
  get the previous version if there was one, otherwise `503 dav_pending` with `Retry-After: 5`.
- OS junk is answered `201` (`PUT`, `MKCOL`), `204` (`DELETE`) or `404` (reads) and never stored: names (any path
  segment, case-insensitive) `.DS_Store`, `.Spotlight-V100`, `.Trashes`, `.fseventsd`, `.TemporaryItems`,
  `.DocumentRevisions-V100`, `.VolumeIcon.icns`, `.localized`, `.apdisk`, `.metadata_never_index*`,
  `.metadata_direct_scope_only`, `Thumbs.db`, `ehthumbs.db`, `ehthumbs_vista.db`, `desktop.ini`, `$RECYCLE.BIN`,
  `System Volume Information`, and every name starting with `._` (AppleDouble resource forks).
- Concurrency: at most root's `webdav.max_uploads` (default 4, 1–64, flows/settings.md) bodies per user stream at once
  (Redis zset `dav_uploads:{user}`, the share-link slot script). Over the limit: `503 dav_busy` + `Retry-After: 10`
  before the body is read. rclone retries `503` on its own (its WebDAV backend retries 423, 425, 429, 500, 502, 503, 504,
  509 with its pacer and ignores `Retry-After`); whether Finder, Windows and davfs2 retry was not verified, they may
  show an error for that one file.

## Locks

Exclusive write locks in Redis (`dav_lock:{storage}:{path}`, JSON with the token `opaquelocktoken:<uuid>`, owner text
cut to 1024 characters, and depth), timeout from the `Timeout` header (`Second-N`), at most 3600 s (also the default).
Locks exist so macOS Finder mounts the drive read-write (Finder needs `LOCK`).

- `LOCK` with a `lockinfo` body takes a lock (`423` if held), needs upload rights in the folder, works on names that do
  not exist yet (`201`, nothing is created: the following `PUT` creates the file), answers `lockdiscovery` and
  `Lock-Token`.
- `LOCK` without a body and the token in `If` refreshes it (`412` for a wrong token).
- `UNLOCK` with `Lock-Token` drops it (`409` for a wrong token).
- `PUT`, `DELETE`, `MKCOL` and `MOVE` (source and destination) answer `423` when the exact path is locked and the `If`
  header does not carry its token. Depth-infinity locks on folders are not enforced on their children, and locks do not
  show in `PROPFIND`'s `lockdiscovery`.

## OS probes and cost

`PROPFIND`, `HEAD`, folder `GET`, junk names, locks and `OPTIONS` never call Telegram: properties come from PostgreSQL
(two or three queries per request) and Redis. File reads are exact: a `Range` read fetches only the needed Telegram
pieces (and the media lookup is cached, `MediaCache`). Our thumbnails cannot stand in for file bytes (a client
expects the real file at that offset), so preview probes (Finder Quick Look, Explorer thumbnails) read the file's real
bytes; the cost is one Telegram read per probed range. Finder is chatty (many `PROPFIND`s, `._` and `.DS_Store`
lookups): the junk rules answer those without the DB.

Recommendation for users: work on documents locally and copy finished files to the drive. Every save of an open
document is a full new upload to Telegram (no partial writes), and editors that save often create many uploads.

## API for the frontend

All under `/api/webdav`, signed in (cookie or `X-API-Key`), `API_USER` limit; password routes also `DAV_PASSWORD_USER`.

| Request | Response |
|---|---|
| `GET /api/webdav/drives` | `200` list of `{storage_id, title, name, url, login, has_password}` for every storage the user can see, except one whose name is not assigned yet because its title is unavailable (`url` is the path `/dav/<name>/`, prefix it with the site origin) |
| `GET /api/webdav/drives/{storage_id}/password` | `200 {storage_id, login, password}`; creates the password on first call; `403` for a storage the user cannot see |
| `POST /api/webdav/drives/{storage_id}/password` | `200 {storage_id, login, password}` with a new password; the old one stops working |

With root's `webdav.enabled` off every route answers `404 webdav_disabled` (section "Switch").

Responses carry `Cache-Control: no-store` (security headers middleware).

## Security

- HTTPS only: with `JWT_SECURE=true` and `APP_WEBDAV_REQUIRE_HTTPS=true` (both default, production) a request other than
  `OPTIONS` whose scheme is not `https` answers `403` before the password is checked (uvicorn takes the scheme from
  `X-Forwarded-Proto` of the trusted proxies in `FORWARDED_ALLOW_IPS`). Basic credentials are sent with every request,
  so plain HTTP would leak them. `docker-compose.dev.yml` sets `APP_WEBDAV_REQUIRE_HTTPS=false` for the API, because the
  dev stack is plain http on localhost (Vite on `:5173` proxies `/dav` to `:8000` and sends no `X-Forwarded-Proto`);
  never set it to `false` on a server.
- Brute force is handled only here (neither nginx layer limits Basic auth): wrong passwords back off exponentially per
  IP and per login (`sha256(lower(login))`): after `RATE_LIMIT_DAV_AUTH_FREE` (5) free failures within an hour each next
  one locks further attempts for `2^(n-5)` s, capped at `DAV_AUTH_IP_MAX_DELAY` (3600 s) per IP and
  `DAV_AUTH_LOGIN_MAX_DELAY` (900 s) per login; while locked every request with credentials gets `429` before the
  password is checked. The per-login cap is lower because a stranger can push a real user into it. The password itself
  is 192 random bits, so guessing is hopeless anyway; the backoff mostly protects the DB and logs.
- Logs never contain passwords or logins: failures log `sha256(login)[:12]`, the frontend nginx does not log the
  `Authorization` header.
- `DAV_USER` (3000 requests / 60 s per user) caps everything a client does after sign-in.
- Drive passwords are separate from the account password: leaking one exposes one storage with the user's rights, can
  be rotated alone and never opens the web UI or the API.

## Proxy requirements

Applied by the proxy branches (tcloud-frontend `docker/nginx.conf.template`, tcloud-nginx): `/dav` and `/dav/…`
go to the API unchanged with every WebDAV method (`OPTIONS PROPFIND PROPPATCH MKCOL GET HEAD PUT DELETE MOVE COPY LOCK
UNLOCK`), headers `Authorization`, `Depth`, `Destination`, `Overwrite`, `Lock-Token`, `If`, `Timeout`, `Range`,
`If-Range`, `If-None-Match`, `X-Expected-Entity-Length`, `Content-Range` passed through, request and response
buffering off (`proxy_request_buffering off`, `proxy_buffering off`, HTTP/1.1 to the upstream so chunked bodies stream),
no body size limit (`client_max_body_size 0`; the API enforces root's limit), long read/send timeouts for big files,
`X-Forwarded-Proto` set, no redirect from `/dav/x` to `/dav/x/`, and no logging of `Authorization`.

## How to connect

Copy the URL and password from the drives page (login = your login).

- **macOS Finder**: Go → Connect to Server (⌘K) → `https://<domain>/dav/<name>/` → Connect → login and drive
  password. Finder needs `LOCK` for writing (supported). To stop Finder from writing `.DS_Store` files to network drives:
  `defaults write com.apple.desktopservices DSDontWriteNetworkStores true` (they are discarded anyway).
- **Windows Explorer** (WebClient service): Map network drive → `https://<domain>/dav/<name>/` → "Connect using
  different credentials". Basic authentication is allowed by default only over HTTPS (`BasicAuthLevel` = 1), which is
  what we serve. The built-in client limits files to **50 000 000 bytes** by default (`FileSizeLimitInBytes` under
  `HKLM\SYSTEM\CurrentControlSet\Services\WebClient\Parameters`, a DWORD, so at most 4 294 967 295 bytes ≈ 4 GiB even
  when raised; restart the WebClient service after changing it). Use the full drive URL; Windows may probe the site root,
  which is the web UI. For bigger files or many files use a third-party client: rclone (`rclone mount`, needs WinFsp),
  WinSCP or Cyberduck.
- **Linux davfs2**: `sudo mount -t davfs https://<domain>/dav/<name>/ /mnt/tcloud`, credentials in
  `/etc/davfs2/secrets` (`https://<domain>/dav/<name>/ <login> <password>`). davfs2 caches files locally and uploads
  them on close, which fits the "copy finished files" advice.
- **rclone** (all systems): `rclone config` → type `webdav`, `url = https://<domain>/dav/<name>/`, `vendor = other`,
  `user = <login>`, `pass` = the drive password (stored obscured). Then `rclone copy`, `rclone sync` or `rclone mount`.
  rclone sends `Content-Length`, uses `MOVE` for renames and retries `503`; server-side copies (`COPY`) fail with `501`
  (whether rclone then falls back to download and upload was not verified).

### In development (plain http)

The drives page shows `http://localhost:5173/dav/<name>/` (the page's origin plus the path); it works once the API runs
with `APP_WEBDAV_REQUIRE_HTTPS=false` (dev compose). Check it with
`curl -u <login> -X PROPFIND -H 'Depth: 1' http://localhost:5173/dav/<name>/` (`207`; `403` means the API still
requires HTTPS: rebuild with `make dev-up-all`). The Vite proxy passes every WebDAV method and header and streams big
`PUT` bodies; `/dav/<name>` without the trailing slash works too. Over http the OS clients are picky about Basic auth:

- Windows Explorer refuses Basic over http unless `BasicAuthLevel` is `2` (registry key above, then restart WebClient);
  the address is `http://localhost:5173/dav/<name>/` (or `\\localhost@5173\dav\<name>`).
- Finder: sabre/dav lists Basic auth as supported, but reports of Finder declining Basic over plain http exist and were
  not checked here.
- For testing in dev prefer rclone (`url = http://localhost:5173/dav/<name>/`), Cyberduck or curl, which send Basic over
  http without complaint.

Sources for client behaviour: sabre/dav notes on Finder (chunked `PUT`, `LOCK` required for writing, `._` and
`.DS_Store` files), Microsoft's WebDAV redirector registry settings (`BasicAuthLevel`, `FileSizeLimitInBytes`), rclone's
WebDAV backend source (retry codes, depth 1 listings, `Content-Length`). Not verified with real clients in this change:
Finder, Windows and davfs2 against a running server.

## Redis keys

| Key | Type | What |
|---|---|---|
| `tcloud:dav_pending:{storage_id}` | hash | drive path → `{task, size, user, at}` of WebDAV uploads in the pipeline and 0-byte placeholders (`task` null); entries of finished tasks and placeholders older than 1 h are dropped on read (a folder listing reads every entry, a request on one path only its own); key TTL `UPLOAD_TASK_TTL` |
| `tcloud:dav_lock:{storage_id}:{path}` | string | JSON lock `{token, user, owner, depth, timeout}`; `SET NX EX`, refresh and unlock by Lua with the token |
| `tcloud:dav_uploads:{user_id}` | zset | running WebDAV upload bodies of a user (slot script shared with share links) |
| `tcloud:rate_limit:dav_auth_fail:{ip\|login}:{id}` (+ `:lock`) | string | failure counter and backoff lock of Basic auth |
