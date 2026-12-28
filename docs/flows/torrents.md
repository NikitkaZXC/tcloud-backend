# Torrent downloads

Any approved active user can download a torrent (a `.torrent` file or a magnet link) into a folder where they may
upload (owner, admin, root, or a grant with `can_upload`: the same check as URL uploads). The download runs in a
separate BitTorrent daemon (aria2) container; every chosen file then goes through the normal upload pipeline
(antivirus, encryption, previews, Telegram send, parts for big files, conflicts, progress) like a URL upload.

The operator is responsible for what is downloaded: tcloud does not check torrent content for legality. Use it for
content you have the right to download and store (public-domain archives, Linux images, your own data).

## Flow

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant A as API (TorrentService)
    participant R as Redis (tasks)
    participant W as worker-download (TorrentJob)
    participant T as torrent (aria2, own network)
    participant P as worker-prepare / worker-telegram
    alt .torrent file
        C->>A: POST /api/uploads/torrents/file (body)
        A->>A: write to tmp (≤ torrents.file_max_kb), parse, sanitize paths
        A->>R: task (source torrent, waiting torrent_files)
    else magnet link
        C->>A: POST /api/uploads/torrents {magnet}
        A->>R: task, queue uploads.download
        W->>T: addUri(magnet, bt-metadata-only)
        T-->>W: {info hash}.torrent in the torrents volume
        W->>R: file list, waiting torrent_files (until choose_minutes)
    end
    C->>A: GET /api/uploads/torrents/{id} (file list)
    C->>A: POST /api/uploads/torrents/{id}/start {path, files?}
    A->>A: upload right, limits, disk check, send quota (parts), daily volume
    A->>R: one child task per file (batch_id = torrent id, waiting torrent, path lock)
    A->>R: disk:reserved + disk:usage for the torrent, queue uploads.download
    W->>T: addTorrent(select-file, seed-time 0)
    loop every TORRENT_POLL_INTERVAL
        W->>T: tellStatus: progress, peers, speed
        W->>R: bytes_done, torrent{peers, seeders, speeds}
    end
    T-->>W: complete (seeding stops at once)
    W->>W: check every file (inside the task dir, size), move to tmp
    W->>R: child → queue uploads.prepare
    W->>T: remove, delete the task dir
    P->>P: scan, encrypt, send to Telegram (each child as a normal upload)
