from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.database.models import FileDB, StorageDB, UserDB
from src.infrastructure.database.repositories.like import readable


class StorageRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, storage_id: UUID) -> StorageDB | None:
        return await self._session.get(StorageDB, storage_id, populate_existing=True)

    async def get_by_chat_id(self, chat_id: int) -> StorageDB | None:
        return await self._session.scalar(
            select(StorageDB).where(StorageDB.tg_chat_id == chat_id)
        )

    async def exists_chat(self, chat_id: int) -> bool:
        return bool(
            await self._session.scalar(
                select(StorageDB.id).where(StorageDB.tg_chat_id == chat_id)
            )
        )

    async def get_by_dav_name(self, name: str) -> StorageDB | None:
        return await self._session.scalar(
            select(StorageDB).where(StorageDB.dav_name == name)
        )

    async def taken_dav_names(self, names: list[str]) -> set[str]:
        result = await self._session.scalars(
            select(StorageDB.dav_name).where(StorageDB.dav_name.in_(names))
        )
        return set(result.all())

    async def get_all(self) -> list[StorageDB]:
        result = await self._session.scalars(
            select(StorageDB).order_by(StorageDB.created_at, StorageDB.id)
        )
        return list(result.all())

    async def owned_ids(self, user_id: UUID) -> list[UUID]:
        result = await self._session.scalars(
            select(StorageDB.id).where(StorageDB.owner_id == user_id)
        )
        return list(result.all())

    async def get_personal(self, user_id: UUID) -> StorageDB | None:
        return await self._session.scalar(
            select(StorageDB).where(StorageDB.owner_id == user_id, StorageDB.personal)
        )

    async def personal_chats(self) -> dict[int, str]:
        rows = await self._session.execute(
            select(StorageDB.tg_chat_id, UserDB.login)
            .join(UserDB, UserDB.id == StorageDB.owner_id)
            .where(StorageDB.personal)
        )
        return {row[0]: row[1] for row in rows.all()}

    async def create(
        self, chat_id: int, owner_id: UUID | None = None, personal: bool = False
    ) -> StorageDB:
        storage = StorageDB(tg_chat_id=chat_id, owner_id=owner_id, personal=personal)
        self._session.add(storage)
        await self._session.flush()
        return storage

    async def delete(self, storage: StorageDB) -> None:
        await self._session.delete(storage)
        await self._session.flush()

    async def touch(self, storage_id: UUID) -> None:
        await self._session.execute(
            update(StorageDB)
            .where(StorageDB.id == storage_id)
            .values(updated_at=func.now())
        )

    async def get_stats(
        self,
        storage_ids: list[UUID],
        scopes: list[tuple[UUID, str, bool]] | None,
    ) -> dict[UUID, tuple[int, int, int, int]]:
        if not storage_ids:
            return {}
        statement = (
            select(
                FileDB.storage_id,
                func.count(),
                func.coalesce(func.sum(FileDB.size), 0),
                func.count(FileDB.thumbnail),
                func.coalesce(func.sum(func.octet_length(FileDB.thumbnail)), 0),
            )
            .where(
                FileDB.storage_id.in_(storage_ids),
                FileDB.trash_id.is_(None),
                readable(FileDB.storage_id, FileDB.folder_path, scopes),
            )
            .group_by(FileDB.storage_id)
        )
        return {
            row[0]: tuple(row[1:])
            for row in (await self._session.execute(statement)).all()
        }
