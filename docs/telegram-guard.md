# Telegram guard

tcloud talks to Telegram through one **user** account. Every process (API, each Celery worker, preview backfill,
deletion sync, torrents, WebDAV) shares that account, and Telegram judges the account as a whole. The guard is one
account-wide governor in Redis that every process obeys, so no process can push the account into long FloodWaits or a ban.
Code: `src/infrastructure/integrations/telegram/guard.py` (`TelegramGuard`) and `client.py` (`TelegramClient`, the only
wrapper around Telethon). Owner guide: [account-safety.md](account-safety.md).

## Where it sits

Every `TelegramClient` method that reaches Telethon is either decorated with `guarded(Action.X)` or runs its requests
through `_paced(action, call)` (rate classes) or `_downloading()` (download slots). Nothing else imports Telethon
(`tests/unit/test_telegram_guarded.py` checks both rules on the AST). Telethon's own `flood_sleep_threshold` is `0`, so every
FloodWait reaches the guard instead of being slept away silently inside one process.

```mermaid
flowchart LR
    subgraph processes["API, worker-telegram, worker-download, ... (every process)"]
        call["TelegramClient method"] --> paced["_paced(action) / _downloading()"]
    end
    paced -->|"ACQUIRE (Lua)"| redis[("Redis tcloud:tg_guard:*")]
    paced --> telethon["Telethon request"]
    telethon -->|FloodWait N s| flood["guard.flood(action, N)"]
    flood -->|"pause, slow, floods, breaker"| redis
    flood -->|"N ≤ 60 s"| paced
    flood -->|"N > 60 s"| error["TelegramFloodWaitError (429 flood_wait)"]
```

## Action classes

| Class | Calls | Limit (default) |
|---|---|---|
| `send` | every message, so every part of a big file (`send_file`) | 20 per minute, evenly spaced (one every 3 s) |
| `delete` | every `delete_messages` batch (≤ 100 ids), `DeleteChannel` | 30 per minute |
| `edit` | title, about, photo set/remove, the "TCloud" chat folder, ending a Telegram session | 10 per minute |
| `create` | `CreateChannel` | 10 per day (sliding 24 h window), over it `429 telegram_limit` |
| `read` | `GetMessages`, history, `GetFullChannel`, dialogs, `get_me`, sessions list | 300 per minute (`0` = not paced) |
| `download` | `iter_download`, thumbnails, channel avatars | at most 8 at once account-wide (leases), background at most half |

Not paced: `updates.GetState` (health ping and keepalive), connect/login, and the `SaveFilePart` chunks of an upload
(bandwidth, not messages; the message that uses them is paced as `send`).

## Pacing and priority

Per paced class Redis keeps `next:{class}` (the earliest time of the next call). Lua `ACQUIRE` runs atomically:

- **Interactive callers** (the default) reserve the next slot: `at = max(next, now)`, `next = at + interval`, then sleep
  until `at`. Reservations are first come, first served, so waiting callers queue fairly across all processes.
- **Background callers** (code inside `with background():` — preview backfill, deletion sync after a manual delete in
  Telegram, torrent downloads and their child uploads, the trash purge) never reserve: they take a slot only when it is free now
  and also respect `next_bg:{class}`, which they push `background_slowdown` intervals ahead. As long as interactive callers have
  reserved slots, `next` stays in the future and background work waits (polling every 250 ms). Background work is therefore at
  most `1 / background_slowdown` of the rate and always yields.
- Downloads use leases in the zset `downloads` (member = random ticket, score = expiry, renewed on every 512 KB chunk,
  60 s without a chunk frees the slot). Interactive callers wait up to 60 s for a slot, then `503 telegram_busy`.

## FloodWait: a shared pause

`guard.flood(action, seconds)` (called by the wrapper on any `FloodWaitError` / `FloodPremiumWaitError`):

1. Sets `pause:{class}` for `seconds` (never shortens an existing pause). A `send` or `delete` FloodWait of at least
   `account_wide_seconds` (30) looks account-wide and pauses **all write classes** (`send`, `delete`, `edit`, `create`).
2. Sets `slow:{class}` for `seconds + cooldown_seconds` (600): after the pause the class runs at **half rate** for the
   cool-down window.
3. Pushes the event to the list `floods` (last 50) for the dashboard.
4. Trips the breaker when needed (below).

