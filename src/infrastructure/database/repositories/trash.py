from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    and_,
    delete,
    exists,
    func,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.infrastructure.database.models import (
    FileDB,
    FolderDB,
    FolderGrantDB,
    StorageDB,
    TrashEntryDB,
    UserDB,
)
from src.infrastructure.database.repositories.like import (
    folder_and_below,
    readable,
)


def visible(
    owned: list[UUID] | None, user_id: UUID, scopes: list[tuple[UUID, str, bool]]
) -> ColumnElement[bool]:
    if owned is None:
        return true()
    parent = func.regexp_replace(TrashEntryDB.path, "/?[^/]*$", "")
    deletable = or_(
        and_(
            TrashEntryDB.kind == "file",
            readable(TrashEntryDB.storage_id, parent, scopes),
        ),
        and_(
            TrashEntryDB.kind == "folder",
            readable(
                TrashEntryDB.storage_id,
                TrashEntryDB.path,
                [scope for scope in scopes if scope[2]],
            ),
        ),
    )
    return or_(
        TrashEntryDB.storage_id.in_(owned),
        and_(TrashEntryDB.deleted_by == user_id, deletable),
    )


def waiting() -> ColumnElement[bool]:
    return TrashEntryDB.purge_at > func.now()


class TrashRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, **values) -> TrashEntryDB:
        entry = TrashEntryDB(**values)
        self._session.add(entry)
        await self._session.flush()
        return entry

    async def get(self, entry_id: UUID) -> TrashEntryDB | None:
        return await self._session.scalar(
            select(TrashEntryDB).where(TrashEntryDB.id == entry_id, waiting())
        )

    async def trash_file(self, file_id: UUID, entry_id: UUID) -> bool:
        result = await self._session.execute(
            update(FileDB)
            .where(FileDB.id == file_id, FileDB.trash_id.is_(None))
            .values(trash_id=entry_id, updated_at=FileDB.updated_at)
        )
        return bool(result.rowcount)

    async def trash_folder(
        self, storage_id: UUID, path: str, entry_id: UUID
    ) -> tuple[int, int, int]:
        folders = await self._session.execute(
            update(FolderDB)
            .where(
                FolderDB.storage_id == storage_id,
                FolderDB.trash_id.is_(None),
                folder_and_below(FolderDB.path, path),
            )
            .values(trash_id=entry_id, updated_at=FolderDB.updated_at)
        )
        sizes = (
            await self._session.execute(
                update(FileDB)
                .where(
                    FileDB.storage_id == storage_id,
                    FileDB.trash_id.is_(None),
                    folder_and_below(FileDB.folder_path, path),
                )
                .values(trash_id=entry_id, updated_at=FileDB.updated_at)
                .returning(FileDB.size)
            )
        ).scalars()
        sizes = list(sizes)
        return folders.rowcount, len(sizes), sum(sizes)

    async def page(
        self, condition: ColumnElement[bool], limit: int, offset: int
    ) -> tuple[list[tuple[TrashEntryDB, str | None]], int, int]:
        total, purging = (
            await self._session.execute(
                select(
                    func.count().filter(waiting()),
                    func.count().filter(~waiting()),
                ).where(condition)
            )
        ).one()
        rows = await self._session.execute(
            select(TrashEntryDB, UserDB.login)
            .outerjoin(UserDB, UserDB.id == TrashEntryDB.deleted_by)
            .where(condition, waiting())
            .order_by(TrashEntryDB.created_at.desc(), TrashEntryDB.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return [(row[0], row[1]) for row in rows.all()], total, purging

    async def remaining(self, entry_ids: list[UUID]) -> dict[UUID, int]:
        if not entry_ids:
            return {}
        rows = await self._session.execute(
            select(FileDB.trash_id, func.count())
            .where(FileDB.trash_id.in_(entry_ids))
            .group_by(FileDB.trash_id)
        )
        return {row[0]: row[1] for row in rows.all()}

    async def clashes(self, entry_id: UUID) -> list[tuple[FileDB, FileDB]]:
        live = aliased(FileDB)
        rows = await self._session.execute(
            select(FileDB, live)
            .join(
                live,
                and_(
                    live.storage_id == FileDB.storage_id,
                    live.folder_path == FileDB.folder_path,
                    live.name == FileDB.name,
                    live.trash_id.is_(None),
                ),
            )
            .where(FileDB.trash_id == entry_id)
        )
        return [(row[0], row[1]) for row in rows.all()]

    async def names(self, entry_id: UUID) -> set[tuple[str, str]]:
        rows = await self._session.execute(
            select(FileDB.folder_path, FileDB.name).where(FileDB.trash_id == entry_id)
        )
        return {(row[0], row[1]) for row in rows.all()}

    async def rename(self, file_id: UUID, name: str) -> None:
        await self._session.execute(
            update(FileDB).where(FileDB.id == file_id).values(name=name)
        )

    async def untrash(self, entry_id: UUID) -> int:
        live = aliased(FolderDB)
        await self._session.execute(
            delete(FolderDB).where(
                FolderDB.trash_id == entry_id,
                exists().where(
                    live.storage_id == FolderDB.storage_id,
                    live.path == FolderDB.path,
                    live.trash_id.is_(None),
                ),
            )
        )
        await self._session.execute(
            update(FolderDB)
            .where(FolderDB.trash_id == entry_id)
            .values(trash_id=None, updated_at=FolderDB.updated_at)
        )
        result = await self._session.execute(
            update(FileDB)
            .where(FileDB.trash_id == entry_id)
            .values(trash_id=None, updated_at=FileDB.updated_at)
        )
        return result.rowcount

    async def expire(self, condition: ColumnElement[bool]) -> tuple[int, int]:
        files = (
            await self._session.execute(
                update(TrashEntryDB)
                .where(condition, waiting())
                .values(purge_at=func.now())
                .returning(TrashEntryDB.files)
            )
        ).scalars()
        files = list(files)
        return len(files), sum(files)

    async def next_expired(self, now: datetime) -> tuple[TrashEntryDB, int] | None:
        row = (
            await self._session.execute(
                select(TrashEntryDB, StorageDB.tg_chat_id)
                .join(StorageDB, StorageDB.id == TrashEntryDB.storage_id)
                .where(TrashEntryDB.purge_at <= now)
                .order_by(TrashEntryDB.purge_at, TrashEntryDB.id)
                .limit(1)
            )
        ).first()
        return (row[0], row[1]) if row else None

    async def file_batch(self, entry_id: UUID, limit: int) -> list[UUID]:
        rows = await self._session.execute(
            select(FileDB.id).where(FileDB.trash_id == entry_id).limit(limit)
        )
        return list(rows.scalars().all())

    async def drop(self, entry: TrashEntryDB) -> None:
        live = aliased(FolderDB)
        await self._session.execute(
            delete(FolderGrantDB).where(
                FolderGrantDB.storage_id == entry.storage_id,
                FolderGrantDB.path.in_(
                    select(FolderDB.path).where(FolderDB.trash_id == entry.id)
                ),
                ~exists().where(
                    live.storage_id == FolderGrantDB.storage_id,
                    live.path == FolderGrantDB.path,
                    live.trash_id.is_(None),
                ),
            )
        )
        await self._session.execute(
            delete(TrashEntryDB).where(TrashEntryDB.id == entry.id)
        )
