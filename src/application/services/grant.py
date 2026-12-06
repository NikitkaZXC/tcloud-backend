from uuid import UUID

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import (
    ForbiddenError,
    GrantNotFoundError,
    StorageMismatchError,
    UserNotFoundError,
)
from src.application.schemas import (
    Actor,
    GrantServiceCreate,
    GrantServiceRead,
    StorageGrantServiceRead,
)
from src.application.services.storage import StorageService
from src.application.services.user import UserService
from src.infrastructure.database.repositories import GrantRepository, UserRepository
from src.infrastructure.enums import UserRole
from src.utilities.parsers import split_folder


class GrantService:
    def __init__(
        self,
        session: AsyncSession,
        user_service: UserService,
        storage_service: StorageService,
    ) -> None:
        self._session = session
        self._users = user_service
        self._storages = storage_service
        self._repo = GrantRepository(session)
        self._user_repo = UserRepository(session)

    async def get_all(self, actor: Actor, user_id: UUID) -> list[GrantServiceRead]:
        await self._users.get_manageable(actor, user_id)
        return [
            GrantServiceRead.from_db(grant)
            for grant in await self._repo.get_by_user(user_id)
        ]

    async def put(
        self, actor: Actor, user_id: UUID, data: GrantServiceCreate
    ) -> GrantServiceRead:
        await self._users.get_manageable(actor, user_id)
        storage_id, folder = split_folder(data.path)
        await self._storages.get_db(storage_id)
        return await self._put(actor, user_id, storage_id, folder, data)

    async def _put(
        self,
        actor: Actor,
        user_id: UUID,
        storage_id: UUID,
        folder: str,
        data: GrantServiceCreate,
    ) -> GrantServiceRead:
        values = data.model_dump(exclude={"path"})
        grant = await self._repo.get_by_path(user_id, storage_id, folder)
        if grant:
            for name, value in values.items():
                setattr(grant, name, value)
        else:
            grant = await self._repo.create(
                user_id=user_id, storage_id=storage_id, path=folder, **values
            )
        await self._session.commit()
        logger.info(
            "Grant {} on {} set for user {} by {}",
            grant.id,
            data.path,
            user_id,
            actor.user_id,
        )
        return GrantServiceRead.from_db(await self._repo.get_by_id(grant.id))

    async def delete(self, actor: Actor, user_id: UUID, grant_id: UUID) -> None:
        await self._users.get_manageable(actor, user_id)
        grant = await self._repo.get_by_id(grant_id)
        if not grant or grant.user_id != user_id:
            raise GrantNotFoundError("grant not found")
        await self._repo.delete(grant)
        await self._session.commit()
        logger.info("Grant {} deleted by {}", grant_id, actor.user_id)

    async def _owned_storage(self, actor: Actor, storage_id: UUID) -> None:
        self._storages.check_owner(actor, storage_id)
        await self._storages.get_db(storage_id)

    async def storage_grants(
        self, actor: Actor, storage_id: UUID
    ) -> list[StorageGrantServiceRead]:
        await self._owned_storage(actor, storage_id)
        return [
            StorageGrantServiceRead.from_row(grant, login)
            for grant, login in await self._repo.get_by_storage(storage_id)
        ]

    async def put_storage_grant(
        self, actor: Actor, storage_id: UUID, login: str, data: GrantServiceCreate
    ) -> StorageGrantServiceRead:
        await self._owned_storage(actor, storage_id)
        target_storage, folder = split_folder(data.path)
        if target_storage != storage_id:
            raise StorageMismatchError("the grant path must be inside this storage")
        user = await self._user_repo.get_by_login(login)
        if user and user.id == actor.user_id:
            raise ForbiddenError("you cannot grant access to yourself")
        if not user or user.role != UserRole.USER or user.blocked or user.pending:
            raise UserNotFoundError("no active user with this login")
        grant = await self._put(actor, user.id, storage_id, folder, data)
        return StorageGrantServiceRead(
            **grant.model_dump(), user_id=user.id, login=user.login
        )

    async def delete_storage_grant(
        self, actor: Actor, storage_id: UUID, grant_id: UUID
    ) -> None:
        await self._owned_storage(actor, storage_id)
        grant = await self._repo.get_by_id(grant_id)
        if not grant or grant.storage_id != storage_id:
            raise GrantNotFoundError("grant not found")
        await self._repo.delete(grant)
        await self._session.commit()
        logger.info("Grant {} deleted by {}", grant_id, actor.user_id)
