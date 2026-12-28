# Trash

The owner's decision: deleting a file or a folder moves it to the trash instead of deleting it from Telegram, when the
trash is on. The mark lives only in our DB: Telegram messages stay untouched (no caption edits) until the purge.
One trash entry per delete action: a folder with its whole subtree is one entry with its size and file count, and
restore brings back the whole entry.

Code: `src/application/services/trash.py` (`move_file`, `move_folder`, `TrashService`, `TrashPurger`),
`src/infrastructure/database/repositories/trash.py`, `src/api/routes/trash.py`, migration `0020`.

## Settings

Per account, the `trash` group of the user settings (flows/settings.md): `enabled` (default `true`) and
`retention_days` (`1`, `7`, `30` or `90`, default `30`). The **storage owner's** setting applies to every delete in their
storages, whoever deletes (a grantee, an admin, root); storages without an owner use root's setting. The delete reads it
(`trash_policy`: `storages.owner_id` → that user's `settings`, else root's). Trash off → the delete goes to Telegram at once,
exactly as before.

## What goes to the trash

- `DELETE /api/files/{id}` (`FileService.delete`) and `DELETE /api/folders?path=` (`FolderService.delete`): rights are
  checked as before (`delete` on the folder, the whole subtree for a folder), then `move_file`/`move_folder` create the entry
  and set `trash_id` on the rows. `POST /api/storages/{id}/clear` (`FolderService.clear`) is the same delete of the storage root: one
  `folder` entry with an empty path (`path` = `tcloud/<storage>`, `name` = the storage name), nothing is recorded for an empty storage. Any future delete path (WebDAV `DELETE`) calls the same service methods.
- Not the trash: `on_conflict=replace` of an upload (the old version is deleted from Telegram right after the new one is
  committed, as before), `restore` with `on_conflict=replace` (the live file in the way is deleted at once), storage delete
  (the channel goes, rows and entries cascade).
- A `replace` upload whose target was moved to the trash while the upload ran still wins: the pipeline writes the new
  version into the same row with `trash_id = NULL` (the file is live again), and that trash entry is left without the file
  (shown as `lost`, delete it forever).
- Undo: `DELETE /api/files/{id}` answers `200 {"trash_id": "…"}` and `DELETE /api/folders` answers
  `{path, deleted_files, trash_id}` (`POST /api/storages/{id}/clear` too); `trash_id` is `null` when the trash was off (nothing to undo). There is no bulk delete
  endpoint: a multi-select delete is one `DELETE` per item, so the client collects the returned `trash_id`s and undoes
  with `POST /api/trash/{trash_id}/restore` for each.

## Invisible everywhere

Trashed rows have `files.trash_id`/`folders.trash_id` set; every query that serves users filters `trash_id IS NULL`:
`FileRepository` (`get_with_chat`, `get_many_with_chat`, `get_by_path`, `list_page`, `get_below`, `sizes_below`,
`search`, `activity`, `mime_counts`, `get_messages_below`), `FolderRepository` (`get_by_path`, `exists`, `get_children`,
`search`, `delete_with_children`), `StorageRepository.get_stats`. So listing, folder sizes and counters, search and MIME
facets, the activity map, storage stats, archives (queued and when built: a file trashed meanwhile counts as deleted), uploads'
conflict checks and `replace` targets, `GET /api/files/{id}` and downloads never see them.

Links and grants:

- a share link whose folder or file is trashed does not resolve (`404 share_not_found`, `ShareRepository.get_valid`), is
  left out of `GET /api/storages/{id}/shares`, "my links" and the `access` marks; it works again after restore (the rows
  keep their ids) and dies on purge by the FK cascade;
- a grant on the path of a trashed folder is left out of the `access` marks and of `GET /api/storages/{id}/access` (unless a
  live folder exists at that path again); it is kept, so it works again after restore; the purge deletes grants on the
  entry's folder paths where no live folder exists;
- unique names ignore trashed rows (partial unique indexes `ux_files_path`, `ux_folders_path`), so a new file or folder with
  the same name can be created while the old one is in the trash.

## Who sees what

| Caller | Sees and restores | Delete forever, empty |
|---|---|---|
| root, admin | every entry | yes |
| storage owner | every entry of their storages | yes, their storages |
| grantee | only entries they deleted themselves, and only while they still have `delete` on the path (`delete` on the parent folder for a file, recursive `delete` covering the folder for a folder) | no (`403 forbidden`) |

Entries the caller may not see answer `404 trash_entry_not_found`. The rule is one SQL condition
(`repositories/trash.visible`, built from `access.read_scopes(actor, permission=delete)`), so paging and totals are exact.

## Endpoints

| Request | Response |
|---|---|
| `GET /api/trash?storage_id=&limit=50&offset=0` | `200` `{items, total, limit, offset, has_more, purging}`, newest first; `limit` ≤ 200; `purging` = entries already queued for purge (hidden from `items`) |
| `POST /api/trash/{id}/restore?on_conflict=replace\|keep_both` | `200` `{path, kind, restored_files, lost_files, replaced, renamed}` |
| `DELETE /api/trash/{id}` | `200` `{entries: 1, files}`: queued for purge |
| `DELETE /api/trash?storage_id=` | `200` `{entries, files}`: every entry of the storage queued; without `storage_id`: every storage the caller owns (admins, root: all) |
| `GET/PATCH /api/account/settings` | the `trash` group: `{"enabled": true, "retention_days": 30}` |

An item:

```json
{
  "id": "0193…",
  "storage_id": "0192…",
  "storage_name": "Photos",
  "path": "tcloud/0192…/trip/day",
  "name": "day",
  "kind": "folder",
  "size": 123456,
  "files": 12,
  "deleted_by": "alice",
  "deleted_at": "2026-12-09T10:00:00Z",
  "purge_at": "2027-01-08T10:00:00Z",
  "lost": false,
  "lost_files": 0
}
```