While a class is paused, every process sees it before its next call: a wait ≤ 60 s is slept and retried, a longer one raises
`TelegramFloodWaitError` with the remaining seconds. `worker-telegram` shows it as `waiting.reason = flood_wait` and retries the
same file after the pause (`UploadPipeline._send_to_telegram` reads `guard.paused(send)`, it replaced the old in-process
`telegram_resume_at`), archives and preview backfill wait on the `download` pause.

```mermaid
stateDiagram-v2
    [*] --> Normal
    Normal --> Paused: FloodWait N s (pause:{class}, N s)
    Paused --> Slow: pause expired
    Slow --> Normal: cooldown_seconds passed
    Slow --> Paused: another FloodWait
    Normal --> Tripped: FloodWait > breaker_seconds\nor > breaker_floods per hour
    Slow --> Tripped: same
    Tripped --> Normal: root POST /telegram/guard/resume\nor breaker_cooldown_seconds
```

## Circuit breaker

The breaker opens when one FloodWait is longer than `breaker_seconds` (300) or there were more than `breaker_floods` (3) in the
last hour (counted since the last root resume). It is the key `breaker` (`{reason, since}`) with TTL `breaker_cooldown_seconds`
(6 h). While it is open:

- background calls raise `TelegramPausedError` (`503 telegram_paused`); preview backfill stops, deletion sync logs and leaves
  the other parts in Telegram;
- interactive calls go on at half rate.

Root closes it early with `POST /api/telegram/guard/resume` (this also ends the slow cool-downs, but never a FloodWait pause:
Telegram would only answer with a longer one).

## Per-user limits on top

- **Send quota** (`RATE_LIMIT_TELEGRAM_SEND_MINUTE_USER` 30 / 60 s, `…_DAY_USER` 2000 / day) counts **Telegram messages**:
  at task creation the API checks and later records `send_parts(size, encrypt)` messages (`ceil(stored size / 2000 MiB)`,
  the non-Premium part size, so never fewer than will be sent); `UploadPipeline._send` records the extra parts if the real
  split has more (`params.quota_parts`). Code: `services/quota.py` (`check_send`, `record_send`).
- **Daily upload volume** (`daily_upload_gb`, 50 GB per rolling 24 h, `0` = off): users only (admins and root exempt; public
  link uploads always count, against the link creator). Checked at task creation (`POST /uploads`, sessions, URL, batch items,
  retry, public uploads) and recorded when the task is queued; a URL without `size` is recorded by `worker-download` after the
  download. Over the limit: `429 daily_upload_limit` with `retry_after` (when enough old bytes leave the window), `limit`,
  `used`. One entry point for any new source (torrents, WebDAV): `quota.check_upload_volume(limits, guard, actor, size,
  public)` before accepting and `quota.record_upload_volume(limits, user_id, size)` after.

## Configuration

Defaults are in code (`GuardConfig`); root changes them at runtime for all processes with `PATCH /api/telegram/guard/config`
(stored as JSON in `tcloud:tg_guard:config`, every process re-reads it at most every 5 s). Out-of-range values →
`422 invalid_guard_config`.

| Key | Default | Range | Meaning |
|---|---|---|---|
| `send_per_minute` | 20 | 1–600 | messages per minute (every part counts) |
| `delete_per_minute` | 30 | 1–600 | delete requests (≤ 100 messages each) per minute |
| `edit_per_minute` | 10 | 1–600 | channel title/about/photo, chat folder, session end |
| `read_per_minute` | 300 | 0–6000 | metadata reads; `0` = not paced |
| `create_per_day` | 10 | 0–100 | new channels per 24 h |
| `downloads` | 8 | 1–64 | parallel downloads account-wide (background ≤ half) |
| `background_slowdown` | 2 | 1–20 | background runs at most at `rate / slowdown` |
| `cooldown_seconds` | 600 | 0–86400 | half rate after a pause |
| `account_wide_seconds` | 30 | 1–86400 | a send/delete FloodWait this long pauses all writes |
| `breaker_seconds` | 300 | 1–86400 | one FloodWait longer than this trips the breaker |
| `breaker_floods` | 3 | 1–100 | more FloodWaits than this per hour trip the breaker |
| `breaker_cooldown_seconds` | 21600 | 60–604800 | the breaker closes by itself after this |
| `daily_upload_gb` | 50 | ≥ 0 | per-user upload volume per 24 h; `0` = off |