```

Code: `src/application/services/torrent.py` (`TorrentService`, API), `src/application/services/torrent_job.py`
(`TorrentJob`, run by `UploadPipeline._download` for `params.source = torrent`),
`src/infrastructure/integrations/torrent/` (`TorrentClient` for aria2 JSON-RPC, `parse_torrent`/`parse_magnet`).

## Tasks

One **parent task** per torrent (`source: torrent`) plus one **child task** per chosen file. Children have
`batch_id` = the parent id, so `GET /api/tasks?batch_id={torrent id}` lists them with a summary; they are ordinary
upload tasks (`source: torrent`, `path` = the target file).

| Parent state | `status` | `step` | `waiting.code` |
|---|---|---|---|
| magnet queued / fetching metadata | `queued` / `running` | `queued_for_download` / `fetching_metadata` | `queue` |
| waiting for a choice of files | `queued` | `choosing_files` | `torrent_files` (`seconds` = time left) |
| downloading | `running` | `downloading` (`bytes_done` / `bytes_total` = chosen size) | — |
| files handed over | `done` | — | — |

A child waits with `waiting.code = torrent` until the torrent is complete, then continues as a normal upload
(`scanning` → `uploading_tg` → `done`). The parent `path` is the torrent name until start, then the target folder.
`task.torrent` = `{name, info_hash, size, files, peers, seeders, download_speed, upload_speed}` (the last four only
while downloading).

Not choosing files within root's `torrents.choose_minutes` fails the parent with `torrent_expired` (`TaskSweeper`).
Torrent tasks are not retryable (`retryable: false`); add the torrent again.

## API

All routes need a signed-in user (cookie or `X-API-Key`) and only work on the caller's own torrents (another user's
torrent is `404 task_not_found`, admins included).

| Request | Response |
|---|---|
| `POST /api/uploads/torrents` `{"magnet": "magnet:?xt=urn:btih:…"}` | `202` `Torrent` (`files: null` until the metadata arrives) |
| `POST /api/uploads/torrents/file`, body = the `.torrent` bytes | `202` `Torrent` with `files` |
| `GET /api/uploads/torrents/{id}` | `200` `Torrent` |
| `POST /api/uploads/torrents/{id}/start` `{path, files?, send_as?, on_conflict?, priority?, encrypt?, skip_scan?, allow_unscannable?, callback_url?}` | `202` `{task, items: [{path, task, error}]}` |
| `DELETE /api/uploads/torrents/{id}` (same as `POST /api/tasks/{id}/cancel`) | `202` task |
| `GET /api/tasks?batch_id={id}` | children with a summary |

`Torrent` = `{task: Task, files: [{index, path, size, skipped}] | null}`. `index` is the file's 1-based position in
the torrent (padding files are hidden but keep their index); `path` is the sanitized path relative to the target
folder (the torrent name is the first segment), `null` with `skipped: "invalid_path"` when the file cannot be stored.

`start`: `path` is the target folder `tcloud/{storage}/{folders}` (created when missing); `files` = chosen indices
(omitted = all storable files). Upload options and their defaults are those of URL uploads (user settings), they apply
to every file. Every file is created as a child through the same checks as a URL upload (`_new_task`: path, upload
right, `replace` needs delete, `max_file_size`, conflicts, path lock); a file that fails (conflict with
`on_conflict=error`, `upload_in_progress`, path too long) is reported in `items[].error` and not downloaded, the rest
start. `skip` with an existing file gives a `done` child with warning `skipped_exists`. When nothing is left to
download, the parent ends `done` right away.

Cancel (`DELETE` or `POST /api/tasks/{id}/cancel`): a parent waiting for a choice or in the queue is cancelled at
once (Lua `CANCEL` treats `waiting.reason` `torrent_files`/`torrent` like a queue) together with its children; a
running one stops within `TORRENT_POLL_INTERVAL`: the worker removes the download from aria2, deletes the task
directory (partial data), releases the disk reservation and cancels every child still waiting for the torrent.
Children already handed over are separate uploads (cancel them one by one). Cancelling one child before completion
just skips that file.

**Redelivery** (`worker-download` was killed and RabbitMQ gives the parent's message to a worker again): the job looks
only at unfinished children that `worker-prepare` has not claimed yet.

- The whole file is already in `tmp` (same size): the child is queued for `uploads.prepare` without the torrent. If it
  already waited for that queue, its `generation` grows first, so an earlier message is skipped as stale.
- The file is not there: it is downloaded and moved as usual. Only these files are chosen when the download has to be
  added to aria2 again; with none left aria2 is not used at all.

The download stays in aria2 until every file is handed over, so a job killed while moving files finds it complete.
Claimed children are never touched. When the job fails, every child still waiting for the torrent is cancelled.

### Error codes

| Code | HTTP | When |
|---|---|---|
| `torrent_invalid` | 422 | not a bencoded torrent, truncated, nested deeper than 64, BitTorrent v2-only, bad magnet (needs exactly one `urn:btih` hash, hex or base32); also a task error when the metadata hash does not match |
| `too_large` | 413 | `.torrent` file over `torrents.file_max_kb`; chosen size over `torrents.max_size_mb`; one file over `uploads.max_file_size` (per item) |
| `too_many_items` | 422 | more than `torrents.max_files` files (padding files not counted) |
| `too_many_torrents` | 429 | the user has `torrents.max_per_user` unfinished torrents (root exempt), or the server `torrents.max_active` |
| `torrent_not_ready` | 409 | `start` on a torrent not waiting for a choice (metadata not yet in, already started, finished) or a parallel `start` |
| `invalid_selection` | 422 | an index not in the torrent, a padding file or a file with `skipped` |
| `empty_selection` | 422 | nothing to choose |
| `forbidden` | 403 | no upload right on the target folder (`delete` too with `on_conflict=replace`) |
| `task_not_found` | 404 | unknown or another user's torrent |
| `insufficient_storage` / `temp_quota_exceeded` | 507 | the chosen files do not fit the disk budget / the user's temp quota |
| `daily_upload_limit` | 429 | the chosen files exceed the user's daily upload volume (see below) |
| `telegram_unauthorized` | 503 | the upload Telegram session is not logged in |

Task errors (`task.error.code`): `torrent_metadata_timeout` (no metadata in `torrents.metadata_minutes`),
`torrent_stalled` (no new bytes for `torrents.stall_minutes`), `torrent_failed` (aria2 reported an error or lost the
download, or a finished file is missing or has another size), `torrent_unavailable` (aria2 RPC did not answer after
`UPLOAD_RETRIES`), `torrent_expired`, `insufficient_storage`, `cancelled`, `lost`.

## Limits (root settings)

Group `torrents` of root's settings (`PATCH /api/account/settings`, read from root like `uploads.max_file_size`;
other users' values are ignored):

| Key | Default | Meaning |
|---|---|---|
| `max_size_mb` | `0` | chosen size per torrent; `0` = only the disk budget limits it |
| `max_files` | `1000` | files per torrent (1…10000) |
| `max_per_user` | `2` | unfinished torrents per user, root exempt; `0` = unlimited |
| `max_active` | `3` | unfinished torrents on the server; `0` = unlimited |
| `stall_minutes` | `30` | no progress for this long → `torrent_stalled` |
| `metadata_minutes` | `10` | magnet metadata timeout |
| `choose_minutes` | `60` | time to choose files |
| `file_max_kb` | `8192` | `.torrent` upload cap and metadata size cap (≤ 16384) |

Counting is over unfinished parent tasks (`TaskStore` user tasks and active ids) under `job:disk`. A downloading
torrent occupies one `worker-download` thread for its whole run: keep `max_active` below
`UPLOAD_DOWNLOAD_CONCURRENCY` (default 4) so URL downloads keep a thread.

**Disk**: at start the API reserves `chosen × (2 if encrypted) + largest file` in the `disk:reserved` ledger and the
user's `disk:usage` (the extra largest file covers the copy from the torrents volume to `tmp`); the worker's
`Reservation` shrinks as bytes arrive. After completion each child gets its own `disk:usage` entry (and the parked
ciphertext share when encrypted) exactly like a finished URL download, then the parent releases its entry. The
torrents volume must be on the same filesystem as `tmp` (Docker's default), because the budget measures free space of
`UPLOAD_TMP_DIR`. Children do not take `UPLOAD_MAX_FILES_ON_DISK` slots.

**Telegram load**: children go through the same queues as every upload (`uploads.prepare`, then the single
`worker-telegram` with `TELEGRAM_CONCURRENCY` and the shared FloodWait pause), so a big torrent queues behind and
interleaves with other uploads by priority. Every stage of a torrent and its children runs under `with background():`
(telegram-guard.md): it only takes free Telegram slots at `rate / background_slowdown` and stops with the circuit breaker.
Per-user send quota: every child takes its Telegram messages when it is ready to send, like any upload; over the quota
the child waits on the server (`waiting.code = send_quota`) and is sent later in order (flows/uploads.md). The
total size of the chosen files counts against the daily upload volume (`daily_upload_gb`, users only): checked before
the start (`429 daily_upload_limit`) and recorded once the children are queued.

## Untrusted names

Paths come from the torrent (`name` + `files[].path`, `*.utf-8` variants preferred, invalid UTF-8 replaced).
`clean_segment` (`utilities/parsers/paths.py`) per segment: NFC, `/`, `\`, control (`Cc`) and bidi control
characters → `_`, trimmed; an empty, `.` or `..` segment makes the file **skipped** (`invalid_path`, never
renamed, so traversal attempts cannot land elsewhere); a segment over 255 bytes is cut keeping its extension
(≤ 16 chars). The full target path then goes through `split_file(new=True)` in `_new_task` (≤ 1024 chars, same rules
as any upload). Absolute paths are impossible: segments are joined under the target folder. On completion the
worker trusts only aria2's own path for the chosen index, and only if it resolves inside the task directory, is a
regular file (not a symlink) and has exactly the expected size; anything else fails that child with `torrent_failed`.

## Security and isolation

- **SSRF**: trackers, DHT, PEX and web seeds (`url-list`) can name any address, internal ones included. aria2 runs
  in its own container `torrent` on network `tcloud_torrent` (172.31.252.0/24, egress) plus the internal network
  `tcloud_torrent_rpc` (172.31.253.0/24, `internal: true`) shared only with `worker-download`. It is **not** on
  `tcloud_default`, so Postgres, Redis, RabbitMQ, ClamAV and the API are unreachable from it. `worker-download` has
  no listening ports. Residual risk: the egress network can still reach the host's LAN and services the host binds
  on `0.0.0.0`; close it with `make torrent-firewall` (section "Host firewall").
- **RPC**: JSON-RPC on 6800 with `--rpc-secret` (`TORRENT_RPC_SECRET`, generated by `make env`, given to the
  `torrent` container only as that variable: it does not get `.env`). No port is published, no web UI. The secret
  also stops a tracker URL pointing at `127.0.0.1:6800` inside the container from driving the RPC.
- **Seeding**: `--seed-time=0` (global and per download): pieces are shared only while downloading; when the
  chosen files are complete the download stops at once and is removed.
- **Inputs**: `.torrent` size cap before parsing, bencode depth cap 64, file count cap, BitTorrent v2-only rejected;
  magnet links are rebuilt from `xt` + `dn` + up to 50 `tr` (`http`, `https`, `udp` only), dropping `as`/`xs`/`ws`.
- **Container**: same pinned image as the backend (`ghcr.io/nikitkazxc/tcloud-backend:${TCLOUD_VERSION}`, aria2
  1.37.0 from Debian trixie), runs as uid 1000, read-only root, `cap_drop: ALL`, `no-new-privileges`, memory limit
  `TORRENT_MEM_LIMIT` (512m). Its only writable place is the `torrents` volume (`/data/torrents`, also holds
  `.dht.dat`); the `tmp` volume with other users' pending plaintext is not mounted there.
- **Cleanup**: success, failure and cancel remove the aria2 download and `/data/torrents/{task id}`; each torrent job
  first deletes task directories older than `UPLOAD_ORPHAN_AGE` without an active task (crash leftovers).

## Why aria2

| | aria2 | transmission-daemon | qbittorrent-nox |
|---|---|---|---|
| Metadata only for magnets | `bt-metadata-only` + `bt-save-metadata` | no (starts downloading) | stop condition `MetadataReceived` |
| Choose files at add | `select-file` | after add (`files-unwanted`) | after add |
| Stop seeding at once | `seed-time=0` | ratio limit 0 | ratio/time limits |
| Own id (idempotent redelivery) | `gid` option | no | no |
| RPC auth | per-call secret token | session id + basic auth | cookie login |
| Image | Debian package in our own image | third-party (linuxserver) | third-party |

aria2 needs no Python bindings (no compiled packages), takes a caller-chosen `gid` (`1…`/`2…` + 15 hex of the task
id), so a redelivered Celery message re-attaches to the running download instead of adding it twice; after an aria2
restart the download is added again (only the files still missing) into the same directory and resumes from its
`.aria2` control files.

## Deployment

`docker-compose.prod.yml` / `docker-compose.dev.yml`: service `torrent` (`aria2c --enable-rpc …`, healthcheck =
`aria2.getVersion` over RPC), volume `torrents` mounted at `/data/torrents` in `torrent` and `worker-download` only,
networks above; `worker-download` gets `TORRENT_RPC_URL=http://torrent:6800/jsonrpc` and `TORRENT_DIR`. Existing
installs: run `make env` once (adds `TORRENT_RPC_SECRET`, prod compose refuses to start without it), then `make up`.
The BitTorrent listen port (6881 TCP/UDP) is not published: outgoing connections work, incoming ones do not, which
only slows rare torrents; publish it with an override file if needed. Local workers outside Docker (`make
worker-download`) cannot use torrents: use `make dev-up-all`.