`deleted_by` is `null` when that user was deleted. `size` and `files` are taken at delete time.

Errors:

| Code | When |
|---|---|
| `404 trash_entry_not_found` | unknown, invisible to the caller, or already queued for purge |
| `409 conflict` | restore: a live file exists at the path; a file entry adds `suggested_name`, a folder entry `conflicts` (how many files clash); repeat with `on_conflict`. Also with `replace` when a new version was uploaded meanwhile |
| `410 trash_item_lost` | restore of a file entry whose Telegram message (or a part) was deleted meanwhile; delete it forever |
| `403 forbidden` | a grantee calls delete forever or empty for a storage; empty for a storage the caller does not own |
| `422 validation_error` | bad `on_conflict` (only `replace`, `keep_both`), `limit`, `retention_days` outside 1/7/30/90 |

## Restore

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API (TrashService.restore)
    participant DB as PostgreSQL
    participant TG as Telegram
    C->>A: POST /api/trash/{id}/restore?on_conflict=
    A->>DB: entry (purge_at > now), visible to the caller? else 404
    A->>DB: files left in the entry
    alt file entry, nothing left
        A-->>C: 410 trash_item_lost
    end
    A->>DB: clashes: entry files with a live file at the same path
    alt clashes and no on_conflict
        A-->>C: 409 conflict (suggested_name / conflicts)
    else replace
        A->>TG: delete the live files' messages (and parts)
        A->>DB: DELETE those live files if they still point to these messages, commit
        alt a live file is at the path again (uploaded meanwhile)
            A-->>C: 409 conflict, the new version and the trash entry stay
        end
    else keep_both
        A->>DB: rename the restored files name-2.ext (free among live, entry and locked paths)
    end
    A->>DB: drop trashed folder rows shadowed by a live folder, trash_id = NULL on the rest and on the files
    A->>DB: ensure the parent folders (the folder itself for a folder entry)
    A->>DB: DELETE the entry, commit
    A-->>C: 200 {path, restored_files, lost_files, replaced, renamed}
```

- Back to the original path; missing parent folders are recreated. A folder entry merges into a live folder created at the
  same path meanwhile: the trashed folder row is dropped (share links on that trashed folder row go with it), the live one stays.
- Restore needs no Telegram call unless `replace` deletes live files.
- `replace` answers `409 conflict` when a new version was uploaded to the path while the old one was being deleted;
  repeat the request to replace that version too.

## Lost messages

A message deleted by hand in the channel (`events.MessageDeleted` → `FileService.forget_messages`) drops the file row, trashed
or not (and the other parts, as for live files). The entry stays: `lost_files = files − rows left`, `lost = lost_files > 0`.
A file entry with no row left refuses restore with `410 trash_item_lost`; a folder entry restores what is left and reports
`lost_files`. The purge tolerates messages already gone (`messages.DeleteMessages` ignores missing ids).

## Purge

```mermaid
flowchart TD
    loop["TrashPurger.run in the API,<br/>every TELEGRAM_TRASH_PURGE_INTERVAL s"] --> auth{"API Telegram session<br/>authorized?"}
    auth -->|no| loop
    auth -->|yes| next["next entry with purge_at ≤ now<br/>(ix_trash_entries_purge_at)"]
    next -->|none| loop
    next --> batch["up to TELEGRAM_TRASH_PURGE_BATCH files<br/>of the entry, their messages + parts"]
    batch -->|files| del["telegram.delete (TelegramClient wrapper)<br/>activity:{storage}:write"]
    del -->|FloodWait| wait["sleep the asked seconds,<br/>retry the same batch"] --> del
    del -->|unavailable, unauthorized| stop["pass ends, warning,<br/>next pass retries"]
    del -->|other Telegram error| warn["warning, messages left"] --> rows
    del -->|ok| rows["DELETE those files if they still point<br/>to these messages (parts cascade), commit"]
    rows --> pause["sleep TELEGRAM_TRASH_PURGE_PAUSE s"] --> next
    batch -->|no files left| drop["DELETE grants on the entry's folder paths<br/>without a live folder; DELETE the entry<br/>(folders and share links cascade)"] --> next
```

- Expired entries (deleted at + retention) and entries queued by "delete forever"/"empty" (`purge_at = now()`) take the same
  path. Queued entries disappear from `GET /api/trash` at once and are counted in `purging`, which is the progress of a
  large purge; `DELETE` returns how many entries and files were queued.
- Slow on purpose (bulk deletes look suspicious to Telegram): small batches, a pause between them, one entry at a time, only
  in the API process (one uvicorn process, so one purger). The purge runs under `with background():` (telegram-guard.md):
  its deletes only take free slots of the account-wide `delete` pace at `rate / background_slowdown`, and an open circuit
  breaker (`telegram_paused`) stops the run before the batch's rows are dropped, so nothing is left orphaned in Telegram.
- Progress is durable: each batch is committed, a restart continues with the files still left.
- Settings: `TELEGRAM_TRASH_PURGE_INTERVAL` (60 s), `TELEGRAM_TRASH_PURGE_BATCH` (50 files), `TELEGRAM_TRASH_PURGE_PAUSE` (3 s).

## Indexes

`ix_files_trash`/`ix_folders_trash` (partial, `trash_id IS NOT NULL`) serve restore, lost counts and purge.
The listing and search indexes stay as they are: they are not partial, the `trash_id IS NULL` filter is checked on the rows
they return, and trashed rows are a small share of a storage. `ix_trash_entries_*`: database.md.
