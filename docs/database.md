# Database

PostgreSQL 19 in prod (18 in the tests), SQLAlchemy 2 async (asyncpg), Alembic migrations in `src/infrastructure/database/migrations/`.

Two roles in prod (deployment.md, "Least privilege and container hardening"): the owner `POSTGRES_USER` (the image
superuser, owns every table, runs Alembic in the one-shot `migrate` service) and the app role `POSTGRES_APP_USER`
(`tcloud_app`: `SELECT/INSERT/UPDATE/DELETE` on all tables of `public`, `USAGE/SELECT` on sequences, nothing else), used by
the API and the workers. `migrate` re-applies the grants after every upgrade (`database/roles.py`), so a new migration
never has to grant anything. The app never runs DDL; a new feature that needs it belongs in a migration.
All primary keys are UUIDs (v7, generated in Python).

Models are in `src/infrastructure/database/models/` (class `*DB`), the `id`/`created_at`/`updated_at` mixins in `mixins/`.

```mermaid
erDiagram
    users ||--o{ refresh_tokens : "user_id, CASCADE"
    users ||--o{ api_keys : "user_id, CASCADE"
    users ||--o{ folder_grants : "user_id, CASCADE"
    users |o--o{ storages : "owner_id, SET NULL"
    storages ||--o{ folder_grants : "storage_id, CASCADE"
    storages ||--o{ grant_invitations : "storage_id, CASCADE"
    users |o--o{ grant_invitations : "user_id, invited_by, CASCADE"
    storages ||--o{ folders : "storage_id, CASCADE"
    storages ||--o{ files : "storage_id, CASCADE"
    files ||--o{ file_parts : "file_id, CASCADE"
    storages ||--o{ share_links : "storage_id, CASCADE"
    folders |o--o{ share_links : "folder_id, CASCADE"
    files |o--o{ share_links : "file_id, CASCADE"
    users ||--o{ share_links : "created_by, CASCADE"
    users ||--o{ webdav_credentials : "user_id, CASCADE"
    storages ||--o{ webdav_credentials : "storage_id, CASCADE"
    folders ||..o{ files : "logically folder_path = path, no FK"
    storages ||--o{ trash_entries : "storage_id, CASCADE"
    users |o--o{ trash_entries : "deleted_by, SET NULL"
    trash_entries |o--o{ files : "trash_id, CASCADE"
    trash_entries |o--o{ folders : "trash_id, CASCADE"

    users {
        uuid id PK
        text login "UNIQUE lower(login)"
        text password_hash "argon2"
        text role "root, admin, user; one root"
        bool blocked
        bool pending "self-registered, waits for approval"
        bool can_share "may create public links"
        int failed_logins
        timestamptz locked_until
        timestamptz last_login_at
        jsonb settings "only keys that were set"
        timestamptz created_at
        timestamptz updated_at
    }
    refresh_tokens {
        uuid id PK
        uuid user_id FK
        text token_hash UK "HMAC-SHA256"
        uuid access_jti
        text user_agent
        text ip_address
        timestamptz signed_in_at
        timestamptz expires_at
        bool revoked
        timestamptz created_at
    }
    api_keys {
        uuid id PK
        uuid user_id FK
        text name
        text key_hash UK "HMAC-SHA256"
        timestamptz last_used_at
        timestamptz created_at
    }
    folder_grants {
        uuid id PK
        uuid user_id FK
        uuid storage_id FK
        text path "empty = whole storage"
        bool recursive
        bool can_read
        bool can_upload
        bool can_delete
        timestamptz created_at
        timestamptz updated_at
    }
    grant_invitations {
        uuid id PK
        uuid storage_id FK
        text path "empty = whole storage"
        text login "lowercased, as typed"
        uuid user_id FK "only for an active user"
        uuid invited_by FK
        bool recursive
        bool can_read
        bool can_upload
        bool can_delete
        timestamptz expires_at
        timestamptz created_at
        timestamptz updated_at
    }
    storages {
        uuid id PK
        bigint tg_chat_id UK "title and photo only in Telegram"
        uuid owner_id FK "creator; NULL = admin-only"
        boolean personal "one per account"
        text dav_name UK "WebDAV drive name, set once"
        timestamptz created_at
        timestamptz updated_at
    }
    folders {
        uuid id PK
        uuid storage_id FK
        text path "a/b/c; the root has no row"
        uuid trash_id FK "NULL = live, else in the trash"
        timestamptz created_at
        timestamptz updated_at
    }
    files {
        uuid id PK
        uuid storage_id FK
        text folder_path
        text name
        bigint size "plaintext size"
        text mime
        text kind
        text sent_as
        int width
        int height
        float duration
        text sha256
        bigint tg_message_id
        bytea encryption_header "NULL = plaintext"
        bytea thumbnail "deferred, our preview"
        uuid trash_id FK "NULL = live, else in the trash"
        timestamptz created_at
        timestamptz updated_at
    }
    share_links {
        uuid id PK
        uuid storage_id FK
        uuid folder_id FK "NULL = storage or file link"
        uuid file_id FK "NULL = storage or folder link"
        uuid created_by FK
        text token_hash UK "SHA-256 of the token"
        text label
        bool can_read
        bool can_upload
        text password_hash "argon2, NULL = no password"
        timestamptz expires_at
        bigint max_file_size
        bigint max_upload_bytes
        bigint uploaded_bytes
        timestamptz created_at
        timestamptz updated_at
    }
    trash_entries {
        uuid id PK
        uuid storage_id FK
        text kind "file or folder"
        text path "original path inside the storage"
        bigint size "bytes at delete time"
        int files "files at delete time"
        uuid deleted_by FK
        timestamptz created_at "deleted_at"
        timestamptz purge_at
    }
    webdav_credentials {
        uuid id PK
        uuid user_id FK
        uuid storage_id FK
        bytea secret "AES-GCM with APP_ENCRYPTION_KEY"
        timestamptz created_at
        timestamptz updated_at
    }
    file_parts {
        uuid file_id PK,FK
        int index PK
        bigint tg_message_id
        bigint offset "in Telegram message bytes"
        bigint size
    }
```

