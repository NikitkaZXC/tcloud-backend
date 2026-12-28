import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import (
    AccountLockedError,
    InvalidCredentialsError,
    InvalidRefreshTokenError,
    NotAuthenticatedError,
    UserBlockedError,
    UserNotFoundError,
    UserPendingError,
    UserSessionNotFoundError,
)
from src.application.schemas import (
    Actor,
    ClientInfo,
    GrantServiceRead,
    SettingsServiceRead,
    TokenPair,
    UserSessionServiceRead,
)
from src.config import settings
from src.infrastructure.background import AppRuntime
from src.infrastructure.database.models import (
    FolderGrantDB,
    RefreshTokenDB,
    UserDB,
)
from src.infrastructure.database.repositories import (
    ApiKeyRepository,
    GrantRepository,
    RefreshTokenRepository,
    StorageRepository,
    UserRepository,
)
from src.infrastructure.enums import UserRole
from src.infrastructure.security import (
    DUMMY_HASH,
    TokenInvalidError,
    decode_access_token,
    generate_access_token,
    generate_refresh_token,
    hash_password,
    hash_secret,
    verify_password,
)

KEY_TOUCH_INTERVAL = timedelta(minutes=1)
UNKNOWN_FAILURES_TTL = 86400


def check_active(user: UserDB) -> None:
    if user.blocked:
        raise UserBlockedError("user is blocked")
    if user.pending:
        raise UserPendingError("the account waits for approval by an admin")


async def make_actor(
    session: AsyncSession,
    user: UserDB,
    jti: UUID | None = None,
    grants: list[FolderGrantDB] | None = None,
) -> Actor:
    owned = []
    if user.role in (UserRole.ROOT, UserRole.ADMIN):
        grants = []
    else:
        owned = await StorageRepository(session).owned_ids(user.id)
        if grants is None:
            grants = await GrantRepository(session).get_by_user(user.id)
    stored, dropped = SettingsServiceRead.from_stored(user.settings)
    for key in dropped:
        logger.warning("User {}: stored setting {} ignored", user.id, key)
    return Actor(
        user_id=user.id,
        login=user.login,
        role=user.role,
        jti=jti,
        grants=[GrantServiceRead.from_db(grant) for grant in grants],
        owned=owned,
        can_share=user.can_share,
        settings=stored,
    )


async def current_actor(session: AsyncSession, user_id: UUID) -> Actor:
    found = await UserRepository(session).get_with_grants(user_id)
    if not found:
        raise UserNotFoundError("the user of this task no longer exists")
    user, grants = found
    check_active(user)
    return await make_actor(session, user, grants=grants)


def locked_error(retry_after: int) -> AccountLockedError:
    return AccountLockedError(
        "too many wrong passwords, try later", retry_after=max(retry_after, 1)
    )


