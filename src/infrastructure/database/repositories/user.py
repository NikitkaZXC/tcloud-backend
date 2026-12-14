from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.database.models import FolderGrantDB, UserDB
from src.infrastructure.enums import UserRole


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, user_id: UUID) -> UserDB | None:
        return await self._session.get(UserDB, user_id, populate_existing=True)

    async def get_with_grants(
        self, user_id: UUID
    ) -> tuple[UserDB, list[FolderGrantDB]] | None:
        rows = (
            await self._session.execute(
                select(UserDB, FolderGrantDB)
                .outerjoin(FolderGrantDB, FolderGrantDB.user_id == UserDB.id)
                .where(UserDB.id == user_id)
                .order_by(FolderGrantDB.storage_id, FolderGrantDB.path)
                .execution_options(populate_existing=True)
            )
        ).all()
        if not rows:
            return None
        return rows[0][0], [grant for _, grant in rows if grant is not None]

    async def logins(self, user_ids: list[UUID]) -> dict[UUID, str]:
        if not user_ids:
            return {}
        rows = await self._session.execute(
            select(UserDB.id, UserDB.login).where(UserDB.id.in_(user_ids))
        )
        return dict(rows.tuples().all())

    async def get_for_update(self, user_id: UUID) -> UserDB | None:
        return await self._session.scalar(
            select(UserDB)
            .where(UserDB.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def get_by_login(self, login: str) -> UserDB | None:
        return await self._session.scalar(
            select(UserDB).where(func.lower(UserDB.login) == func.lower(login))
        )

    async def add_failed_login(self, user_id: UUID, limit: int, locked_until) -> bool:
        failed = await self._session.scalar(
            update(UserDB)
            .where(UserDB.id == user_id)
            .values(failed_logins=UserDB.failed_logins + 1)
            .returning(UserDB.failed_logins)
        )
        if failed < limit:
            return False
        await self._session.execute(
            update(UserDB)
            .where(UserDB.id == user_id, UserDB.failed_logins >= limit)
            .values(failed_logins=0, locked_until=locked_until)
        )
        return True

    async def count_pending(self) -> int:
        return await self._session.scalar(
            select(func.count()).select_from(UserDB).where(UserDB.pending)
        )

    async def get_root(self) -> UserDB | None:
        return await self._session.scalar(
            select(UserDB).where(UserDB.role == UserRole.ROOT)
        )

    async def get_all(self, pending: bool | None = None) -> list[UserDB]:
        statement = select(UserDB).order_by(UserDB.created_at, UserDB.id)
        if pending is not None:
            statement = statement.where(UserDB.pending.is_(pending))
        result = await self._session.scalars(statement)
        return list(result.all())

    async def create(
        self, login: str, password_hash: str, role: str, pending: bool = False
    ) -> UserDB:
        user = UserDB(
            login=login, password_hash=password_hash, role=role, pending=pending
        )
        self._session.add(user)
        await self._session.flush()
        return user

    async def delete(self, user: UserDB) -> None:
        await self._session.delete(user)
        await self._session.flush()

    async def save(self) -> None:
        await self._session.flush()