### Host firewall

`sudo make torrent-firewall` (`scripts/torrent-firewall.sh on`) limits the torrent network to the internet. Prod
compose names its bridge `tcloud-torrent` (`com.docker.network.bridge.name`), so the rules match by interface for
IPv4 and IPv6. Traffic coming in on `tcloud-torrent`:

- forwarded (`DOCKER-USER`) to `10.0.0.0/8`, `172.16.0.0/12` (all Docker networks included), `192.168.0.0/16`,
  `100.64.0.0/10`, `169.254.0.0/16`, `127.0.0.0/8`, `fc00::/7`, `fe80::/10`, `::1` is dropped;
- addressed to the host itself (`INPUT`: the gateway IP, host LAN IPs, services on `0.0.0.0`) is dropped;
- replies of established connections and everything to public addresses pass.

The script detects the backend: Docker's iptables backend (iptables-legacy or iptables-nft, chain `DOCKER-USER`)
→ own chains `TCLOUD-TORRENT` / `TCLOUD-TORRENT-IN` jumped to from `DOCKER-USER` / `INPUT` (`iptables` and, when
Docker has a v6 `DOCKER-USER`, `ip6tables`); Docker's native nftables backend (no `DOCKER-USER`) → table
`inet tcloud_torrent` with `forward` and `input` chains at priority `filter - 1`. Re-running replaces the rules
(idempotent); `sudo make torrent-firewall-off` removes them. Needs root on a Linux host. Docker restarts keep
`DOCKER-USER`, a reboot does not: re-run after boot (for example from a systemd unit after `docker.service`). Run it
after `make up` (a missing interface only gives a warning; the rules match it once it appears). An existing network
created before the bridge name was added needs `make down && make up`. Docker Desktop (macOS, Windows) keeps its
networks inside a VM: the script refuses to run there, and dev compose leaves the bridge unnamed.

Environment (`TorrentSettings`, prefix `TORRENT_`): `RPC_URL`, `RPC_SECRET`, `RPC_TIMEOUT` (10 s), `DIR`
(`data/torrents`, compose `/data/torrents`), `POLL_INTERVAL` (2 s).
