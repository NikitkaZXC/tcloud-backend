# Public share links

People without an account open a storage, a folder or one file through a link `https://site/s/<token>`. The frontend
serves `/s/<token>` and calls the public API `/api/public/shares/<token>/...`. Code: `services/share.py` (`ShareService`),
`routes/share.py`, `repositories/share.py`, table `share_links` (database.md, migration `0017`).

## Who manages links

Only who may manage the storage: its owner (`Actor.owned`), admin and root, and an owner who is a `user` also needs `can_share` (set by an admin at approval or with `PATCH /api/users/{id}`); without it creating or editing a link answers `403 share_not_allowed` after the ownership check, while existing links keep working and can still be deleted. That is the same rule as `access.require_owner` after
`check_visible` (unknown and foreign storages both `403`). Grantees, even with every flag, cannot share. Several links per
target are allowed, each with an optional `label`, and each is revoked on its own.

| Method and path | What |
|---|---|
| `POST /api/shares` | create: `{"path": "tcloud/<storage>[/folder]"}` or `{"file_id": "<uuid>"}` (exactly one), `can_read` (default `true`), `can_upload` (default `false`), optional `label`, `password` (8–256 characters, `422` otherwise), `expires_at` (aware ISO datetime in the future), `max_file_size`, `max_upload_bytes` → `201` with the link and **`token` and `url` (`/s/<token>`), shown only here** |
| `GET /api/shares` | links the caller created on storages they still manage (a demoted creator no longer sees them) |
| `GET /api/storages/{id}/shares?path=&file_id=` | links of a storage (owner, admin); `path` keeps the links whose target is exactly that folder (the storage path = storage links), `file_id` the links of that file |
| `GET /api/storages/{id}/access?path=` | who can open the storage or folder: grants and active links on it, below it and above it ("Who has access") |
| `PATCH /api/shares/{id}` | change `label`, `password` (`null` removes it), `expires_at`, `max_file_size`, `max_upload_bytes`; mode and target are fixed |
| `DELETE /api/shares/{id}` | revoke one link (`204`) |
| `POST /api/shares/close` | "close": `{"path": ...}` deletes every link, **every folder grant and every open invitation** on that folder and below (the storage path: the whole storage), `{"file_id": ...}` deletes only the links of that file. Irreversible, returns `{"links": N, "grants": M}` (deleted invitations are not counted: they gave no access yet). Siblings and parents are untouched |

`PATCH` and `DELETE` are allowed to admins, root and the storage owner (a creator who lost the right, e.g. a demoted
admin, no longer manages the link); anyone else gets `404 share_link_not_found`. A link (management view) has `id`, `storage_id`, `kind` (`storage`/`folder`/`file`), `path`
(current path of the target), `folder_id`, `file_id`, `label`, `can_read`, `can_upload`, `has_password`, `expires_at`,
`max_file_size`, `max_upload_bytes`, `uploaded_bytes`, `created_by`, `creator_login`,
`created_at`, `updated_at`. The token and its hash are never returned again.

## Modes

| Mode | `can_read` | `can_upload` | Outsider can |
|---|---|---|---|
| View | true | false | info, list the subtree, thumbnails, download files, download the folder or a selection as an archive |
| Upload (drop box) | false | true | info and upload into the link folder only; no listing, no download, responses never contain names |
| View + upload | true | true | both; uploads may go into existing subfolders (`path`) |

A file link is always view (`422 share_invalid_mode` otherwise). Outsiders never delete, rename, move or overwrite.
Folder and storage links with `can_read` also build archives of the whole subtree, a subfolder or a selection
("Archives" below). File links and upload-only links do not (`403 share_forbidden`). There is no per-link switch: every
view link can archive.

## Target binding