## API

| Request | Who | Answer |
|---|---|---|
| `GET /api/telegram/guard` | admin, root | status (below) |
| `POST /api/telegram/guard/resume` | root | closes the breaker and the cool-downs; the status |
| `PATCH /api/telegram/guard/config` | root | body: any subset of the keys above; the status |

```json
{
  "stats": {
    "windows": {
      "1":  {"actions": {"send": {"used": 3, "limit": 10, "remaining": 7}, "create": {"used": 0, "limit": null, "remaining": null}, "…": "…"},
             "origins": {"api": {"total": 5, "actions": {"read": 2, "send": 3}}, "webdav": {"total": 0, "actions": {}}, "…": "…"},
             "flood_waits": {"total": 0, "actions": {}}},
      "30": {"…": "…"},
      "60": {"…": "…"}
    },
    "series": {"send": [0, 0, 4, "… 60 numbers, oldest minute first, the last is the current minute"], "…": "…"}
  },
  "actions": {
    "send":     {"limit": 20, "window": 60, "effective": 10.0, "paused_until": "2026-12-09T12:00:00Z", "slow_until": "…"},
    "delete":   {"limit": 30, "window": 60, "effective": 30.0, "paused_until": null, "slow_until": null},
    "edit":     {"limit": 10, "window": 60, "effective": 10.0, "paused_until": null, "slow_until": null},
    "read":     {"limit": 300, "window": 60, "effective": 300.0, "paused_until": null, "slow_until": null},
    "create":   {"limit": 10, "window": 86400, "used": 2, "paused_until": null, "slow_until": null},
    "download": {"limit": 8, "active": 3, "paused_until": null, "slow_until": null}
  },
  "breaker": {"open": true, "reason": "flood wait of 420 s on send", "since": "…", "until": "…"},
  "floods": [{"at": "…", "seconds": 420, "action": "send", "background": false, "paused": ["send", "delete", "edit", "create"]}],
  "config": {"send_per_minute": 20, "…": "…"}
}
```

`effective` is the current per-minute rate (half during a cool-down or an open breaker); `floods` is newest first, at most 50.

### Load statistics

`stats` shows how many Telegram calls were made, of which class and from where. Every call that passes the wrapper
(`_paced` after `acquire`, `_downloading` after the lease) does `HINCRBY tcloud:tg_stats:{unix minute} {origin}:{class} 1`
(`TelegramGuard.count`, one pipelined round trip, TTL 65 min); `guard.flood` adds `flood:{class}`. All processes share the
buckets; a Redis error while counting is only logged and never fails the call. Retries after a short FloodWait count again
(they are real requests). A download counts once per opened stream, not per chunk.

- `windows` — `1`, `30`, `60`: the current minute plus the previous N − 1 buckets (so the 1-minute window restarts at every
  minute boundary). Per class `used`; for paced classes `limit = int(effective × minutes)` and `remaining = max(limit − used, 0)`;
  `create` and `download` have `null` limits here (their budgets are `actions.create.used/limit` per 24 h and
  `actions.download.active/limit`). `origins` lists every origin (zeros included) with `total` and per-class counts;
  `flood_waits` counts FloodWaits by class.
- `series` — per class 60 per-minute counts, oldest first, for sparklines.

Origins come from the context variable `ORIGIN` (`guard.origin(Origin.X)`, default `other`):

| Origin | Set by |
|---|---|
| `api` | `TelegramOriginMiddleware` for `/api/…` |
| `share` | the middleware for public links `/api/public/…` |
| `webdav` | the middleware for `/dav/…` |
| `upload`, `torrent`, `archive` | `UploadPipeline.run` by `params.source` (`task_origin`): torrent, archive, everything else = upload (WebDAV and share `PUT`s are sent by the worker as `upload`) |
| `previews` | `PreviewBackfill.run` |
| `trash` | `TrashPurger.purge` |
| `other` | everything else: Telegram events, keepalive, startup |
Alerts are only on this dashboard (and `WARNING`/`ERROR` lines in the logs).

## Redis keys

All under `tcloud:tg_guard:` plus the stats buckets `tcloud:tg_stats:{minute}` — see [redis.md](redis.md).
