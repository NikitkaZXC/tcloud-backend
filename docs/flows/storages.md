# Storages

A storage is a private Telegram channel (broadcast, no username and no invite links). The DB holds only our UUID, `tg_chat_id`, `owner_id` ("Owners") and `personal` ("Personal storages").

| Action | Endpoint | What happens |
|---|---|---|
| Create | `POST /api/storages` `{name, description?}` | admin and root only, a `user` gets `403 forbidden` (their one storage comes with the account, "Personal storages"); `CreateChannelRequest`, a DB row with `owner_id` = the creator, a response with the UUID. The DB step fails after the channel was created → the channel is deleted again. The account is already in 500 (1000 with Premium) channels and groups → `409 channels_limit`; more than `create_per_day` (10) channels in 24 h → `429 telegram_limit` (telegram-guard.md); at most `RATE_LIMIT_STORAGE_CREATE_USER` (5 per hour) per admin → `429 rate_limited` |
| List | `GET /api/storages` | ids from the DB + title/description/photo from Telegram (`GetFullChannel` per channel, cached in Redis for 10 min, see below); an unavailable channel → `available: false`; `files` and `total_size` (plaintext size), `preview_count` and `preview_bytes` (files with our preview in `files.thumbnail` and the sum of `octet_length(thumbnail)`) in one `GROUP BY storage_id` query over all storages, only files the user can read (as for a single storage); `access` (`{"people", "links"}`: `self`/`inside`/`null`, flows/shares.md "Who has access") for storages the caller manages, `null` otherwise and in `GET /api/storages/{id}` |
| One | `GET /api/storages/{id}` | the same for one storage |
| Update | `PATCH /api/storages/{id}` `{name?, description?}` (owner, admin) | `EditTitle` / `EditChatAbout`; unchanged values do not make Telegram fail. Any `name` for a personal storage, even the current one → `409 personal_storage`, nothing is changed; send only `description` |
| Clear | `POST /api/storages/{id}/clear` (owner, admin) | `200 {path, deleted_files, trash_id}`, the shape of `DELETE /api/folders`: every folder and file goes to the trash as **one** entry (undo = `POST /api/trash/{trash_id}/restore`), or is deleted from Telegram at once when the storage owner's trash is off (`trash_id: null`); an empty storage → `deleted_files: 0`, `trash_id: null`. Running uploads are not touched and land after the clear, as with a folder delete. Counts towards `TELEGRAM_WRITE_USER` |
| Delete | `DELETE /api/storages/{id}?keep_channel=false` (admin, root; others `403 forbidden`) | `204`. A personal storage → `409 personal_storage` for everyone. File and folder rows are deleted from the DB (cascade), the channel by `DeleteChannelRequest` together with all its messages, irreversibly. `keep_channel=true`: the channel with its files stays in Telegram, only the DB is detached. Uploads to the storage are running → `409 storage_busy` (wait or cancel them). The channel was already deleted by hand: the delete still goes through |
| Photo | `PUT` / `GET` / `DELETE /api/storages/{id}/photo` (changes: owner, admin; `GET`: anyone who sees the storage) | PUT: an image body ≤ 10 MB, type check and ClamAV, non-JPEG/PNG → JPEG; GET: bytes from Telegram, cached in Redis `channel_photo:{chat_id}` for `REDIS_CACHE_TTL` (180 s, base64; "no photo" is cached too), `ETag` is a hash of the bytes, `Cache-Control: private, no-cache`, `If-None-Match` → `304`; `PUT`/`DELETE`/`PATCH` and storage deletion delete the key |