A link stores `storage_id` and, for a folder, `folders.id` (`folder_id`), for a file `files.id` (`file_id`), all with
`ON DELETE CASCADE`. Deleting the storage, the folder (`DELETE /api/folders` removes the folder rows below) or the file
deletes the link. tcloud has no rename or move of files and folders, so ids never change their path today; if rename/move is
added, links follow the id. `on_conflict=replace` keeps the file id, so a file link then serves the new content.
The storage root has no `folders` row: a storage link has both ids `NULL`.

## Validity

Every public request looks the link up by `sha256(token)` (`UNIQUE token_hash`) in one SQL query that also requires:
not expired (`expires_at > now()`), the creator still exists (FK `ON DELETE CASCADE` on `created_by`), is neither blocked nor
pending, and is still admin/root or the owner of the storage. Downloads are not limited or counted: a view link serves
any number of downloads until it expires or is revoked. Only the upload capability can run out (`uploaded_bytes <
max_upload_bytes`): a view + upload link then stays a view link (`can_upload: false`), an upload-only link with its quota
used up is dead. Unknown, expired, revoked, dead links and links whose creator lost the right all answer the
same `404 share_not_found`. Nothing is cached; a block, demotion or revoke works on the next request. Unblocking the
creator or giving the storage back revives the link (it was never deleted).

```mermaid
sequenceDiagram
    participant B as Browser /s/token
    participant A as API /api/public/shares/token
    participant DB as PostgreSQL
    B->>A: GET (cookie share_unlock if any)
    A->>A: rate limit SHARE_IP per IP
    A->>DB: share_links by sha256(token) + creator active + still owner/admin + not expired
    alt no row or upload-only link with its quota used up
        A-->>B: 404 share_not_found
    else password set and no valid unlock cookie
        A-->>B: 401 share_password_required
        B->>A: POST /unlock {password}
        A->>A: rate limit SHARE_UNLOCK_IP, backoff lock per IP and link (429)
        A->>DB: same lookup, argon2 verify
        A-->>B: 204 Set-Cookie share_unlock (HttpOnly, SameSite=Strict, Path=/api/public/shares/token, 1 h) or 401 share_password_invalid
    else valid
        A->>A: act as the creator (Actor from DB), confined to the link subtree
        A-->>B: info / items / download / thumb / upload
    end
```

## Public API

All under `/api/public/shares/{token}`, no account, rate limited per IP by `SHARE_IP` (security.md). Responses carry
`Cache-Control: no-store` (JSON) or `private, no-cache, no-transform` (file bodies and thumbnails, revalidated with `ETag`),
`Referrer-Policy: no-referrer`, `X-Robots-Tag: noindex, nofollow`.

| Method and path | What |
|---|---|
| `GET ""` | `{"kind", "name", "can_read", "can_upload", "expires_at", "max_file_size", "upload_bytes_left", "file"}`: `name` is the folder name, the file name or the storage (channel) title; `upload_bytes_left` is `null` without a limit; `can_upload` is false once it is used up; `max_file_size` is the effective cap (link, root `uploads.max_file_size`, antivirus limit); `file` only for file links. No owner logins, storage ids or Telegram details |
| `POST /unlock` | `{"password"}` → `204` + cookie; `401 share_password_invalid`; `429 rate_limited` |
| `GET /items?path=&sort_by=&sort_order=&folders_first=&lang=&limit=&cursor=` | one page of the shared folder or a subfolder; `path` is relative to the link root; same sort and cursor rules as `GET /api/folders`. Items: folders `{"type": "folder", "id", "name", "path", "size", "files", "created_at", "updated_at"}`, files `{"type": "file", "id", "name", "size", "mime", "kind", "width", "height", "duration", "encrypted", "created_at", "updated_at"}`; `path` of the page and of folders is relative |
| `GET /files/{id}/download` | like `GET /api/files/{id}/download`: `Range`, `If-Range`, `ETag`/`304`, media inline, everything else attachment, `nosniff` + CSP `sandbox` |
| `GET /files/{id}/thumb` | like `GET /api/files/{id}/thumb` |
| `POST /uploads?name=&path=` | raw body with `Content-Length`; `202 {"status": "accepted", "size"}` |
| `POST /archives` | JSON `{"folders": ["", "sub/dir"], "files": ["<uuid>"], "format": "zip"}`, all optional; nothing selected = the whole link folder → `202` archive state (below) |
| `GET /archives/{id}` | archive state: `{"id", "status", "stage", "progress", "queue_position", "error", "archive": {"name", "format", "files", "size", "expires_at"}, "created_at", "updated_at"}` |
| `GET /archives/{id}/download` | the ready archive, like `GET /api/tasks/{id}/archive` (`attachment`, `nosniff`, CSP `sandbox`, `Range`) |

