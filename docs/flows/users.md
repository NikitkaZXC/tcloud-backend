# Users, roles and folder access

Every request to `/api` comes from a user. Users are created by root and admin, or register themselves and wait for approval ("Registration").
A user signs in with a login and a password, there is no email.

## Roles

| Role | Who | What they can do |
|---|---|---|
| `root` | a single one, set by `ROOT_LOGIN` / `ROOT_PASSWORD` in `.env` | everything: Telegram sign-in (`/api/telegram`), creating and deleting admins, everything an admin can do |
| `admin` | created by root | storages (create, delete, title, photo), all folders, files and tasks, users with the `user` role: create, block, reset password, grants, API keys; their own API keys; has a personal storage like a `user` |
| `user` | created by root and admin, or self-registered and approved | their personal storage (one per account, flows/storages.md "Personal storages"; full rights and grants to other users, but no rename or delete), other storages they own, the folders of their grants and only their own upload tasks; cannot create storages |

An admin cannot create, change or delete another admin and cannot touch root. Root is not changed or deleted through the API:
on every API start the root row in `users` is created or updated from `.env`. If `ROOT_PASSWORD`
changed, the hash is updated and all root sessions are terminated. If `ROOT_LOGIN` is already taken by another user, the API does not
start (`user_exists`): this also covers a self-registered user who took that login (any case) before
`ROOT_LOGIN` was changed to it; rename or delete that user first. Registration never creates the configured `ROOT_LOGIN` (it answers the usual `202` and creates nothing). One's own account (role, blocking, deletion) cannot be changed through `/api/users`, one's own
password is changed through `POST /api/auth/password`. Root's password is changed only in `.env`.

## Sign-in: JWT in HttpOnly cookies

The scheme is the same as in nextgate-backend.

- `POST /api/auth/signin` `{"login", "password"}` → `204` and two cookies: `access` (JWT RS256, 15 minutes, `JWT_ACCESS_TOKEN_EXPIRATION_MINUTES`)
  and `refresh` (a random string, 30 days, `JWT_REFRESH_TOKEN_EXPIRATION_DAYS`). Both are `HttpOnly`, `SameSite=lax`,
  `Secure` (on by default: `JWT_SECURE=false` is needed for http without TLS, for example in Safari or in scripts).
  `login` is 1–64 characters, `password` 1–256, otherwise `422` even before the per-login limit: a huge login never becomes
  a Redis key `rate_limit:signin_login:…`.
- Logins are case-insensitive: `Bob` signs in as `bob`, and the two cannot coexist (`ux_users_login_lower`); the stored spelling is kept.
- A pending user (self-registered, not approved) gets `403 user_pending` only after the right password, no cookies;
  a wrong password is the usual `401` and counts towards the lockout.
- A blocked user gets the same `401 invalid_credentials` at sign-in as for a wrong password
  (the password is still checked with argon2, the response time is the same): the answer does not reveal that the password is right and
  the account is blocked. `403 user_blocked` stays for already issued cookies, refresh and API keys.
- `POST /api/auth/refresh` swaps the pair: the old refresh is revoked, its access goes to the blacklist. If an already
  revoked refresh arrives (it was stolen and used), **all** the user's sessions are revoked (reuse detection).
  Sign-in and refresh also delete the user's expired rows (`RefreshTokenRepository.delete_expired`, by the `user_id` index),
  so the table does not grow while a tab stays open. Revoked rows stay until they expire, reuse detection needs them.
  Rows locked by a parallel request are skipped (`SKIP LOCKED`) and go with the next refresh, so parallel refreshes do not
  wait for each other or deadlock on the cleanup.
- `POST /api/auth/logout` revokes the current session, `POST /api/auth/logout/all` revokes all of them.
- `GET /api/auth/sessions` shows the active sessions `[{id, user_agent, ip_address, signed_in_at, last_active_at, expires_at, is_current}]`,
  newest first; `DELETE /api/auth/sessions/{id}` terminates one of them (`404 user_session_not_found` for a foreign, unknown or ended
  one; ending the current one also clears the cookies), `DELETE /api/auth/sessions` terminates all except the current one → `200 {"revoked": n}`
  (with an API key there is no current session, so all are ended). A session is one `refresh_tokens` row: rotation on
  `POST /api/auth/refresh` replaces the row, so the `id` changes on every refresh (≈ every `JWT_ACCESS_TOKEN_EXPIRATION_MINUTES`) while
  `signed_in_at` stays; `last_active_at` is the time of the last refresh (an active client refreshes at least once per access-token
  lifetime), not of the last request, so no write happens per request. Ending a session revokes its refresh token in the DB and puts the access
  token `jti` of the session into the Redis blacklist: both stop working at once.