```mermaid
sequenceDiagram
    participant C as admin or root
    participant S as StorageService
    participant TG as Telegram (api session)
    participant DB as PostgreSQL
    participant R as Redis
    C->>S: POST /api/storages {name, description}
    opt role user
        S-->>C: 403 forbidden
    end
    S->>TG: channels.createChannel (broadcast)
    alt CHANNELS_TOO_MUCH
        S-->>C: 409 channels_limit
    end
    S->>R: DEL account:premium, account:channels (account cache reset)
    S->>DB: INSERT storages (tg_chat_id, owner_id), commit (failed → channels.deleteChannel)
    S->>TG: sync_folder TCloud (errors only logged)
    S-->>C: 201, storage with title and photo from GetFullChannel
    C->>S: DELETE /api/storages/{id}?keep_channel= (else 403)
    opt personal
        S-->>C: 409 personal_storage
    end
    S->>R: SCAN path:tcloud/{id}/* (found → 409 storage_busy)
    opt keep_channel=false
        S->>TG: channels.deleteChannel
        S->>R: DEL account:*
    end
    S->>DB: DELETE storages (cascade folders, files, folder_grants), commit
    S->>TG: sync_folder TCloud
    S-->>C: 204
```

Code: `src/application/services/storage.py`, Telegram calls: `src/infrastructure/integrations/telegram/client.py`.

## Personal storages

Every approved account except root (`user` and `admin`) has exactly one personal storage: `storages.personal`, at most one per
owner by the partial unique index `ux_storages_personal` (migration `0022`). `StorageResponse.personal` tells it apart.

- Created by `StorageService.create_personal` inside the transaction that approves (`POST /api/users/{id}/approve`) or creates
  (`POST /api/users`) the account. The channel title is the login in uppercase, the description is empty, the drive name and the owner's WebDAV
  password are set as for any storage. Telegram fails → its usual error, the user stays pending or is not created, repeat the
  request. The DB fails after the channel was created → the channel is deleted. Parallel approvals wait on the locked user row: one
  creates the storage, the rest get `409 user_not_pending`.
- The name is fixed for everyone (`409 personal_storage`); description and photo change as usual. It can be cleared, but it is deleted only
  with the account (`DELETE /api/users/{id}`): uploads in progress → `409 storage_busy` and a Telegram error → that error, both
  leave the account as it was
  (blocking the user first cancels their uploads and open upload sessions). Other storages of the account stay without an owner. A role change keeps it.
- Migration `0022` marks the oldest storage of every `user`-role owner as personal. Storages of admins and root are never converted.

`PersonalStorages` (a background task of the API, `services/personal.py`) brings accounts from before `0022` to this state. It runs at
startup and then every hour (`INTERVAL`; every minute it looks again while the API Telegram session is signed out), under the Redis lock
`job:personal_storages`, so several processes never work at once:

1. creates a personal storage for every approved non-root account without one;
2. renames personal storages whose title differs from the login in uppercase (also after a rename by hand in Telegram). An
   unavailable channel is skipped. The WebDAV drive name stays.

All calls run under `with background():` (telegram-guard.md). An error of one account is logged and the next one follows; an account-wide
stop (FloodWait, breaker, restriction, `create_per_day`, channel limit, signed out) ends that step. What is left is retried in the next
run, so with the default `create_per_day` of 10 a server with 50 such accounts needs about five days, and approvals share the same budget meanwhile.

```mermaid
flowchart TD
    run["PersonalStorages.run in the API:<br/>startup, then every hour"] --> auth{"API session signed in?"}
    auth -->|no| wait["look again in 60 s"]
    auth -->|yes| job{"job:personal_storages taken?"}
    job -->|yes| skip["another process works"]
    job -->|no| missing["approved, not root,<br/>no personal storage"]
    missing --> create["create channel LOGIN, INSERT storages personal<br/>(one failed → log, next)"]
    create --> names["title of personal channels ≠ LOGIN → editTitle"]
    create -. "flood, breaker, daily or channel limit" .-> names
    names --> next["the rest: next run"]
```

## Owners

Every storage created through the API has `owner_id` = its creator, a personal one its account. Storages from before migration `0016`,
connected from `TELEGRAM_CHATS` or whose owner was deleted (`ON DELETE SET NULL`) have no owner: only admin and root reach
them. Admin and root keep full access to every storage.

- The owner has full rights on their storages: `Actor.owned` (ids from one `ix_storages_owner_id` query per request, next to
  the grants) makes `access.allowed`, `read_scopes` and `can_see_storage` treat an owned storage like a recursive grant on its root
  with every right, so listings, files, uploads, search, stats, activity, archives and tasks follow without their own checks.
