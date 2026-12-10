from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.database.models import (
    FileDB,
    FolderDB,
    ShareLinkDB,
    StorageDB,
    UserDB,
)
from src.infrastructure.database.repositories.like import folder_and_below
from src.infrastructure.enums import UserRole

ShareRow = tuple[ShareLinkDB, str | None, str | None, str | None, str]


def listed() -> Select:
    return (
        select(
            ShareLinkDB, FolderDB.path, FileDB.folder_path, FileDB.name, UserDB.login
        )
        .join(UserDB, UserDB.id == ShareLinkDB.created_by)
        .outerjoin(FolderDB, FolderDB.id == ShareLinkDB.folder_id)
        .outerjoin(FileDB, FileDB.id == ShareLinkDB.file_id)
        .order_by(ShareLinkDB.created_at, ShareLinkDB.id)
    )


def active() -> ColumnElement[bool]:
    return or_(ShareLinkDB.expires_at.is_(None), ShareLinkDB.expires_at > func.now())


def untrashed() -> ColumnElement[bool]:
    return and_(
        or_(ShareLinkDB.folder_id.is_(None), FolderDB.trash_id.is_(None)),
        or_(ShareLinkDB.file_id.is_(None), FileDB.trash_id.is_(None)),
    )


def valid() -> Select:
    return (
        select(ShareLinkDB, FolderDB.path)
        .join(UserDB, UserDB.id == ShareLinkDB.created_by)
        .join(StorageDB, StorageDB.id == ShareLinkDB.storage_id)
        .outerjoin(FolderDB, FolderDB.id == ShareLinkDB.folder_id)
        .outerjoin(FileDB, FileDB.id == ShareLinkDB.file_id)
        .where(
            active(),
            untrashed(),
            UserDB.blocked.is_(False),
            UserDB.pending.is_(False),
            or_(
                UserDB.role.in_([UserRole.ROOT, UserRole.ADMIN]),
                StorageDB.owner_id == UserDB.id,
            ),
        )
    )


class ShareRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, **values) -> ShareLinkDB:
        link = ShareLinkDB(**values)
        self._session.add(link)
        await self._session.flush()
        return link

    async def get_by_id(self, link_id: UUID) -> ShareLinkDB | None:
        return await self._session.get(ShareLinkDB, link_id, populate_existing=True)

    async def get_row(self, link_id: UUID) -> ShareRow | None:
        row = (
            await self._session.execute(listed().where(ShareLinkDB.id == link_id))
        ).first()
        return tuple(row) if row else None

    async def get_valid(self, token_hash: str) -> tuple[ShareLinkDB, str | None] | None:
        row = (
            await self._session.execute(
                valid()
                .where(ShareLinkDB.token_hash == token_hash)
                .execution_options(populate_existing=True)
            )
        ).first()
        return (row[0], row[1]) if row else None

    async def is_valid(self, link_id: UUID) -> bool:
        return bool(
            (
                await self._session.execute(valid().where(ShareLinkDB.id == link_id))
            ).first()
        )

    async def get_by_storage(
        self, storage_id: UUID, only_active: bool = False
    ) -> list[ShareRow]:
        statement = listed().where(ShareLinkDB.storage_id == storage_id, untrashed())
        if only_active:
            statement = statement.where(active())
        return [tuple(row) for row in (await self._session.execute(statement)).all()]

    async def get_active_targets(
        self, storage_ids: list[UUID]
    ) -> list[tuple[UUID, str | None, UUID | None, str | None]]:
        result = await self._session.execute(
            select(
                ShareLinkDB.storage_id,
                FolderDB.path,
                ShareLinkDB.file_id,
                FileDB.folder_path,
            )
            .outerjoin(FolderDB, FolderDB.id == ShareLinkDB.folder_id)
            .outerjoin(FileDB, FileDB.id == ShareLinkDB.file_id)
            .where(ShareLinkDB.storage_id.in_(storage_ids), active(), untrashed())
        )
        return [tuple(row) for row in result.all()]

    async def get_by_creator(self, user_id: UUID) -> list[ShareRow]:
        statement = listed().where(ShareLinkDB.created_by == user_id, untrashed())
        return [tuple(row) for row in (await self._session.execute(statement)).all()]

    async def reserve_upload(self, link_id: UUID, size: int) -> bool:
        return bool(
            await self._session.scalar(
                update(ShareLinkDB)
                .where(
                    ShareLinkDB.id == link_id,
                    or_(
                        ShareLinkDB.max_upload_bytes.is_(None),
                        ShareLinkDB.uploaded_bytes + size
                        <= ShareLinkDB.max_upload_bytes,
                    ),
                )
                .values(uploaded_bytes=ShareLinkDB.uploaded_bytes + size)
                .returning(ShareLinkDB.id)
            )
        )

    async def refund_upload(self, link_id: UUID, size: int) -> None:
        await self._session.execute(
            update(ShareLinkDB)
            .where(ShareLinkDB.id == link_id)
            .values(uploaded_bytes=func.greatest(ShareLinkDB.uploaded_bytes - size, 0))
        )

    async def delete(self, link: ShareLinkDB) -> None:
        await self._session.delete(link)
        await self._session.flush()

    async def delete_below(
        self, storage_id: UUID, folder: str
    ) -> list[tuple[UUID, UUID]]:
        statement = delete(ShareLinkDB).where(ShareLinkDB.storage_id == storage_id)
        if folder:
            statement = statement.where(
                or_(
                    ShareLinkDB.folder_id.in_(
                        select(FolderDB.id).where(
                            FolderDB.storage_id == storage_id,
                            folder_and_below(FolderDB.path, folder),
                        )
                    ),
                    ShareLinkDB.file_id.in_(
                        select(FileDB.id).where(
                            FileDB.storage_id == storage_id,
                            folder_and_below(FileDB.folder_path, folder),
                        )
                    ),
                )
            )
        statement = statement.returning(ShareLinkDB.id, ShareLinkDB.created_by)
        return [tuple(row) for row in (await self._session.execute(statement)).all()]

    async def delete_for_file(self, file_id: UUID) -> int:
        statement = delete(ShareLinkDB).where(ShareLinkDB.file_id == file_id)
        return (await self._session.execute(statement)).rowcount
