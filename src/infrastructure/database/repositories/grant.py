from uuid import UUID

from sqlalchemy import ColumnElement, delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.database.models import FolderDB, FolderGrantDB, UserDB
from src.infrastructure.database.repositories.like import folder_and_below


def folder_rows(live: bool):
    return exists().where(
        FolderDB.storage_id == FolderGrantDB.storage_id,
        FolderDB.path == FolderGrantDB.path,
        FolderDB.trash_id.is_(None) if live else FolderDB.trash_id.is_not(None),
    )


def untrashed() -> ColumnElement[bool]:
    return or_(~folder_rows(False), folder_rows(True))


class GrantRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_user(self, user_id: UUID) -> list[FolderGrantDB]:
        result = await self._session.scalars(
            select(FolderGrantDB)
            .where(FolderGrantDB.user_id == user_id)
            .order_by(FolderGrantDB.storage_id, FolderGrantDB.path)
        )
        return list(result.all())

    async def get_by_storage(
        self, storage_id: UUID, live: bool = False
    ) -> list[tuple[FolderGrantDB, str]]:
        statement = (
            select(FolderGrantDB, UserDB.login)
            .join(UserDB, UserDB.id == FolderGrantDB.user_id)
            .where(FolderGrantDB.storage_id == storage_id)
            .order_by(FolderGrantDB.path, UserDB.login)
        )
        if live:
            statement = statement.where(untrashed())
        result = await self._session.execute(statement)
        return [(grant, login) for grant, login in result.all()]

    async def get_targets(
        self, storage_ids: list[UUID]
    ) -> list[tuple[UUID, str, bool]]:
        result = await self._session.execute(
            select(
                FolderGrantDB.storage_id, FolderGrantDB.path, FolderGrantDB.recursive
            ).where(FolderGrantDB.storage_id.in_(storage_ids), untrashed())
        )
        return [tuple(row) for row in result.all()]

    async def get_by_id(self, grant_id: UUID) -> FolderGrantDB | None:
        return await self._session.get(FolderGrantDB, grant_id, populate_existing=True)

    async def get_by_path(
        self, user_id: UUID, storage_id: UUID, path: str
    ) -> FolderGrantDB | None:
        return await self._session.scalar(
            select(FolderGrantDB).where(
                FolderGrantDB.user_id == user_id,
                FolderGrantDB.storage_id == storage_id,
                FolderGrantDB.path == path,
            )
        )

    async def create(self, **values) -> FolderGrantDB:
        grant = FolderGrantDB(**values)
        self._session.add(grant)
        await self._session.flush()
        return grant

    async def delete(self, grant: FolderGrantDB) -> None:
        await self._session.delete(grant)
        await self._session.flush()

    async def delete_below(self, storage_id: UUID, folder: str) -> int:
        statement = delete(FolderGrantDB).where(FolderGrantDB.storage_id == storage_id)
        if folder:
            statement = statement.where(folder_and_below(FolderGrantDB.path, folder))
        return (await self._session.execute(statement)).rowcount