- Changing, clearing and the photo of a storage need `require_owner` (owner or admin); deleting needs admin or root. Non-owners first go through
  `check_visible`: an unknown and a foreign storage both answer `403 forbidden`; a grantee who sees the storage gets
  `403` for owner actions.
- Owners share their storages with folder grants (flows/users.md, "Folder grants"), only inside storages they own:

| Request | What |
|---|---|
| `GET /api/storages/{id}/grants` | all grants in the storage: grant fields + `user_id`, `login` |
| `PUT /api/storages/{id}/grants` `{"login", "path", "recursive", "can_read", "can_upload", "can_delete"}` | **invite** a login to a folder ("Invitations" below) → always `202` `{"status": "invited", "id", "storage_id", "folder", "path", "login", "recursive", "can_read", "can_upload", "can_delete", "expires_at", "inviter_login": null}`, the same body whether the login exists or not; `path` must be inside this storage (`422 storage_mismatch`); oneself → `403 forbidden`; `INVITE_USER` (20 per hour per inviter) → `429 rate_limited` |
| `PATCH /api/storages/{id}/grants/{grant_id}` `{"recursive"?, "can_read"?, "can_upload"?, "can_delete"?}` | change the rights of an accepted grant → `200` grant with `user_id`, `login` (`404 grant_not_found` for a grant of another storage) |
| `DELETE /api/storages/{id}/grants/{grant_id}` | revoke a grant of this storage → `204` (`404 grant_not_found` for a grant of another storage) |
| `GET /api/storages/{id}/invitations` | open (not expired) invitations of the storage, the same shape as the `PUT` answer, sorted by folder and login |
| `DELETE /api/storages/{id}/invitations/{invitation_id}` | withdraw an invitation → `204` (`404 invitation_not_found`) |

Not owner and not admin → `403 forbidden` (also for unknown storages); admin on an unknown storage → `404 storage_not_found`.
Admins can use these routes too, with the same invitation rules; admins and root grant directly by user id through the
admin-only `/api/users/{id}/grants` (they already see the user list).

### Invitations

Granting by login must not tell the owner whether a login exists, so the per-login path creates an invitation instead
of a grant (`GrantService.invite`, table `grant_invitations`, migration `0019`):

- Every `PUT` does the same work (login lookup + one upsert keyed by storage, folder and lowercased login) and answers
  the same `202` body for an active user, an unknown login, a pending, blocked, admin or root login. The row always
  stores the login as typed (lowercased); `user_id` is set only for an active `user`, so only such a user ever sees it.
  The owner's list (`GET …/invitations`) and the access panel show every invitation by that login, so an invitation to
  a login that does not exist looks exactly like a real one and simply never gets accepted.
- A repeated `PUT` for the same login and folder updates the invitation (rights, inviter, a fresh expiry). It expires
  after `APP_INVITATION_DAYS` (30); expired rows are ignored everywhere and replaced by the next invitation.
- A login that registers later does not inherit invitations made before it existed.
- The invitee: `GET /api/invitations` → their open invitations (same shape plus `inviter_login`);
  `POST /api/invitations/{id}/accept` → `200` the new grant (an existing grant on that folder is replaced), the invitation
  is deleted; `DELETE /api/invitations/{id}` declines (`204`). Anything else, including other people's ids and expired
  ones → `404 invitation_not_found`. Accepting re-checks that the inviter is still active and still manages the storage
  (owner, admin or root), otherwise the invitation is dropped and the answer is `404`.
- `POST /api/shares/close` on a folder or the storage also deletes the invitations there and below (flows/shares.md);
  accepting one afterwards answers `404 invitation_not_found`. Accepting locks the invitation row (`FOR UPDATE`) and
  close deletes invitations before grants, so when both run at once either the accept gets the `404` or close deletes
  the new grant too.
- Changing rights later goes by grant id (`PATCH …/grants/{grant_id}`): by then the owner knows the user from the
  accepted grant.