- Root sees and ends the sessions of any user: `GET /api/users/{user_id}/sessions` (same items, `is_current` only for root's own)
  and `DELETE /api/users/{user_id}/sessions/{id}` → `204`; unknown user → `404 user_not_found`, unknown session → `404 user_session_not_found`,
  not root → `403 forbidden`. No new columns or indexes: the list is the existing `refresh_tokens.user_id` query.
- `POST /api/auth/password` `{"current_password", "new_password"}` changes the password, terminates the other sessions, deletes
  all the user's API keys and issues new cookies. At most `RATE_LIMIT_SIGNIN_LOGIN` (10 per 900 s) attempts per user, right or
  wrong, then `429 rate_limited`; the counter is separate from sign-in.
- `GET /api/users/me` shows the current user, their grants and settings (`settings`, flows/settings.md).
- Users change their own defaults (uploads, archives, interface) themselves: `GET/PATCH/DELETE /api/account/settings`.

Sign-in, refresh and request checks are in `src/application/services/user_auth.py` (`UserAuthService`), cookies in
`src/api/routes/auth.py`, the `get_actor` dependency in `src/api/dependencies/auth.py`, tokens and hashes in
`src/infrastructure/security/` (`jwt.py`, `hashing.py`).

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API (routes/auth.py)
    participant U as UserAuthService
    participant R as Redis
    participant DB as PostgreSQL
    C->>A: POST /api/auth/signin {login, password}
    A->>R: RATE_LIMIT_SCRIPT rate_limit:signin:ip:{ip}, then signin_login:{login}
    alt more than SIGNIN_IP or SIGNIN_LOGIN per window
        A-->>C: 429 rate_limited + Retry-After
    end
    A->>U: signin
    U->>DB: users by login
    U->>U: argon2 verify (unknown login: a dummy hash)
    alt locked_until in the future
        U-->>C: 429 account_locked
    else wrong password
        U->>DB: failed_logins + 1, at JWT_MAX_FAILED_LOGINS set locked_until
        U-->>C: 401 invalid_credentials or 429 account_locked
    else blocked (password correct)
        U-->>C: 401 invalid_credentials (same as a wrong password)
    end
    U->>DB: delete expired refresh, INSERT refresh_tokens (HMAC, access_jti)
    A-->>C: 204, cookies access (JWT RS256) and refresh
```

```mermaid
flowchart TD
    r["POST /api/auth/refresh, refresh cookie"] --> h["refresh_tokens by HMAC"]
    h -->|"missing or expired"| e401["401 invalid_refresh_token"]
    h -->|"revoked: reuse detection"| reuse["revoke_all: all the user's refresh tokens revoked,<br/>their access jti → revoked:{jti} in Redis"] --> e401
    h -->|active| b{"user blocked?"}
    b -->|yes| blk["revoke_all → 403 user_blocked"]
    b -->|no| rot["expired rows of the user deleted;<br/>old refresh revoked, its access jti → Redis;<br/>new pair, signed_in_at kept"] --> ok["204 and new cookies"]
```

Every request to `/api` (except `signin`, `refresh`, `logout` and the public `/health`) goes through `get_actor`:

```mermaid
flowchart TD
    req["Request"] --> k{"X-API-Key?"}
    k -->|yes| key["api_keys by HMAC<br/>missing → 401 unauthorized<br/>last_used_at at most once a minute"]
    k -->|no| c{"access cookie?"}
    c -->|no| e["401 unauthorized"]
    c -->|yes| jwt["RS256 and expiry check → 401 token_invalid / token_expired<br/>revoked:{jti} in Redis → 401 token_invalid"]
    key --> user["users LEFT JOIN folder_grants by user_id in one query<br/>(get_with_grants), blocked → 403 user_blocked"]
    jwt --> user
    user --> actor["UserAuthService.actor: grants (user only),<br/>settings through from_stored → Actor"]
    actor --> svc["services check rights: services/access.py"]
```

The JWT carries `sub`, `user_id`, `role`, `jti`, `iat`, `exp`, `token_type`. Rights are not taken from the token: on every request
the user and grants are read from the DB (one `SELECT users LEFT JOIN folder_grants`, `UserRepository.get_with_grants`,
by `UNIQUE(user_id, storage_id, path)`), so blocking, role changes and grant changes take effect at once.
Revoked access tokens are kept in Redis (`{REDIS_PREFIX}:revoked:{jti}`) until they expire, the refresh table holds
only HMAC-SHA256 with `APP_SECRET_KEY`.

After `JWT_MAX_FAILED_LOGINS` (5) wrong passwords in a row, sign-in is locked for `JWT_LOCK_MINUTES` (15):
`429 account_locked` with `retry_after`. For an unknown login a dummy argon2 hash is checked too, so logins cannot be guessed
from the response time.

On top of the account lockout, sign-in is limited in the route with a sliding window in Redis: per IP with `RATE_LIMIT_SIGNIN_IP` (20 per
60 s, guessing passwords across many logins) and per login with `RATE_LIMIT_SIGNIN_LOGIN` (10 per 900 s, from any address),
otherwise `429 rate_limited`. If Redis is down, sign-in is not blocked (fail open, the account lockout keeps
working). Details in security.md, "Rate limiting". Every response with `retry_after` in the body also has the `Retry-After` header.

The RS256 keys are in `certs/jwt-private.pem` and `certs/jwt-public.pem` (`JWT_PRIVATE_KEY_PATH`, `JWT_PUBLIC_KEY_PATH`).
`make env` creates them with openssl, compose mounts `./certs` read-only into `/certs`. Changing the keys invalidates all access tokens,
refresh tokens keep working.

## API keys

For scripts: the header `X-API-Key: tc_...` instead of cookies, the key has the same rights as its owner. If both a key
and a cookie are sent, the key is used.

- `POST /api/users/{id}/api-keys` `{"name"}` → `201`, the key itself is **only** in this response (`key`), the DB stores an HMAC.
- `GET /api/users/{id}/api-keys` shows the list without keys, with `last_used_at` (updated at most once a minute).
- `DELETE /api/users/{id}/api-keys/{key_id}` revokes a key.

Keys are issued by root and admin: to themselves and to the users they manage. A blocked user's key answers `403 user_blocked`.
A password or role change through `PATCH /api/users/{id}` and changing one's own password through `POST /api/auth/password` delete all
the user's API keys (`UserAuthService.revoke_keys`): a key issued under the old rights or leaked together with the old
password stops working, keys are issued again. Blocking does not delete keys (they answer `403 user_blocked` and
work again after unblocking).

## User management

| Request | What |
|---|---|
| `GET /api/users[?pending=true\|false]`, `GET /api/users/{id}` | list (optionally only pending or only approved) and detail (admin); every user has `pending` and `can_share` (also in `GET /api/users/me`) |
| `POST /api/users/{id}/approve` `[{"can_share": false}]` | approve a self-registered user, optionally allowing public links (body optional, default `false`) → `200` user; `409 user_not_pending`, `404 user_not_found`; the same rules as `PATCH` (admin approves `user`, root approves admins, not oneself). Creates the personal storage (flows/storages.md "Personal storages"); a Telegram error (`503 telegram_unavailable`, `503 telegram_unauthorized`, `429 telegram_limit`, `409 channels_limit`, …) leaves the user pending. Rejecting = `DELETE /api/users/{id}`, which frees the login |
| `POST /api/users` `{"login", "password", "role": "user"\|"admin"}` | create together with the personal storage (Telegram error → no user is created); only root creates `admin` |
| `PATCH /api/users/{id}` `{"role"?, "blocked"?, "password"?, "can_share"?}` | role change, blocking, password reset: each of them terminates all the user's sessions; a role or password change also deletes the API keys; `can_share` switches the right to create public links (no logout) |
| `DELETE /api/users/{id}` | delete together with the personal storage and its Telegram channel, sessions, keys and grants; other storages of the account stay without an owner. Uploads into the personal storage are running → `409 storage_busy`; Telegram cannot delete the channel → its error; in both cases nothing changes |
| `GET /api/users/{id}/sessions`, `DELETE /api/users/{id}/sessions/{session_id}` | root only: list and end sessions of any user (above) |

Blocking (`blocked: true`) and deletion also cancel the user's open chunked uploads: the files are deleted, the path and
the disk reservation are released (flows/uploads.md, "From a device in chunks"). All their unfinished tasks are cancelled the same way
(`temp.cancel_user_tasks` over `user_tasks:{user}`, the same `CANCEL` as `POST /api/tasks/{id}/cancel`): a task in
a queue becomes `cancelled` at once with its path, files and quota released, a running one is stopped by the worker at the next check.
The cancel runs after the commit and for each session and task separately: an error in one goes to the log (loguru) and does not
affect the others, the request succeeds anyway. A task with `callback_url` moved to `cancelled` gets a final webhook, as with `POST /api/tasks/{id}/cancel`
(`temp.cancel_task` → `webhook.notify`).

A login has 3–64 characters `A-Z a-z 0-9 _ . -` (unique ignoring case), a password 8 to 256 characters, the hash is argon2.

## Registration

Anyone can register; the account waits for approval and has no rights until then (and afterwards only what grants
and own storages give, flows/storages.md "Owners").

1. `GET /api/auth/register/challenge` (public, `REGISTER_CHALLENGE_IP`) → `200 {"challenge", "difficulty", "expires_at"}`.
   `challenge` is `{nonce}.{expires_at}.{difficulty}.{signature}`: 32 hex chars of random nonce, the expiry as Unix seconds,
   the number of bits, and HMAC-SHA256 (hex) of `{nonce}.{expires_at}.{difficulty}` with a key derived from `APP_SECRET_KEY`
   (HKDF, info `tcloud-register-pow`). Nothing is stored on the server.
2. The client finds any `solution` (a string of 1–64 characters, usually a decimal counter) such that
   `SHA-256(UTF-8(challenge + ":" + solution))` starts with `difficulty` zero bits, and treats the challenge as opaque.
3. `POST /api/auth/register` `{"login", "password", "challenge", "solution"}` (any other field → `422`) → `202 {"status": "pending"}`.
   Checks in this order: the proof-of-work (`400 pow_invalid` for a malformed, forged or too easy challenge or a wrong solution,
   `400 pow_expired`, `409 pow_reused`: each challenge is accepted once, Redis `SET NX` with the remaining lifetime as TTL), `REGISTER_IP`
   (`429 rate_limited`), then the pending count, argon2 and the login lookup on every request. Only a free login under the
   pending cap (`APP_MAX_PENDING_USERS`, 100) is inserted; a login taken in any case, the configured `ROOT_LOGIN`, a
   concurrent insert of the same login (unique index) and a full pending queue all answer the same `202` and create or
   change nothing (logged server-side), so registration does not reveal which logins exist (security.md "Access").
4. An admin (or root) lists `GET /api/users?pending=true`, approves with `POST /api/users/{id}/approve` or rejects with `DELETE /api/users/{id}`.

Difficulty: `APP_REGISTER_POW_BITS` (17), `APP_REGISTER_POW_TTL` (300 s). 2^17 ≈ 131 000 hashes on average; WebCrypto
`crypto.subtle.digest` in a browser loop with `await` runs at roughly 100 000–300 000 hashes per second on a laptop, so ≈ 0.5–1.5 s,
a phone a few seconds; the time is geometric, so some challenges take 3–4× the mean. Each extra bit doubles it. A challenge
stays valid only if its `difficulty` is at least the current setting, so raising it invalidates outstanding challenges.
If Redis is down, replay is not checked (logged) and a valid, unexpired, signed solution is accepted: the pending cap
in the DB stays the backstop (the cap is a soft limit, parallel requests may overshoot it by a few).

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API (routes/auth.py)
    participant S as UserService
    participant R as Redis
    participant D as PostgreSQL
    participant M as Admin
    C->>A: GET /auth/register/challenge
    A-->>C: challenge, difficulty, expires_at
    C->>C: find solution: SHA-256(challenge:solution) has difficulty zero bits
    C->>A: POST /auth/register {login, password, challenge, solution}
    A->>S: check_challenge: signature, expiry, bits, hash
    S->>R: SET NX rate_limit:pow:{nonce}
    A->>R: REGISTER_IP limit
    S->>D: count pending users
    S->>S: argon2(password)
    S->>D: login taken?
    S->>D: INSERT user role=user pending=true only if free and under APP_MAX_PENDING_USERS
    A-->>C: 202 {"status": "pending"}
    C->>A: POST /auth/signin
    A-->>C: 403 user_pending
    M->>A: POST /users/{id}/approve
    A->>S: approve: lock the user row, Telegram channel LOGIN, personal storage
    S->>D: INSERT storages personal, pending = false (one commit)
    C->>A: POST /auth/signin
    A-->>C: 204 + cookies
```

## Folder grants

A grant gives a user access to one folder of a storage:

```json
PUT /api/users/{id}/grants
{"path": "tcloud/<storage>/photos", "recursive": true, "can_read": true, "can_upload": false, "can_delete": false}
```

- `recursive: true` (a global grant) applies to the folder and everything in it. `false` (a specific one) applies only to the files directly in that
  folder, without subfolders.
- A grant on the storage root (`tcloud/<storage>`) with `recursive: true` opens the whole storage.
- The rights are independent: `can_read` gives listing, metadata and download, `can_upload` gives uploads and folder creation,
  `can_delete` gives deleting files and folders. An upload with `on_conflict=replace` needs both `can_upload` and `can_delete`.
  A whole folder can be deleted only with a recursive `can_delete` grant, since the whole subtree is deleted.
- The rights of several grants add up. A folder has at most one grant: a repeated `PUT` with the same `path` replaces it.
- `GET /api/users/{id}/grants` shows the grants, `DELETE /api/users/{id}/grants/{grant_id}` revokes one. Changes apply from the next request.
- The frontend presets: View = `can_read`, Upload = `can_upload`, Edit = all three (flows/shares.md "Grants presets").
  `POST /api/shares/close` deletes the grants and open invitations on a folder and below together with its public links.
- The folder of a grant may not exist yet. Grants are not deleted with the folder (if the folder is created again, access comes back),
  they are deleted with the storage or the user.

What a `user` sees:

- `GET /api/storages` shows only their own storages and the storages where they have grants. They change only their own, creating and deleting storages is for admins (flows/storages.md, "Personal storages", "Owners").
  In `GET /api/storages/{id}` the fields `files`, `total_size`, `preview_count` and `preview_bytes` count only the files they can read
  (each file once, even if grants overlap).
- A folder listing shows the subfolders available to them or leading to their grants. So from the storage root they can reach
  `photos/2026` without seeing the neighbouring folders. Files are visible only where there is `can_read`.
- Upload tasks (`/api/tasks/...`) show only their own: other people's answer `404 task_not_found`. `user_id` is stored in
  the task in Redis. A retry (`retry`) checks the grants again. Admin and root see all tasks.

Default deny: nothing in a storage is reachable for a `user` without ownership, a grant covering the path or a valid
public link (flows/shares.md). Answers without access:

- A file by id (`GET /api/files/{id}`, `/download`, `/thumb`, `DELETE`, a file in `POST /api/folders/archive/selection`,
  `file_id` in `POST /api/shares` and `/api/shares/close`) the caller cannot read → `404 file_not_found`, the same as an
  unknown id, so file ids do not reveal that a file exists (`access.visible`; a grant with the right in question but
  without `can_read`, e.g. delete-only, still sees it). Visible but not allowed (a reader deleting) → `403 forbidden`.
- Paths (listing, by-path, search/activity scopes, uploads, folder create/delete, archives) → `403 forbidden`, checked
  before any lookup, so an unknown folder, an unknown storage and a foreign one answer the same.
- Storages (`GET/PATCH/DELETE /api/storages/{id}`, photo, grants, shares, access) → `403 forbidden` for unknown and
  foreign alike; lists (`GET /api/storages`, `/storages/activity`, search, `/files/search/mimes`, `/files/activity`)
  simply leave out what the caller cannot read.

Not signed in → `401 unauthorized` / `token_invalid` / `token_expired`.

The checks are in `src/application/services/access.py` (`allowed`, `leads_to_grant`, `require`), called by the services of storages,
folders, files, uploads and tasks. The request user is an `Actor` (`get_actor` in `src/api/dependencies/auth.py`).