Errors: `404 share_not_found` (above), `401 share_password_required` / `share_password_invalid`, `403 share_forbidden`
(the mode does not allow it: listing or download on an upload-only link, upload on a view link, listing a file link, `path`
on an upload-only upload, an archive on an upload-only or file link), `404 file_not_found` for a file outside the link (a sibling of a file link, anything outside
the folder, a file of another storage, even one the creator cannot read), `404 folder_not_found`, `422 invalid_path`, `413 too_large` (over `max_file_size`), `413 share_quota_exceeded`
(over `max_upload_bytes`), `411 length_required`, plus the usual upload errors.

### Unlock credential

`share_unlock` cookie `"{expires}.{HMAC}"`, HMAC-SHA256 with `APP_SECRET_KEY` over the link id, the expiry and the
current argon2 `password_hash` (`share.unlock_signature`). It is bound to one link (another link's id gives another
signature, and the cookie `Path` is that link's API path), dies after `UNLOCK_TTL` (1 h), when the password changes
(a new argon2 hash, even for the same password) and when the link is deleted. HttpOnly cookie, never in a URL; `SameSite=Strict`
and the `Origin` check (security.md) cover CSRF on `/unlock` and `/uploads`.

### Paths

`path` is split on `/`, NFC-normalised, every segment passes `parsers.check_segment` (no empty segments, so no leading,
trailing or double `/`; no `.`/`..`; no `\`; no control characters, NUL included) → `422 invalid_path`. The result is
appended to the link folder, so it cannot leave it. Percent-encoded dots arrive decoded once by the framework; a second
level (`%252e`) is a literal name. Upload `name` additionally may not contain `/`. A file request loads the file row and
checks it is the link's file or lies in the link folder or below (`Share.holds`).

### Uploads

Upload goes through `UploadService.upload` (`POST /api/uploads` path: disk reservation, quotas, pipeline) as the link creator,
with fixed parameters: `send_as=file`, `on_conflict=keep_both` (an existing name gets `-2`, `-3`, …; never replaced),
`allow_unscannable=false`, `skip_scan=false`, no webhook (`callback_url=""`), encryption from the creator's settings
and **`force_scan=true`**: the pipeline scans even when root switched `uploads.antivirus` off (`UploadPipeline._scan_skipped`).
Files above the antivirus limit are refused before the body (`max_file_size` includes it). Before the body is read, the
size is reserved atomically: `UPDATE ... SET uploaded_bytes = uploaded_bytes + size WHERE uploaded_bytes + size <=
max_upload_bytes`; a failed request gives it back. Bytes accepted and later rejected by the pipeline (virus, unscannable)
stay counted. The task belongs to the creator: it shows in their tasks and counts towards their temp quota and Telegram send quota (also for a root creator, who is otherwise exempt). Downloads of one link run at most `RATE_LIMIT_SHARE_LINK_STREAMS` (4) at once; more answer `429 rate_limited` with `retry_after`. Thumbnails take no slot (like in the app): a file without a preview answers `404 thumbnail_not_found`, which the page shows as the kind icon.
Single POST only, no upload sessions, so one file is limited by the effective `max_file_size` and the request body time.

### Archives

`POST /archives` builds a zip/7z/tar.* archive of what the link opens, through the same code as
`POST /api/folders/archive/selection` (flows/folders-and-files.md): `folders` are paths relative to the link root (`""` =
the link folder itself, validated like `path` above, `422 invalid_path`), `files` are file ids that must lie in the link
subtree (`404 file_not_found` otherwise, before anything else), `format` defaults to the creator's `archives.format`;
an empty selection means the whole link folder. Inside the archive paths are relative to the common parent, as for
account archives (a whole `docs` link gives `docs/...`). The archive name is the folder name (`docs.zip`), `shared.zip`
for a storage link or a mixed selection on one; storage ids never appear. A folder that does not exist answers
`404 folder_not_found` without the path. The usual limits and errors apply: `UPLOAD_ARCHIVE_MAX_ITEMS`
(`422 too_many_items`, checked before any lookup), `UPLOAD_ARCHIVE_MAX_FILES`, `UPLOAD_ARCHIVE_MAX_SIZE_MB` (`413 too_large`),
disk space (`507`), the creator's temp quota (`507 temp_quota_exceeded`; root creators are exempt as everywhere),
`503 telegram_unauthorized` without the upload session.

Ownership and binding:

- The task belongs to the **link creator** (`user_id`): it counts against the creator's temp quota and shows in their
  `GET /api/tasks` (they can watch, cancel and download it like their own). It also carries `share_id` = the link id
  (top-level and in `params`).
- Public `GET /archives/{id}` and `/download` find the task only when its `share_id` is the link of the token
  (`404 task_not_found` for another link's archive, the creator's own archives or any other task). A password link needs
  the unlock cookie for all three routes, like every other public route.
- At most one unfinished archive per link (`409 archive_in_progress`, checked under `job:disk` like the per-user rule).
  Link archives do not count towards the creator's own one-archive rule, and the creator's archives do not block links.
- `POST /archives` is limited per IP by `SHARE_ARCHIVE_IP` (10 / hour) on top of `SHARE_IP`. A download takes one of
  the link's `SHARE_LINK_STREAMS` slots for as long as the file streams; the build itself reads Telegram in
  `worker-telegram` (one archive per link at a time, like any archive).
- Revoke: `DELETE /api/shares/{id}` and `POST /api/shares/close` cancel the link's unfinished archives
  (`temp.drop_link_archives` → `cancel_task`) and delete finished archive files at once. Expiry, a deleted target or
  creator, a blocked or demoted creator: the worker re-checks the link (`ShareRepository.is_valid`, same SQL as a public
  request) before the build, at most every 5 s between files (`pipeline.LINK_CHECK`) and before marking it done, and cancels the task
  (`cancelled`). A finished archive of a link that expired is no longer reachable (every public request resolves the
  link first, `404 share_not_found`) and its file is removed at `UPLOAD_ARCHIVE_TTL` like any archive; the creator can
  still download it from `GET /api/tasks/{id}/archive` until then.
- TTL: `UPLOAD_ARCHIVE_TTL`, as for account archives (`archive.expires_at`).

```mermaid
sequenceDiagram
    participant B as Browser /s/token
    participant A as API /api/public/shares/token
    participant R as Redis
    participant T as worker-telegram
    B->>A: POST /archives {folders, files, format}
    A->>A: resolve link (+ unlock cookie), SHARE_IP, SHARE_ARCHIVE_IP
    A->>A: can_read, not a file link, paths inside the subtree, files held by the link
    A->>R: under job:disk: no unfinished archive with share_id = link? create task (user_id = creator, share_id)
    A-->>B: 202 {id, status}
    T->>T: link still valid? (before, every 5 s, before done) else cancelled
    B->>A: GET /archives/{id}
    A-->>B: state (404 task_not_found if share_id differs)
    B->>A: GET /archives/{id}/download
    A->>R: take a share_streams slot
    A-->>B: file (Range)
    Note over A,R: DELETE /api/shares/{id} or /shares/close: cancel unfinished, delete finished files
```

## Who has access

Owners, admins and root (the same `require_owner` rule as above) see who can open a storage or a folder and what is
shared below it. Code: `services/exposure.py` (path matching), `ShareService.access`, `FolderService.get_listing`,
`StorageService.get_all`. Only **active** links count everywhere here: not expired (`expires_at` is `NULL` or in the
future). A link whose creator lost the right to share (see Validity) still counts until it is deleted. Grants are always
folder paths (a file is reached only through its folder), so `people` of a file is always `null`.

### Marks in listings

`GET /api/folders` items and `GET /api/storages` items get `access`:

```json
"access": {"people": "self" | "inside" | null, "links": "self" | "inside" | null}
```

`access` is `null` when the caller does not manage the storage (grantees, public link listings drop the field).
`people` comes from grants, `links` from share links:

- folder: `self` = a grant on exactly this folder path / a link on this folder; `inside` = none on it, but a grant or a
  folder link strictly below it, or a file link on a file in it or below; `self` wins over `inside`.
- file: `links: "self"` when a link targets this file, otherwise `null`; `people` is always `null`.
- storage (`GET /api/storages`): the same as a folder for the storage root (`self` = grant at the root or a storage link).

Matching is by whole segments: a grant on `docs` never marks `docsx`. Two queries per listing page (grants and active
links of the storage, `storage_id` indexes), matched in Python; the storage list does the same two queries for all
storages the caller manages.

### Access panel

`GET /api/storages/{id}/access?path=tcloud/<storage>[/folder]` (without `path`: the storage root) → a flat list of grants (`kind: "user"`), active links (`"link"`) and open invitations (`"invitation"`, with `invitation: {id, login, expires_at}`, `user: null`, revoke with `DELETE /api/storages/{id}/invitations/{entry.id}`; flows/storages.md "Invitations"), sorted by
`relative`, then `kind`:

```json
[
  {"kind": "user", "id": "<grant id>", "type": "storage", "path": "tcloud/<storage>", "relative": "",
   "folder_id": null, "file_id": null, "relation": "above", "recursive": true,
   "can_read": true, "can_upload": false, "can_delete": false,
   "user": {"id": "<user id>", "login": "friend"}, "link": null},
  {"kind": "link", "id": "<link id>", "type": "file", "path": "tcloud/<storage>/docs/a.txt",
   "relative": "docs/a.txt", "folder_id": null, "file_id": "<file id>", "relation": "inside",
   "recursive": false, "can_read": true, "can_upload": false, "can_delete": false,
   "user": null, "link": {"id": "<link id>", "kind": "file", "label": null, "has_password": false,
   "expires_at": null, "...": "the management view above, never the token"}}
]
```

- `relation`: `self` = on the requested folder, `inside` = on a folder or file below it, `above` = a recursive grant or a
  storage/folder link on an ancestor that also opens the requested folder. Non-recursive grants on other folders are
  not listed (they open only the files directly in their folder).
- `type`: `storage`, `folder` or `file`; `relative` is the storage-relative path (`""` = root), `path` the full one.
- Grants: `folder_id` is `null`, `recursive` and the three flags are the grant's. Links: `recursive` is `true` for
  storage/folder links, `false` for file links, `can_delete` is always `false`, `link` is the management view.
- Revoke with the existing routes: `kind: "user"` → `DELETE /api/storages/{id}/grants/{entry.id}`, `kind: "link"` →
  `DELETE /api/shares/{entry.id}`.
- Errors: not owner/admin or unknown storage for a non-admin → `403 forbidden`; admin on an unknown storage →
  `404 storage_not_found`; `path` in another storage → `422 storage_mismatch`.

## Grants presets

Account users keep folder grants (flows/users.md). The frontend offers presets that map to the grant flags:

| Preset | `can_read` | `can_upload` | `can_delete` |
|---|---|---|---|
| View | true | false | false |
| Upload | false | true | false |
| Edit | true | true | true |

There are no rename or move endpoints; the only overwrite is `on_conflict=replace`, which needs `upload` and `delete` on the
folder (`UploadService._check_access`).