- Folder marks (`access.people`) count accepted grants only; the access panel (`GET /api/storages/{id}/access`) lists
  open invitations as `kind: "invitation"` with `invitation: {id, login, expires_at}` and `user: null`.
- Registration (`POST /api/auth/register`) is a separate existence channel (flows/users.md "Registration").
A grant gives only read/upload/delete inside that storage, never roles or user management. Deleting the storage or the user
deletes the grants (cascade).

## TCloud folder

All storage channels (created by the app and connected from `TELEGRAM_CHATS`) live in a Telegram chat folder
(dialog filter) with the fixed title `TCloud`. On by default, switched off with the
`telegram.chat_folder` setting (settings.md). There is one Telegram account for the whole app and it belongs to root, so only
root's setting applies; for other users the key is stored but has no effect.

`StorageService.sync_folder` → `TelegramClient.sync_folder`: `messages.getDialogFilters`, the folder is found by title
(nothing is stored in the DB), `messages.updateDialogFilter` sets `include_peers` to exactly the current storage channels
(in creation order, up to the limit of 100 / 200 with Premium), the folder emoji and colour are kept, pins
are reset. A new folder gets the first free id in 2..255. No channels or the setting is off: the folder is deleted
(the channels stay). Root's settings are read tolerantly (`SettingsServiceRead.from_stored`), and the whole sync, including reading
the settings, runs after the commit inside a `try`: any error is only a warning, the request succeeds.


```mermaid
flowchart TD
    trig["storage create or delete,<br/>connect_chats (startup, api sign-in),<br/>root changes telegram.chat_folder"] --> root["StorageService.sync_folder:<br/>root settings from users.settings (from_stored)"]
    root --> en{"chat_folder?"}
    en -->|yes| ids["tg_chat_id of all storages"]
    en -->|no| none["empty list"]
    ids --> tg["TelegramClient.sync_folder:<br/>messages.getDialogFilters, folder by title TCloud"]
    none --> tg
    tg --> peers["channels → input peers, at most 100 / 200 with Premium;<br/>an unavailable channel is a warning"]
    peers --> empty{"peers empty?"}
    empty -->|yes| del["folder exists → updateDialogFilter(id) without a filter = delete"]
    empty -->|no| upd["updateDialogFilter: id of our folder or the first free 2..255,<br/>include_peers, emoji and colour kept, pinned reset"]
    root -. "any error" .-> log
    tg -. "any error" .-> log["warning in the log, request succeeds"]
```

When it syncs: after a storage is created or deleted (personal ones with their account included), after connecting from `TELEGRAM_CHATS` (on every startup
and API session sign-in), when root changes `telegram.chat_folder` (`PATCH` or `DELETE /api/account/settings`).
Any error (folder limit, flood, no session) is only a warning in the log: the request succeeds anyway. A folder changed by hand
in Telegram is overwritten by the next sync.

## How many channels can still be created