`folder_grants.path` and `files.folder_path` are text, not references to `folders`: a grant may point to a folder that
does not exist yet and survives its deletion, and files and folders are linked by path (flows/users.md, flows/folders-and-files.md).

| Table | What it stores | Indexes and why |
|---|---|---|
| `storages` | `id`, `tg_chat_id`, `dav_name` (WebDAV drive name, a slug of the title assigned once, flows/webdav.md), `owner_id` (the user who created it, `NULL` for storages created before `0016`, connected from `TELEGRAM_CHATS` or whose owner was deleted: only admins reach those; flows/storages.md "Owners"), `personal` (the one storage that lives and dies with its account, flows/storages.md "Personal storages"), dates. Title, description, photo live only in Telegram | `UNIQUE(tg_chat_id)`: a channel is connected once; `UNIQUE(dav_name)`: the drive lookup on every WebDAV request and name clash checks; `ix_storages_owner_id`: the owned storages of the actor on every request; partial `ux_storages_personal UNIQUE(owner_id) WHERE personal`: one personal storage per account, its lookup and the search for accounts without one; FK `ON DELETE SET NULL` |
| `folders` | `storage_id`, `path` (`a/b/c`, without the root), `trash_id` (flows/trash.md) | partial `ux_folders_path UNIQUE(storage_id, path) WHERE trash_id IS NULL` (`0020`: a trashed folder does not block a new one with the same path); partial `ix_folders_trash (trash_id) WHERE trash_id IS NOT NULL`: restore and purge of an entry, FK cascade; `(storage_id, path text_pattern_ops)`: `LIKE 'a/%'` for child folders and recursive delete; GIN `pg_trgm` on `lower(path)`: folder search by name |
| `users` | `login` (case-insensitive), argon2 `password_hash`, `role` (`root`/`admin`/`user`), `blocked`, `pending` (self-registered and not yet approved, flows/users.md "Registration"), `can_share` (may create and edit public share links; admins and root always may, flows/shares.md), `failed_logins`, `locked_until`, `last_login_at`, `settings` (JSONB, only keys the user set, `'{}'` means all defaults; flows/settings.md) | `ux_users_login_lower` `UNIQUE(lower(login))`: sign-in, registration and creation look logins up ignoring case, and `Bob`/`bob` cannot coexist; partial `ix_users_pending (created_at) WHERE pending`: the pending cap count and `GET /api/users?pending=true`; partial `UNIQUE(role) WHERE role = 'root'`: a single root |
| `refresh_tokens` | `user_id`, HMAC `token_hash`, `access_jti`, user agent, IP, `signed_in_at`, `expires_at`, `revoked` | `UNIQUE(token_hash)`: lookup on refresh; `user_id`: a user's sessions, revoking all of them |
| `api_keys` | `user_id`, `name`, HMAC `key_hash`, `last_used_at` | `UNIQUE(key_hash)`: `X-API-Key` check; `user_id`: key list |
| `folder_grants` | `user_id`, `storage_id`, `path` (folder without the root, `''` is the whole storage), `recursive`, `can_read`, `can_upload`, `can_delete` | `UNIQUE(user_id, storage_id, path)`: one grant per folder, and the user's grants on every request; `storage_id`: cascade delete with the storage and the owner's grant list `GET /api/storages/{id}/grants` |
| `grant_invitations` | `storage_id`, `path`, `login` (lowercased, as typed by the inviter), `user_id` (only when the login belonged to an active `user` at invite time), `invited_by`, `recursive`, `can_read`, `can_upload`, `can_delete`, `expires_at`, dates | `UNIQUE(storage_id, path, login)`: the upsert of a repeated invitation and the owner's list by storage; `ix_grant_invitations_user_id`: the invitee's list; `ix_grant_invitations_invited_by`: cascade delete with the inviter; all FKs `ON DELETE CASCADE` |
| `files` | path (`folder_path` + `name`), size, MIME, type (`photo/video/audio/animation/document`), `sent_as`, dimensions, duration, `sha256`, `tg_message_id`, `encryption_header` (encryption header, `NULL` means the file is plaintext; security.md), `thumbnail` (our preview of an encrypted file, encrypted with its key; `NULL` for plaintext files, types without previews, generation errors and encrypted files uploaded before `0009` until `POST /api/files/previews/backfill` fills them; the column is `deferred`, listings do not read it; storage stats use `octet_length(thumbnail)`, which for a TOAST value is the size from the pointer without reading TOAST, so a separate size column is not needed), `trash_id` (`NULL` = live; set = the file is in that trash entry, every read path filters `trash_id IS NULL`, flows/trash.md) | partial `ux_files_path UNIQUE(storage_id, folder_path, name) WHERE trash_id IS NULL`: one live file per path (`0020`); partial `ix_files_trash (trash_id) WHERE trash_id IS NOT NULL`: an entry's files for restore, lost counts and purge batches; `(storage_id, folder_path text_pattern_ops)`: listing, folder sizes and subtree delete; `UNIQUE(storage_id, tg_message_id)`; `sha256`; search (flows/folders-and-files.md, "Search"): GIN `pg_trgm` on `lower(name)` for name substrings, `name` for name sort (listings), `name COLLATE tcloud_ru` / `name COLLATE tcloud_en` for search name sort in the interface language, `kind`, `mime` (and format grouping), `size`, `updated_at` for filters and sorts, `created_at` for the activity map window, partial `storage_id WHERE encryption_header IS NOT NULL` for the `encrypted` filter; partial `(kind, id) WHERE encryption_header IS NOT NULL AND thumbnail IS NULL` for preview backfill; partial `id WHERE thumbnail IS NOT NULL` for clearing all previews in batches (`DELETE /api/files/previews`); folder listing keyset indexes (`0013`): `(storage_id, folder_path, name COLLATE tcloud_ru|en, id)`, `(storage_id, folder_path, type COLLATE …, name COLLATE …, id)` (type is `coalesce(nullif(lower(substring(name, '\.([^.]*)$')), ''), kind)`), `(storage_id, folder_path, size|updated_at|created_at, id)` for `GET /api/folders` by each sort |
| `file_parts` | parts of a file that did not fit into one Telegram message (flows/uploads.md, "Big files in parts"): `index` (0…), `tg_message_id`, `offset` and `size`, the part's place in the stored stream (ciphertext for encrypted files, the file itself for plaintext ones). Rows exist **only** for multi-part files; part 0 is the same `files.tg_message_id`; `files.size`/`sha256` describe the whole plaintext file, stats still count only `files` | `PRIMARY KEY(file_id, index)`: a file's parts in order (download, archive, delete); `ix_file_parts_message (tg_message_id)`: a Telegram message deletion event finds the file by any part (joined on `files.storage_id`; message ids are unique only within a channel, so there is no unique index on `tg_message_id`); `file_id` `ON DELETE CASCADE` |

