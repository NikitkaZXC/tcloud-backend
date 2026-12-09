from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.database.models import WebdavCredentialDB


class WebdavRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, user_id: UUID, storage_id: UUID) -> WebdavCredentialDB | None:
        return await self._session.scalar(
            select(WebdavCredentialDB).where(
                WebdavCredentialDB.user_id == user_id,
                WebdavCredentialDB.storage_id == storage_id,
            )
        )

    async def storage_ids(self, user_id: UUID) -> set[UUID]:
        result = await self._session.scalars(
            select(WebdavCredentialDB.storage_id).where(
                WebdavCredentialDB.user_id == user_id
            )
        )
        return set(result.all())

    async def save(
        self, user_id: UUID, storage_id: UUID, secret: bytes, replace: bool
    ) -> None:
        statement = insert(WebdavCredentialDB).values(
            user_id=user_id, storage_id=storage_id, secret=secret
        )
        keys = ["user_id", "storage_id"]
        statement = (
            statement.on_conflict_do_update(
                index_elements=keys, set_={"secret": secret, "updated_at": func.now()}
            )
            if replace
            else statement.on_conflict_do_nothing(index_elements=keys)
        )
        await self._session.execute(statement)