`GET /api/account` → `{telegram_connected, premium, file_limit, channels_used, channels_limit, previews_enabled, antivirus_enabled, webdav_enabled}`.
`file_limit` is the size of one Telegram message (2000/4000 MiB), that is the size of a **part** of a big file; the file size
is no longer limited by it (flows/uploads.md, "Big files in parts").
`previews_enabled` is root's `uploads.previews` setting (flows/settings.md), always present, independent of Telegram; the frontend
hides the dashboard "Previews" block by it. `antivirus_enabled` is root's `uploads.antivirus` setting, the same way, and `webdav_enabled` is root's `webdav.enabled` (the frontend hides network drives by it). `channels_used` is how many channels and
supergroups the API session account is in: all dialogs from all folders, including the archive (`iter_dialogs` without `folder`),
whose entity is a `Channel` (broadcast channels, supergroups and gigagroups, own and foreign, tcloud storages and any
others). Not counted: basic groups (`Chat`), private chats, bots, channels the account left or was banned from
(`ChannelForbidden`, they are not among the dialogs). Exactly this is what Telegram limits with `channels_limit_default` /
`channels_limit_premium` and answers `CHANNELS_TOO_MUCH` to when a storage is created, so the number matches what
the Telegram app shows (channels + supergroups in all folders and the archive). `channels_limit` is 500, or 1000 with Premium.
Counting is one pass over the dialogs and it is slow, so `channels_used` and `premium` are cached in Redis
(`tcloud:account:channels`, `tcloud:account:premium`, TTL `REDIS_CACHE_TTL`, 180 s; the same `premium` gives the part size of
a big file in `worker-telegram`). Creating and deleting a storage (with its channel), connecting a channel from `TELEGRAM_CHATS` and a new sign-in to the
API session delete both keys, so tcloud's own changes show at once; changes in Telegram itself (joining channels,
leaving, Premium) reset the cache through Telegram events (section "Telegram events"), and the TTL is a safety net if an event
was lost. Telegram did not answer (flood, network, session revoked) → `channels_used: null`, the other fields as usual, the error
is not cached. Until root signs in to the API session, the endpoint answers `200` with `telegram_connected: false` and `null`
in all Telegram fields (`premium`, `file_limit`, `channels_used`, `channels_limit`); after sign-in
`telegram_connected: true` and `premium` is read from Telegram.

```mermaid
flowchart TD
    get["GET /api/account"] --> auth{"api session signed in?"}
    auth -->|no| off["telegram_connected false, other fields null"]
    auth -->|yes| prem{"Redis account:premium exists?"}
    prem -->|no| me["get_me().premium → SET EX 180"]
    prem -->|yes| cache{"Redis account:channels exists?"}
    me --> cache
    cache -->|yes| hit["channels_used from cache"]
    cache -->|no| count["iter_dialogs: count of dialog.is_channel"]
    count -->|ok| put["SET account:channels EX 180"]
    count -->|Telegram error| nul["channels_used null, not cached"]
    reset["storage create, delete with channel,<br/>TELEGRAM_CHATS, api session sign-in,<br/>Telegram events"] -. "DEL account:*" .-> prem
```

## Channel info cache

The title, description and "has a photo" of each channel (`StorageService.channel_infos`) come from Redis
`tcloud:channel:{chat_id}` (JSON, TTL `REDIS_CACHE_TTL`, 180 s); only channels without an entry go to Telegram
(`GetFullChannel`, which used to take up to 10 s), one `GetFullChannel` per channel (title and photo come from its `chats`, there is no separate
`GetChannels`), up to 5 channels in parallel (`CHANNELS_PARALLEL`), and the answer goes into the cache at once. So `GET /api/storages`, `GET /api/storages/{id}` and search (storage
names in the results) do not wait for Telegram on every request. Our own changes show at once: `PATCH`, `PUT`/`DELETE …/photo`
and storage deletion delete the key (together with the avatar `channel_photo:{chat_id}`). A rename by hand in Telegram or a channel deleted there shows within
3 min. Telegram unavailable (network, flood, session): a warning in the log, cached channels are returned as they are, the rest as
`available: false` (the whole list used to answer `503`).

## Telegram events

The caches above (`channel:*`, `channel_photo:*`, `account:*`) live 180 s, but changes made in Telegram itself show
almost at once: the API session client (the only one with `receive_updates=True`) registers a raw handler (`events.Raw`)
through `TelegramClient.watch` together with `MessageDeleted` in `AuthService.connect`, and only then calls `catch_up()`.
The handler never goes to Telegram (no `GetFullChannel`), it only deletes Redis keys; fresh data is read on
the next request.

| Telegram update | When it arrives | What is deleted |
|---|---|---|
| `UpdateChannel` | the channel's info or our membership changed: rename, photo, channel deleted, we left or were kicked; joining any channel | `channel:{chat_id}`, `channel_photo:{chat_id}`, `account:*` (`channels_used`) |
| `UpdateNewChannelMessage` with a service `MessageActionChatEditTitle` / `EditPhoto` / `DeletePhoto` | a new channel title or photo | the same |
| `UpdateUser` with our account id (`me.id`, remembered in `start`) | the account info changed, Premium included | `account:*` |

