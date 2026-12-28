from datetime import date, datetime
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BigInteger,
    ColumnElement,
    DateTime,
    Text,
    Uuid,
    any_,
    case,
    column,
    delete,
    func,
    literal,
    literal_column,
    or_,
    select,
    tuple_,
    union_all,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from src.infrastructure.database.models import FileDB, FilePartDB, StorageDB
from src.infrastructure.database.repositories.like import (
    escape_like,
    folder_and_below,
    readable,
)


def in_scope(
    scope: tuple[UUID, str] | None, scopes: list[tuple[UUID, str, bool]] | None
) -> list[ColumnElement[bool]]:
    conditions = [
        FileDB.trash_id.is_(None),
        readable(FileDB.storage_id, FileDB.folder_path, scopes),
    ]
    if scope:
        conditions.append(FileDB.storage_id == scope[0])
        if scope[1]:
            conditions.append(folder_and_below(FileDB.folder_path, scope[1]))
    return conditions


def contains(column: ColumnElement[str], query: str) -> ColumnElement[bool]:
    return func.lower(column).like(
        func.lower("%" + escape_like(query) + "%"), escape="\\"
    )


def among(column: ColumnElement[UUID], ids: list[UUID]) -> ColumnElement[bool]:
    return column == any_(literal(ids, ARRAY(Uuid)))


def by_messages(storage_id: UUID, message_ids: list[int]) -> list[ColumnElement[bool]]:
    parted = (
        select(FilePartDB.file_id)
        .join(FileDB, FileDB.id == FilePartDB.file_id)
        .where(
            FileDB.storage_id == storage_id, FilePartDB.tg_message_id.in_(message_ids)
        )
    )
    return [
        FileDB.storage_id == storage_id,
        or_(FileDB.tg_message_id.in_(message_ids), FileDB.id.in_(parted)),
    ]


FOLDER_TYPE = {"ru": "папка", "en": "folder"}


def file_type(name: ColumnElement[str], kind: ColumnElement[str]) -> ColumnElement:
    pattern = literal_column(r"'\.([^.]*)$'", Text)
    extension = func.nullif(
        func.lower(func.substring(name, pattern)), literal_column("''", Text)
    )
    return func.coalesce(extension, kind)


def list_keys(sort_by: str, lang: str, name, kind, size, updated, created) -> list:
    collation = f"tcloud_{lang}"
    return {
        "name": [name.collate(collation)],
        "type": [kind.collate(collation), name.collate(collation)],
        "size": [size],
        "modified": [updated],
        "uploaded": [created],
    }[sort_by]


class FileRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_with_chat(self, file_id: UUID) -> tuple[FileDB, int] | None:
        statement = (
            select(FileDB, StorageDB.tg_chat_id)
            .join(StorageDB)
            .where(FileDB.id == file_id, FileDB.trash_id.is_(None))
        )
        row = (await self._session.execute(statement)).first()
        return (row[0], row[1]) if row else None

    async def get_many_with_chat(
        self, file_ids: list[UUID]
    ) -> dict[UUID, tuple[FileDB, int]]:
        if not file_ids:
            return {}
        statement = (
            select(FileDB, StorageDB.tg_chat_id)
            .join(StorageDB)
            .where(among(FileDB.id, file_ids), FileDB.trash_id.is_(None))
        )
        return {
            row[0].id: (row[0], row[1])
            for row in (await self._session.execute(statement)).all()
        }

    async def get_missing_previews(
        self, kinds: list[str], after: tuple[str, UUID] | None, limit: int
    ) -> list[tuple[FileDB, int]]:
        statement = (
            select(FileDB, StorageDB.tg_chat_id)
            .join(StorageDB)
            .where(
                FileDB.encryption_header.is_not(None),
                FileDB.thumbnail.is_(None),
                FileDB.kind.in_(kinds),
            )
            .order_by(FileDB.kind, FileDB.id)
            .limit(limit)
        )
        if after:
            statement = statement.where(tuple_(FileDB.kind, FileDB.id) > after)
        return [
            (row[0], row[1]) for row in (await self._session.execute(statement)).all()
        ]

    async def set_thumbnail(self, file_id: UUID, header: bytes, data: bytes) -> None:
        await self._session.execute(
            update(FileDB)
            .where(
                FileDB.id == file_id,
                FileDB.encryption_header == header,
                FileDB.thumbnail.is_(None),
            )
            .values(thumbnail=data, updated_at=FileDB.updated_at)
        )
        await self._session.flush()

    async def clear_thumbnails(self, limit: int) -> tuple[int, int]:
        batch = (
            select(FileDB.id, func.octet_length(FileDB.thumbnail).label("size"))
            .where(FileDB.thumbnail.is_not(None))
            .limit(limit)
            .with_for_update(skip_locked=True)
            .cte("batch")
        )
        result = await self._session.execute(
            update(FileDB)
            .where(FileDB.id == batch.c.id)
            .values(thumbnail=None, updated_at=FileDB.updated_at)
            .returning(batch.c.size)
        )
        sizes = list(result.scalars().all())
        await self._session.flush()
        return len(sizes), sum(sizes)

    async def get_thumbnail(self, file_id: UUID) -> bytes | None:
        statement = select(FileDB.thumbnail).where(FileDB.id == file_id)
        return await self._session.scalar(statement)

    async def get_by_path(
        self, storage_id: UUID, folder: str, name: str
    ) -> FileDB | None:
        statement = select(FileDB).where(
            FileDB.storage_id == storage_id,
            FileDB.folder_path == folder,
            FileDB.name == name,
            FileDB.trash_id.is_(None),
        )
        return await self._session.scalar(statement)

    async def list_page(
        self,
        *,
        storage_id: UUID,
        folder: str,
        files: bool,
        folders: list[tuple[UUID, str, int, datetime, datetime]],
        sort_by: str,
        lang: str,
        descending: bool,
        folders_first: bool,
        after: tuple[int, list, UUID] | None,
        limit: int,
    ) -> list[tuple[int, UUID, list]]:
        def branch(group: int, keys: list, ident, source, conditions: list):
            statement = (
                select(
                    literal(group).label("grp"),
                    ident.label("id"),
                    *(key.label(f"k{index}") for index, key in enumerate(keys)),
                )
                .select_from(source)
                .where(*conditions)
            )
            if after and not (folders_first and after[0] != group):
                bound = tuple_(
                    *(literal(value, key.type) for value, key in zip(after[1], keys)),
                    literal(after[2], Uuid),
                )
                row = tuple_(*keys, ident)
                statement = statement.where(row < bound if descending else row > bound)
            statement = statement.order_by(
                *(item.desc() if descending else item.asc() for item in [*keys, ident])
            ).limit(limit)
            return select(statement.subquery())

        branches = []
        if folders and not (folders_first and after and after[0] == 1):
            columns = [
                column("id", Uuid),
                column("name", Text),
                column("size", BigInteger),
                column("updated_at", DateTime(timezone=True)),
                column("created_at", DateTime(timezone=True)),
            ]
            rows = (
                func.unnest(
                    *(
                        literal(list(data), ARRAY(item.type))
                        for item, data in zip(columns, zip(*folders))
                    )
                )
                .table_valued(*columns)
                .render_derived(name="listed_folders")
            )
            keys = list_keys(
                sort_by,
                lang,
                rows.c.name,
                literal(FOLDER_TYPE[lang], Text),
                rows.c.size,
                rows.c.updated_at,
                rows.c.created_at,
            )
            branches.append(branch(0, keys, rows.c.id, rows, []))
        if files:
            keys = list_keys(
                sort_by,
                lang,
                FileDB.name,
                file_type(FileDB.name, FileDB.kind),
                FileDB.size,
                FileDB.updated_at,
                FileDB.created_at,
            )
            conditions = [
                FileDB.storage_id == storage_id,
                FileDB.folder_path == folder,
                FileDB.trash_id.is_(None),
            ]
            branches.append(branch(1, keys, FileDB.id, FileDB, conditions))
        if not branches:
            return []
        page = union_all(*branches).subquery()
        collation = f"tcloud_{lang}" if sort_by in ("name", "type") else None
        keys = [
            page.c[f"k{index}"].collate(collation) if collation else page.c[f"k{index}"]
            for index in range(len(page.c) - 2)
        ]
        statement = (
            select(page)
            .order_by(
                *([page.c.grp] if folders_first else []),
                *(
                    item.desc() if descending else item.asc()
                    for item in [*keys, page.c.id]
                ),
            )
            .limit(limit)
        )
        return [
            (row["grp"], row["id"], [row[f"k{index}"] for index in range(len(keys))])
            for row in (await self._session.execute(statement)).mappings().all()
        ]

    async def get_in_folder(self, storage_id: UUID, folder: str) -> list[FileDB]:
        statement = (
            select(FileDB)
            .where(
                FileDB.storage_id == storage_id,
                FileDB.folder_path == folder,
                FileDB.trash_id.is_(None),
            )
            .order_by(FileDB.name)
        )
        return list((await self._session.scalars(statement)).all())

    async def get_below(self, storage_id: UUID, folder: str) -> list[FileDB]:
        statement = (
            select(FileDB)
            .where(FileDB.storage_id == storage_id, FileDB.trash_id.is_(None))
            .order_by(FileDB.folder_path, FileDB.name)
        )
        if folder:
            statement = statement.where(folder_and_below(FileDB.folder_path, folder))
        return list((await self._session.scalars(statement)).all())

    async def sizes_below(
        self,
        storage_id: UUID,
        folder: str,
        scopes: list[tuple[UUID, str, bool]] | None,
        children: list[str] | None = None,
    ) -> dict[str | None, tuple[int, int]]:
        rest = func.substr(FileDB.folder_path, len(folder) + 2 if folder else 1)
        child = case(
            (FileDB.folder_path == folder, None),
            else_=func.split_part(rest, "/", 1),
        ).label("child")
        statement = (
            select(child, func.count(), func.coalesce(func.sum(FileDB.size), 0))
            .where(
                FileDB.storage_id == storage_id,
                FileDB.trash_id.is_(None),
                readable(FileDB.storage_id, FileDB.folder_path, scopes),
            )
            .group_by(child)
        )
        if children is not None:
            statement = statement.where(
                or_(
                    *(
                        folder_and_below(
                            FileDB.folder_path, f"{folder}/{child}" if folder else child
                        )
                        for child in children
                    )
                )
            )
        elif folder:
            statement = statement.where(folder_and_below(FileDB.folder_path, folder))
        return {
            row[0]: (row[1], row[2])
            for row in (await self._session.execute(statement)).all()
        }

    async def search(
        self,
        *,
        scope: tuple[UUID, str] | None,
        scopes: list[tuple[UUID, str, bool]] | None,
        query: str | None,
        kinds: list[str],
        mimes: list[str],
        size_min: int | None,
        size_max: int | None,
        date_from: datetime | None,
        date_to: datetime | None,
        encrypted: bool | None,
        sort: str,
        lang: str,
        descending: bool,
        limit: int,
        offset: int,
    ) -> tuple[list[tuple[FileDB, int]], int]:
        conditions = in_scope(scope, scopes)
        if query:
            conditions.append(contains(FileDB.name, query))
        if kinds:
            conditions.append(FileDB.kind.in_(kinds))
        if mimes:
            conditions.append(FileDB.mime.in_(mimes))
        if size_min is not None:
            conditions.append(FileDB.size >= size_min)
        if size_max is not None:
            conditions.append(FileDB.size <= size_max)
        if date_from is not None:
            conditions.append(FileDB.updated_at >= date_from)
        if date_to is not None:
            conditions.append(FileDB.updated_at <= date_to)
        if encrypted is not None:
            conditions.append(
                FileDB.encryption_header.is_not(None)
                if encrypted
                else FileDB.encryption_header.is_(None)
            )
        total = await self._session.scalar(
            select(func.count()).select_from(FileDB).where(*conditions)
        )
        column = {
            "size": FileDB.size,
            "date": FileDB.updated_at,
        }.get(sort, FileDB.name.collate(f"tcloud_{lang}"))
        order = [column.desc() if descending else column.asc()]
        if sort == "relevance" and query:
            lowered = func.lower(FileDB.name)
            order.insert(
                0,
                case(
                    (lowered == func.lower(query), 0),
                    (
                        lowered.like(func.lower(escape_like(query) + "%"), escape="\\"),
                        1,
                    ),
                    else_=2,
                ),
            )
        statement = (
            select(FileDB, StorageDB.tg_chat_id)
            .join(StorageDB)
            .where(*conditions)
            .order_by(*order, FileDB.id)
            .limit(limit)
            .offset(offset)
        )
        rows = (await self._session.execute(statement)).all()
        return [(row[0], row[1]) for row in rows], total or 0

    async def activity(
        self,
        scope: tuple[UUID, str] | None,
        scopes: list[tuple[UUID, str, bool]] | None,
        since: datetime,
    ) -> list[tuple[date, int, int]]:
        day = func.date(func.timezone("UTC", FileDB.created_at)).label("day")
        statement = (
            select(day, func.count(), func.coalesce(func.sum(FileDB.size), 0))
            .where(*in_scope(scope, scopes), FileDB.created_at >= since)
            .group_by(day)
            .order_by(day)
        )
        return [
            (row[0], row[1], row[2])
            for row in (await self._session.execute(statement)).all()
        ]

    async def mime_counts(
        self,
        scope: tuple[UUID, str] | None,
        scopes: list[tuple[UUID, str, bool]] | None,
        limit: int,
    ) -> list[tuple[str, int]]:
        count = func.count()
        statement = (
            select(FileDB.mime, count)
            .where(*in_scope(scope, scopes))
            .group_by(FileDB.mime)
            .order_by(count.desc(), FileDB.mime)
            .limit(limit)
        )
        return [
            (row[0], row[1]) for row in (await self._session.execute(statement)).all()
        ]

    async def _messages(
        self, *conditions: ColumnElement[bool]
    ) -> list[tuple[UUID, int, int]]:
        statement = union_all(
            select(
                FileDB.id,
                FileDB.tg_message_id.label("first"),
                FileDB.tg_message_id,
            ).where(*conditions),
            select(FilePartDB.file_id, FileDB.tg_message_id, FilePartDB.tg_message_id)
            .join(FileDB, FileDB.id == FilePartDB.file_id)
            .where(*conditions, FilePartDB.index > 0),
        )
        return [
            (row[0], row[1], row[2])
            for row in (await self._session.execute(statement)).all()
        ]

    async def get_messages_below(
        self, storage_id: UUID, folder: str
    ) -> list[tuple[UUID, int, int]]:
        return await self._messages(
            FileDB.storage_id == storage_id,
            FileDB.trash_id.is_(None),
            folder_and_below(FileDB.folder_path, folder),
        )

    async def messages_of(self, file_ids: list[UUID]) -> list[tuple[UUID, int, int]]:
        if not file_ids:
            return []
        return await self._messages(among(FileDB.id, file_ids))

    async def get_parts(self, file_ids: list[UUID]) -> dict[UUID, list[FilePartDB]]:
        parts: dict[UUID, list[FilePartDB]] = {}
        if not file_ids:
            return parts
        statement = (
            select(FilePartDB)
            .where(among(FilePartDB.file_id, file_ids))
            .order_by(FilePartDB.file_id, FilePartDB.index)
        )
        for part in (await self._session.execute(statement)).scalars():
            parts.setdefault(part.file_id, []).append(part)
        return parts

    async def set_parts(self, file_id: UUID, parts: list[FilePartDB]) -> None:
        await self._session.execute(
            delete(FilePartDB).where(FilePartDB.file_id == file_id)
        )
        self._session.add_all(parts)
        await self._session.flush()

    async def create(self, file: FileDB) -> FileDB:
        self._session.add(file)
        await self._session.flush()
        return file

    async def update(self, file_id: UUID, values: dict) -> bool:
        result = await self._session.execute(
            update(FileDB).where(FileDB.id == file_id).values(**values)
        )
        return bool(result.rowcount)

    async def delete_by_messages(
        self, storage_id: UUID, message_ids: list[int]
    ) -> list[UUID]:
        if not message_ids:
            return []
        result = await self._session.execute(
            delete(FileDB)
            .where(*by_messages(storage_id, message_ids))
            .returning(FileDB.id)
        )
        return list(result.scalars().all())

    async def part_messages(
        self, storage_id: UUID, message_ids: list[int]
    ) -> list[int]:
        if not message_ids:
            return []
        statement = select(FilePartDB.tg_message_id).where(
            FilePartDB.file_id.in_(
                select(FileDB.id).where(*by_messages(storage_id, message_ids))
            )
        )
        return list((await self._session.execute(statement)).scalars().all())

    async def delete_if_message(self, file_id: UUID, message_id: int) -> bool:
        result = await self._session.execute(
            delete(FileDB).where(
                FileDB.id == file_id, FileDB.tg_message_id == message_id
            )
        )
        return bool(result.rowcount)

    async def delete_if_messages(self, files: set[tuple[UUID, int]]) -> None:
        if not files:
            return
        ids, message_ids = zip(*files)
        columns = [column("id", Uuid), column("message_id", BigInteger)]
        read = (
            func.unnest(
                literal(list(ids), ARRAY(Uuid)),
                literal(list(message_ids), ARRAY(BigInteger)),
            )
            .table_valued(*columns)
            .render_derived(name="read_files")
        )
        await self._session.execute(
            delete(FileDB)
            .where(
                tuple_(FileDB.id, FileDB.tg_message_id).in_(
                    select(read.c.id, read.c.message_id)
                )
            )
            .execution_options(synchronize_session=False)
        )
