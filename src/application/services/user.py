from uuid import UUID

from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import (
    ForbiddenError,
    LoginTakenError,
    RegistrationClosedError,
    RegistrationThrottledError,
    UserExistsError,
    UserNotFoundError,
    UserNotPendingError,
)
from src.application.schemas import (
    Actor,
    UserServiceCreate,
    UserServiceRead,
    UserServiceUpdate,
)
from src.application.services.access import require_admin, require_root
from src.application.services.temp import cancel_user_sessions, cancel_user_tasks
from src.application.services.user_auth import UserAuthService
from src.config import settings
from src.infrastructure.background import AppRuntime
from src.infrastructure.database.models import UserDB
from src.infrastructure.database.repositories import UserRepository
from src.infrastructure.enums import UserRole
from src.infrastructure.security import (
    PowReusedError,
    check_challenge,
    hash_password,
    verify_password,
)

GUESSABLE_ROOT_LOGINS = ("root", "admin")


class UserService:
    def __init__(
        self, session: AsyncSession, auth_service: UserAuthService, runtime: AppRuntime
    ) -> None:
        self._session = session
        self._auth = auth_service
        self._runtime = runtime
        self._store = runtime.store
        self._repo = UserRepository(session)

    async def get_db(self, user_id: UUID) -> UserDB:
        user = await self._repo.get_by_id(user_id)
        if not user:
            raise UserNotFoundError("user not found")
        return user

    async def get_manageable(
        self, actor: Actor, user_id: UUID, allow_self: bool = False
    ) -> UserDB:
        require_admin(actor)
        user = await self.get_db(user_id)
        if user.id == actor.user_id:
            if not allow_self:
                raise ForbiddenError("change your own account through /api/auth")
            return user
        if user.role == UserRole.ROOT:
            raise ForbiddenError("root is managed through ROOT_LOGIN and ROOT_PASSWORD")
        if user.role == UserRole.ADMIN:
            require_root(actor)
        return user

    async def ensure_root(self) -> None:
        login = settings.root.LOGIN
        password = settings.root.PASSWORD.get_secret_value()
        if login.lower() in GUESSABLE_ROOT_LOGINS:
            logger.warning(
                "ROOT_LOGIN is {}: anyone can lock root out with wrong passwords, "
                "set a non-obvious login",
                login,
            )
        root = await self._repo.get_root()
        taken = await self._repo.get_by_login(login)
        if taken and (not root or taken.id != root.id):
            raise UserExistsError(f"ROOT_LOGIN {login} is taken by another user")
        if not root:
            root = await self._repo.create(
                login, await hash_password(password), UserRole.ROOT
            )
            await self._session.commit()
            logger.info("Root user {} created", login)
            return
        root.login = login
        root.blocked = False
        if not await verify_password(password, root.password_hash):
            root.password_hash = await hash_password(password)
            await self._auth.revoke_all(root.id)
            await self._auth.revoke_keys(root.id)
            logger.info(
                "Root password changed from ROOT_PASSWORD, sessions and API keys revoked"
            )
        await self._session.commit()

    async def me(self, actor: Actor) -> UserServiceRead:
        return UserServiceRead.from_db(await self.get_db(actor.user_id))

    async def get_all(
        self, actor: Actor, pending: bool | None = None
    ) -> list[UserServiceRead]:
        require_admin(actor)
        return [
            UserServiceRead.from_db(user) for user in await self._repo.get_all(pending)
        ]

    async def get(self, actor: Actor, user_id: UUID) -> UserServiceRead:
        require_admin(actor)
        return UserServiceRead.from_db(await self.get_db(user_id))

    async def create(self, actor: Actor, data: UserServiceCreate) -> UserServiceRead:
        require_admin(actor)
        if data.role == UserRole.ROOT:
            raise ForbiddenError("there is only one root, set by ROOT_LOGIN")
        if data.role == UserRole.ADMIN:
            require_root(actor)
        if await self._repo.get_by_login(data.login):
            raise UserExistsError(f"login {data.login} is taken")
        try:
            user = await self._repo.create(
                data.login, await hash_password(data.password), data.role
            )
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            raise UserExistsError(f"login {data.login} is taken") from None
        logger.info("User {} ({}) created by {}", user.id, user.role, actor.user_id)
        return UserServiceRead.from_db(user)

    async def check_challenge(self, challenge: str, solution: str) -> None:
        nonce, left = check_challenge(challenge, solution)
        try:
            fresh = await self._runtime.rate_limits.claim_once(f"pow:{nonce}", left)
        except Exception:
            logger.exception("Registration challenge reuse is not checked")
            return
        if not fresh:
            raise PowReusedError("challenge was already used, get a new one")

    async def _taken_answers(self, record: bool) -> None:
        rule = settings.rate_limit.REGISTER_TAKEN
        if not settings.rate_limit.ENABLED:
            return
        try:
            count, retry_after = await self._runtime.rate_limits.hit(
                "register_taken", rule.limit, rule.window, record
            )
        except Exception:
            logger.exception("Registration taken-login cap is not checked")
            return
        if not record and count > rule.limit:
            raise RegistrationThrottledError(
                "registration is paused, try later", retry_after=max(retry_after, 1)
            )

    async def _taken(self, login: str) -> LoginTakenError:
        await self._taken_answers(True)
        return LoginTakenError(f"login {login} is taken")

    async def register(self, login: str, password: str) -> None:
        await self._taken_answers(False)
        if await self._repo.count_pending() >= settings.app.MAX_PENDING_USERS:
            raise RegistrationClosedError(
                "too many registrations wait for approval, try later"
            )
        password_hash = await hash_password(password)
        if (
            login.lower() == settings.root.LOGIN.lower()
            or await self._repo.get_by_login(login)
        ):
            raise await self._taken(login)
        try:
            user = await self._repo.create(
                login, password_hash, UserRole.USER, pending=True
            )
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            raise await self._taken(login) from None
        logger.info("User {} registered and waits for approval", user.id)

    async def approve(
        self, actor: Actor, user_id: UUID, can_share: bool = False
    ) -> UserServiceRead:
        user = await self.get_manageable(actor, user_id)
        if not user.pending:
            raise UserNotPendingError("user is not waiting for approval")
        user.pending = False
        user.can_share = can_share
        await self._session.commit()
        logger.info("User {} approved by {}", user.id, actor.user_id)
        return UserServiceRead.from_db(await self.get_db(user.id))

    async def update(
        self, actor: Actor, user_id: UUID, data: UserServiceUpdate
    ) -> UserServiceRead:
        user = await self.get_manageable(actor, user_id)
        if data.role == UserRole.ROOT:
            raise ForbiddenError("there is only one root, set by ROOT_LOGIN")
        if data.role == UserRole.ADMIN:
            require_root(actor)
        revoke = keys = False
        if data.role is not None and data.role != user.role:
            user.role, revoke, keys = data.role, True, True
        if data.can_share is not None:
            user.can_share = data.can_share
        if data.blocked is not None:
            user.blocked = data.blocked
            revoke = revoke or data.blocked
        if data.password is not None:
            user.password_hash = await hash_password(data.password)
            user.failed_logins, user.locked_until = 0, None
            revoke = keys = True
        if revoke:
            await self._auth.revoke_all(user.id)
        if keys:
            await self._auth.revoke_keys(user.id)
        await self._session.commit()
        if data.blocked:
            await cancel_user_sessions(self._store, user.id)
            await cancel_user_tasks(self._store, user.id, self._runtime.spawn)
        logger.info("User {} updated by {}", user.id, actor.user_id)
        return UserServiceRead.from_db(await self.get_db(user.id))

    async def delete(self, actor: Actor, user_id: UUID) -> None:
        user = await self.get_manageable(actor, user_id)
        await self._auth.revoke_all(user.id)
        await self._repo.delete(user)
        await self._session.commit()
        await cancel_user_sessions(self._store, user_id)
        await cancel_user_tasks(self._store, user_id, self._runtime.spawn)
        logger.info("User {} deleted by {}", user_id, actor.user_id)
