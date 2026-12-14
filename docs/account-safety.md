# Keeping the Telegram account safe

Every file in tcloud lives in channels of **one Telegram user account**. If Telegram limits or bans that account, uploads stop
and, in the worst case, the stored files become unreachable. The [Telegram guard](telegram-guard.md) keeps tcloud's own traffic
calm; this page is what the owner does around it.

## The account

- **A real SIM number, not VoIP.** Virtual and VoIP numbers get much stricter limits and are banned far more often.
  Use a number you will keep for years: losing it means losing the account.
- **Two-step verification (cloud password) on.** Telegram → Settings → Privacy and Security → Two-Step Verification. tcloud
  asks for it at sign-in (`password_needed`), it is never stored.
- **Telegram Premium raises limits.** 4 GB per message instead of 2 GB (fewer parts per big file), 1000 channels instead of 500,
  faster downloads (no `FLOOD_PREMIUM_WAIT` throttling) and generally more tolerance. Worth it for heavy use.
- **An account with history.** A fresh account that starts uploading gigabytes on day one looks like spam. Use it normally
  for a while first, start with small volumes.

## Sessions and devices

- **Stable sessions.** tcloud signs in three sessions (`api`, `upload`, `download`, flows/auth.md) once and keeps their files
  in the `sessions` volume. Do not delete the volume or log in again and again: every new login is a new device for Telegram.
- **Few devices and IPs.** Run tcloud from one server with a stable IP. Avoid signing in from many countries or VPN exits,
  end old sessions (`GET /api/telegram/sessions`, `DELETE …/{id}` — a new session may do it only 24 h after login).
- **Do not share the account** with bots, scripts or other Telethon/Pyrogram tools: their traffic is not counted by the guard.

## Behaviour

- **Avoid bulk deletes.** Deleting thousands of messages at once is one of the fastest ways to a long FloodWait. tcloud
  deletes in batches of 100 at `delete_per_minute`; large folder deletions or purges simply take time — let them.
- **Do not raise the limits much.** The defaults (`send_per_minute` 20, `delete_per_minute` 30, `edit_per_minute` 10,
  `create_per_day` 10) are conservative on purpose; raise them a little at a time and watch the dashboard.
- **Few new channels.** Every storage is a channel; creating many channels in a day is suspicious. `create_per_day` caps it.
- **Keep channels private.** tcloud channels have no username; never make them public or post links to them.
- **Per-user limits stay on.** The send quota (15 messages per minute, 1000 per day; over it uploads wait on the server and
  are sent later in order) and the daily upload volume (`daily_upload_gb`, 50 GB, over it uploads are refused) stop one user
  from spending the whole account.

## When something goes wrong

Watch `GET /api/telegram/guard` (admins and root; the frontend dashboard):

- `floods` lists recent FloodWaits. A few short ones are normal; many or long ones mean the limits are too high.
- `breaker.open = true`: background work (previews, purge, torrents) has stopped and interactive work runs at half rate.
  Find the cause (the action in `floods`), lower the matching limit, then `POST /api/telegram/guard/resume` — or let it close by
  itself after `breaker_cooldown_seconds`.
- A pause (`paused_until`) is Telegram's own order and cannot be skipped: tcloud waits it out in every process.
- `floods[].kind` says what Telegram answered: `flood_wait` (too many requests), `premium_wait` (download speed limit of a
  non-Premium account: harmless, Premium removes it), `slowmode_wait`, `other_wait`.
- **`restricted` set (`peer_flood` or `frozen`) — critical, the dashboard shows a red banner.** `peer_flood` means Telegram
  marked the account as a spammer; `frozen` means the account is frozen. The breaker is already open. Do this:
  1. tcloud already stopped every write: uploads stay on the server and wait (`telegram_restricted`), and the guard probes
     with one message after 6 h, then 12 h, 24 h, up to 48 h between probes (`restricted_probe_seconds`,
     `restricted_max_probe_seconds`); a successful probe resumes everything at half rate. Do not press «Resume» early.
  2. Open @SpamBot from the account in the Telegram app: it says whether there is a limit, until when, and lets you appeal
     ("This is a mistake"). For a frozen account follow the in-app notice and appeal the same way.
  3. Lower `send_per_minute`, `delete_per_minute` and `daily_upload_gb` before going on; check `floods` and «Our limits» on the
     dashboard for what caused the burst.
  4. If @SpamBot says the limit is lifted before the next probe, `POST /api/telegram/guard/resume` (it clears `restricted`
     at once); otherwise let the probe do it.
- «Our limits» on the dashboard (`stats.windows.*.limits`) shows which tcloud limits were hit (pacing, send quota, daily
  volume, channels, download slots, link streams, WebDAV, torrents) and which users hit them most. Frequent `pacing` with long
  waits means the account works at its limit; a user always on `send_quota` uploads more than the account should take.
- If Telegram shows a spam warning in the app, stop uploads, check @SpamBot from the account, and lower the limits.