The handlers live on the Telethon client object, so they survive reconnects (`ensure_connected` calls the same
`connect()`, which restarts the update loop; Telethon catches up on what was missed with `getDifference` from the state in
the session file). A new sign-in to the API session creates a new client, and `connect()` registers the handlers on it. A Redis
error in a handler is only logged. Events lost entirely (a long downtime, a failure) are covered by the 180 s TTL.

A channel description changed in Telegram itself sends no update (neither `UpdateChannel` nor a service
message; verified live): the new description shows only after `channel:{chat_id}` expires, within
180 s. A description change through tcloud (`PATCH`) shows at once.

```mermaid
sequenceDiagram
    participant TG as Telegram
    participant C as TelegramClient (api, receive_updates)
    participant A as AuthService.forget_channel / forget_account
    participant R as Redis
    TG-->>C: UpdateChannel / service message EditTitle, EditPhoto, DeletePhoto
    C->>A: channel_changed(chat_id)
    A->>R: DEL channel:{chat_id}, channel_photo:{chat_id}, account:premium, account:channels
    TG-->>C: UpdateUser (our id)
    C->>A: account_changed()
    A->>R: DEL account:premium, account:channels
    Note over C,R: no calls to Telegram, the next request reads again
```

## Read and write activity (indicators)

`GET /api/storages/activity` → `[{storage_id, read, write}]`, one entry for every storage the
user sees (like `GET /api/storages`), `true` means a read or write operation is running on the storage **right now**, or it
finished less than 1 s ago (`ACTIVITY_TAIL`, so short operations get to blink), no matter who runs it and
from which device. Designed for polling every 1–3 s: one `SELECT` of storages and one `ZCOUNT` pipeline in Redis, no
calls to Telegram.

| Flag | What sets it |
|---|---|
| `read` | `GET /api/files/{id}/download` while the stream runs, until the last byte or a client disconnect (`services/file.tracked`); an archive build (`archives.build`) and preview backfill while the worker reads |
| `write` | sending to Telegram (`uploads.telegram`) while the worker works on the task, including the FloodWait wait and replacing the old message; `DELETE /api/files/{id}` and `DELETE /api/folders` while the deletion in Telegram runs |

Previews (`/thumb`), listings and metadata do not count as reads. Every operation is `TaskStore.active(storage, kind)`
(an async context): the operation's `uuid` member in the zset `tcloud:activity:{storage_id}:{read|write}` with an "alive until" score
(unix time). At the start and every second while the operation runs, score = now + 5 s (`ACTIVITY_TTL`); on leaving the
context (success, error, task cancel and client disconnect: Starlette cancels the response, the body generator closes
and leaves the context; the exit write is under `asyncio.shield`) score = now + 1 s (`ACTIVITY_TAIL`). The flag is whether
there is a member with score > now (`ZCOUNT`), so several parallel operations count independently and the end of one does not
turn off another. If a process dies mid-operation, its member simply goes stale within ≤ 5 s. Expired members are cleaned
on every write, the whole key lives 5 s from the last write.

```mermaid
sequenceDiagram
    participant O as operation (stream, send, delete)
    participant R as Redis zset activity:{storage}:{kind}
    participant F as GET /api/storages/activity
    O->>R: ZADD op = now+5 (start)
    loop every 1 s while running
        O->>R: ZADD op = now+5
    end
    O->>R: ZADD op = now+1 (end, error, cancel, client disconnect)
    F->>R: ZCOUNT (now, +inf) per key
    R-->>F: > 0 → true
```

## Connecting from `.env`

`TELEGRAM_CHATS=-1001234567890,-1009876543210`: only ids of existing channels. At startup every id not yet
in the DB is checked (a channel, no username, we are the owner or an admin with rights to post, delete and change info)
and connected. One that fails the check is an error in the log, the rest are connected. A repeated start duplicates nothing. A storage deleted through the API whose id is still in `TELEGRAM_CHATS` is connected again on the next
start (if the channel was kept with `keep_channel=true`): remove the id from `.env`.