| `trash_entries` | one row per delete action while the trash is on (flows/trash.md): `storage_id`, `kind` (`file`/`folder`), `path` (original path inside the storage), `size` and `files` at delete time, `deleted_by`, `created_at` (= deleted at), `purge_at` (deleted at + the storage owner's retention; set to `now()` by "delete forever" and "empty trash") | `ix_trash_entries_storage (storage_id, created_at)`: the list filtered by storage, newest first; `ix_trash_entries_created_at`: the list over all storages; `ix_trash_entries_purge_at`: the purge job's next expired entry and the hidden "purging" count; `ix_trash_entries_deleted_by`: a grantee's own entries and the `SET NULL` on user delete; `storage_id` `ON DELETE CASCADE`. `files.trash_id`/`folders.trash_id` reference it `ON DELETE CASCADE`, so dropping the entry removes what is left of it |
| `share_links` | public links (flows/shares.md): target (`storage_id`, optional `folder_id` or `file_id`), `created_by`, SHA-256 `token_hash` (the token itself is never stored), `label`, mode `can_read`/`can_upload` (`CHECK` at least one; a file link cannot upload), argon2 `password_hash`, `expires_at`, `max_file_size`, `max_upload_bytes`/`uploaded_bytes` (the counter is changed by single conditional `UPDATE`s) | `UNIQUE(token_hash)`: the lookup on every public request; `ix_share_links_storage_id`: the storage's links and close of a whole storage; `ix_share_links_folder_id`, `ix_share_links_file_id`: FK cascades and close of a folder (`folder_id IN (folders below)`, `file_id IN (files below)`, via the `folders`/`files` prefix indexes); `ix_share_links_created_by`: "links I created" and the cascade on user delete |
| `webdav_credentials` | the WebDAV drive password of a user for a storage (flows/webdav.md): `secret` = nonce + AES-256-GCM ciphertext under `APP_ENCRYPTION_KEY`, bound to `webdav:{user_id}:{storage_id}`; retrievable, never logged | `UNIQUE(user_id, storage_id)`: the lookup on every WebDAV request, the upsert on regenerate and the user's drive list (leading `user_id`); `ix_webdav_credentials_storage_id`: cascade delete with the storage; both FKs `ON DELETE CASCADE` |

`_`, `%` and `\` are escaped before `LIKE` (`\` is forbidden in paths, so it is the escape character; a search string may contain it).
The `pg_trgm` extension is created by migration `0006` (`CREATE EXTENSION IF NOT EXISTS`; `postgres:18` ships it as trusted,
so the DB owner does not need superuser). `lower()` follows the DB locale: the `postgres:18` image creates the cluster with
`en_US.utf8`, so Cyrillic and other Unicode are lowercased; in a cluster with the `C` locale Cyrillic search
becomes case-sensitive.
Name sort in search uses the ICU collations from migration `0010` (the `postgres:18` image is built with ICU 76):
`tcloud_ru` (`ru-u-kn-kr-cyrl-latn`: Cyrillic before Latin, `ё` next to `е`) and `tcloud_en`
(`en-u-kn-kr-latn-cyrl`: Latin before Cyrillic); `kn` sorts numbers by value (`b2` before `b10`). Case-insensitive at the
primary level, spaces and punctuation are not skipped. The indexes `ix_files_name_ru`/`ix_files_name_en` are expressions with `COLLATE`,
SQLAlchemy reflection cannot tell them apart, so `migrations/env.py` excludes them from the autogenerate comparison
(`COLLATED_INDEXES`); `ix_files_list_name_*` and `ix_files_list_type_*` are listed there too.
Upload tasks are not stored in the DB: the queue is RabbitMQ, status and progress are in Redis (see background-tasks.md).

## Migrations

| Revision | What |
|---|---|
| `0001` | storages, folders, files, tasks |
| `0002` | `tasks.path`, `tasks.batch_id`, indexes for batches and lists, uniqueness of an active path |
| `0003` | the `tasks` table is dropped: upload state moved to Redis |
| `0004` | `users`, `refresh_tokens`, `api_keys`, `folder_grants` (flows/users.md) |
| `0005` | `files.encryption_header` for files with `encrypt=true` |
| `0006` | `pg_trgm`, search indexes on `files` and `folders` |
| `0007` | `files.created_at` for the activity map |
| `0008` | `users.settings` (JSONB): user defaults |
| `0009` | `files.thumbnail`: encrypted preview of encrypted files |
| `0010` | ICU collations `tcloud_ru`/`tcloud_en` and `name COLLATE …` indexes for language-aware search sort |
| `0011` | partial index `ix_files_missing_preview` for preview backfill |
| `0012` | partial index `ix_files_preview` for clearing previews |
| `0013` | keyset indexes `ix_files_list_*` for paginated folder listing |
| `0014` | data: MIME by extension (`text/plain`, `text/markdown`, …) for documents stored as `application/octet-stream` |
| `0015` | `file_parts` and `ix_file_parts_message`: files bigger than one Telegram message |
| `0016` | `users.pending`, `ix_users_pending`; `UNIQUE(login)` replaced by `ux_users_login_lower` (the upgrade stops with the list of clashing logins if two users differ only by case: rename or delete one and rerun); `storages.owner_id` + `ix_storages_owner_id` |
| `0017` | `share_links` with its indexes and checks (flows/shares.md) |
| `0018` | `users.can_share` (default `false`) |
| `0019` | `grant_invitations` (flows/storages.md "Invitations") |
| `0020` | `trash_entries`, `files.trash_id`, `folders.trash_id` with partial `ix_*_trash`; `UNIQUE(storage_id, folder_path, name)` and `UNIQUE(storage_id, path)` replaced by partial unique indexes `ux_files_path`/`ux_folders_path` `WHERE trash_id IS NULL` (flows/trash.md); the downgrade deletes trashed rows (their Telegram messages stay) |
| `0021` | `storages.dav_name` (unique) and `webdav_credentials` (flows/webdav.md) |
| `0022` | `storages.personal` and partial unique `ux_storages_personal`; the oldest storage of every `user`-role owner becomes personal, the API renames it and creates missing ones (flows/storages.md "Personal storages"); the downgrade drops only the mark |
| `0023` | stored themes `lavender` and `clay` become `light`, `sunset` and `navy` become `dark` (flows/settings.md); the downgrade changes nothing |

New revision: `uv run alembic revision --autogenerate -m "..."`. Existing files are never edited.
`tests/integration/test_migrations.py` checks that the models match the migrations and that everything downgrades to `base` and back.