class UserAuthService:
    def __init__(self, session: AsyncSession, runtime: AppRuntime) -> None:
        self._session = session
        self._blacklist = runtime.blacklist
        self._limits = runtime.rate_limits
        self._users = UserRepository(session)
        self._tokens = RefreshTokenRepository(session)
        self._keys = ApiKeyRepository(session)
        self._grants = GrantRepository(session)
        self._storages = StorageRepository(session)

    async def _issue(
        self, user: UserDB, client: ClientInfo, signed_in_at: datetime | None = None
    ) -> TokenPair:
        access_token, payload = generate_access_token(user.id, user.role)
        refresh_token = generate_refresh_token()
        now = datetime.now(UTC)
        await self._tokens.create(
            user_id=user.id,
            token_hash=hash_secret(refresh_token),
            access_jti=payload.jti,
            user_agent=client.user_agent,
            ip_address=client.ip_address,
            signed_in_at=signed_in_at or now,
            expires_at=now
            + timedelta(minutes=settings.jwt.REFRESH_TOKEN_EXPIRATION_MINUTES),
            revoked=False,
        )
        return TokenPair(access_token=access_token, refresh_token=refresh_token)

    async def _revoke(self, token: RefreshTokenDB) -> None:
        token.revoked = True
        await self._blacklist.revoke(token.access_jti)

    async def revoke_all(self, user_id: UUID) -> int:
        tokens = await self._tokens.get_active(user_id)
        for token in tokens:
            await self._revoke(token)
        await self._session.flush()
        return len(tokens)

    async def revoke_keys(self, user_id: UUID) -> int:
        keys = await self._keys.get_by_user(user_id)
        for key in keys:
            await self._keys.delete(key)
        return len(keys)

    async def _unknown_signin(self, login: str, password: str) -> None:
        digest = hashlib.sha256(login.lower().encode()).hexdigest()
        key = f"signin_fail:{digest}"
        try:
            left = await self._limits.locked_for(key)
        except Exception:
            logger.exception("Sign in lock of an unknown login is not read")
            left = 0
        await verify_password(password, DUMMY_HASH)
        logger.warning("Sign in failed: unknown login sha256:{}", digest[:12])
        if left:
            raise locked_error(left)
        try:
            locked = await self._limits.fail(
                key,
                settings.jwt.MAX_FAILED_LOGINS,
                settings.jwt.LOCK_MINUTES * 60,
                UNKNOWN_FAILURES_TTL,
            )
        except Exception:
            logger.exception("Sign in failure of an unknown login is not counted")
            locked = False
        if locked:
            raise locked_error(settings.jwt.LOCK_MINUTES * 60)
        raise InvalidCredentialsError("wrong login or password")

    async def signin(self, login: str, password: str, client: ClientInfo) -> TokenPair:
        user = await self._users.get_by_login(login)
        if not user:
            await self._unknown_signin(login, password)
        now = datetime.now(UTC)
        if user.locked_until and user.locked_until > now:
            await verify_password(password, DUMMY_HASH)
            raise locked_error(int((user.locked_until - now).total_seconds()))
        if not await verify_password(password, user.password_hash):
            locked = await self._users.add_failed_login(
                user.id,
                settings.jwt.MAX_FAILED_LOGINS,
                now + timedelta(minutes=settings.jwt.LOCK_MINUTES),
            )
            await self._session.commit()
            logger.warning("Sign in failed: wrong password for user {}", user.id)
            if locked:
                raise locked_error(settings.jwt.LOCK_MINUTES * 60)
            raise InvalidCredentialsError("wrong login or password")
        if user.blocked:
            logger.warning("Sign in rejected: user {} is blocked", user.id)
            raise InvalidCredentialsError("wrong login or password")
        if user.pending:
            logger.info("Sign in rejected: user {} waits for approval", user.id)
            check_active(user)
        user.failed_logins = 0
        user.locked_until = None
        user.last_login_at = now
        await self._tokens.delete_expired(user.id, now)
        pair = await self._issue(user, client)
        await self._session.commit()
        logger.info("User {} signed in from {}", user.id, client.ip_address)
        return pair

    async def refresh(self, refresh_token: str, client: ClientInfo) -> TokenPair:
        token = await self._tokens.get_by_hash(hash_secret(refresh_token))
        now = datetime.now(UTC)
        if not token or token.expires_at <= now:
            raise InvalidRefreshTokenError("refresh token is invalid or expired")
        if token.revoked:
            revoked = await self.revoke_all(token.user_id)
            await self._session.commit()
            logger.warning(
                "Refresh token reuse for user {}: {} sessions revoked",
                token.user_id,
                revoked,
            )
            raise InvalidRefreshTokenError("refresh token is invalid or expired")
        user = await self._users.get_by_id(token.user_id)
        if user.blocked or user.pending:
            await self.revoke_all(user.id)
            await self._session.commit()
            check_active(user)
        await self._tokens.delete_expired(user.id, now)
        await self._revoke(token)
        pair = await self._issue(user, client, token.signed_in_at)
        await self._session.commit()
        return pair

    async def logout(self, refresh_token: str) -> None:
        token = await self._tokens.get_by_hash(hash_secret(refresh_token))
        if not token or token.revoked:
            return
        await self._revoke(token)
        await self._session.commit()
        logger.info("User {} logged out", token.user_id)

    async def logout_all(self, actor: Actor) -> None:
        revoked = await self.revoke_all(actor.user_id)
        await self._session.commit()
        logger.info("User {} logged out of {} sessions", actor.user_id, revoked)

    async def _owner(self, actor: Actor, user_id: UUID | None) -> UUID:
        if user_id is None or user_id == actor.user_id:
            return actor.user_id
        if not await self._users.get_by_id(user_id):
            raise UserNotFoundError("user not found")
        return user_id

    async def sessions(
        self, actor: Actor, user_id: UUID | None = None
    ) -> list[UserSessionServiceRead]:
        return [
            UserSessionServiceRead.from_db(token, actor.jti)
            for token in await self._tokens.get_active(
                await self._owner(actor, user_id)
            )
        ]

    async def revoke_session(
        self, actor: Actor, session_id: UUID, user_id: UUID | None = None
    ) -> bool:
        owner = await self._owner(actor, user_id)
        token = await self._tokens.get_by_id(session_id)
        if not token or token.user_id != owner or token.revoked:
            raise UserSessionNotFoundError("session not found")
        await self._revoke(token)
        await self._session.commit()
        logger.info(
            "User {} ended session {} of user {}", actor.user_id, token.id, owner
        )
        return token.access_jti == actor.jti

    async def revoke_other_sessions(self, actor: Actor) -> int:
        tokens = [
            token
            for token in await self._tokens.get_active(actor.user_id)
            if token.access_jti != actor.jti
        ]
        for token in tokens:
            await self._revoke(token)
        await self._session.commit()
        logger.info("User {} ended {} other sessions", actor.user_id, len(tokens))
        return len(tokens)

    async def change_password(
        self, actor: Actor, current: str, new: str, client: ClientInfo
    ) -> TokenPair:
        user = await self._users.get_by_id(actor.user_id)
        if user.role == UserRole.ROOT:
            raise InvalidCredentialsError("root password is set by ROOT_PASSWORD")
        if not await verify_password(current, user.password_hash):
            raise InvalidCredentialsError("wrong current password")
        user.password_hash = await hash_password(new)
        await self.revoke_all(user.id)
        await self.revoke_keys(user.id)
        pair = await self._issue(user, client)
        await self._session.commit()
        logger.info("User {} changed the password", user.id)
        return pair

    async def actor(
        self,
        user: UserDB,
        jti: UUID | None = None,
        grants: list[FolderGrantDB] | None = None,
    ) -> Actor:
        return await make_actor(self._session, user, jti, grants)

    async def authenticate_token(self, access_token: str) -> Actor:
        payload = decode_access_token(access_token)
        if await self._blacklist.revoked(payload.jti):
            raise TokenInvalidError("access token is revoked")
        found = await self._users.get_with_grants(payload.user_id)
        if not found:
            raise TokenInvalidError("user no longer exists")
        user, grants = found
        check_active(user)
        return await self.actor(user, payload.jti, grants)

    async def authenticate_key(self, raw_key: str) -> Actor:
        key = await self._keys.get_by_hash(hash_secret(raw_key))
        if not key:
            raise NotAuthenticatedError("invalid API key")
        user, grants = await self._users.get_with_grants(key.user_id)
        check_active(user)
        now = datetime.now(UTC)
        if not key.last_used_at or now - key.last_used_at > KEY_TOUCH_INTERVAL:
            await self._keys.touch(key.id)
            await self._session.commit()
        return await self.actor(user, grants=grants)
