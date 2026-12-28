import asyncio
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import (
    FolderNotFoundError,
    PathConflictError,
    StoredFileNotFoundError,
    TrashEntryNotFoundError,
    TrashItemLostError,
)
from src.application.schemas import (
    Actor,
    SettingsServiceRead,
    TrashEntryServiceRead,
    TrashListServiceRead,
    TrashPurgeServiceRead,
    TrashRestoreServiceRead,
    TrashSettingsServiceRead,
)
from src.application.services.access import (
    allowed,
    manages,
    read_scopes,
    require_owner,
)
from src.application.services.storage import StorageService
from src.config import settings
from src.infrastructure.background import AppRuntime
from src.infrastructure.database.models import FileDB, TrashEntryDB
from src.infrastructure.database.repositories import (
    FileRepository,
    FolderRepository,
    StorageRepository,
    TrashRepository,
    UserRepository,
)
from src.infrastructure.database.repositories.trash import visible
from src.infrastructure.database.session import session_factory
from src.infrastructure.enums import Permission
from src.infrastructure.integrations import (
    Origin,
    TelegramFloodWaitError,
    TelegramPausedError,
    TelegramRestrictedError,
    TelegramUnauthorizedError,
    TelegramUnavailableError,
    background,
    origin,
)
from src.utilities.errors import TCloudError
from src.utilities.parsers import check_segment, join_path

Conflict = Literal["replace", "keep_both"]


async def trash_policy(
    session: AsyncSession, storage_id: UUID
) -> TrashSettingsServiceRead:
    users = UserRepository(session)
    storage = await StorageRepository(session).get_by_id(storage_id)
    owner = storage and storage.owner_id and await users.get_by_id(storage.owner_id)
    user = owner or await users.get_root()
    return SettingsServiceRead.from_stored(user.settings if user else {})[0].trash


async def move_file(session: AsyncSession, actor: Actor, file: FileDB) -> UUID | None:
    policy = await trash_policy(session, file.storage_id)
    if not policy.enabled:
        return None
    repo = TrashRepository(session)
    entry = await repo.create(
        storage_id=file.storage_id,
        kind="file",
        path="/".join(filter(None, (file.folder_path, file.name))),
        size=file.size,
        files=1,
        deleted_by=actor.user_id,
        purge_at=datetime.now(UTC) + timedelta(days=policy.retention_days),
    )
    if not await repo.trash_file(file.id, entry.id):
        raise StoredFileNotFoundError("file not found")
    await session.commit()
    logger.info("File {} moved to trash {}", file.id, entry.id)
    return entry.id


async def move_folder(
    session: AsyncSession, actor: Actor, storage_id: UUID, path: str
) -> tuple[UUID | None, int] | None:
    policy = await trash_policy(session, storage_id)
    if not policy.enabled:
        return None
    repo = TrashRepository(session)
    entry = await repo.create(
        storage_id=storage_id,
        kind="folder",
        path=path,
        size=0,
        files=0,
        deleted_by=actor.user_id,
        purge_at=datetime.now(UTC) + timedelta(days=policy.retention_days),
    )
    folders, files, size = await repo.trash_folder(storage_id, path, entry.id)
    if path and not folders:
        raise FolderNotFoundError("folder not found")
    if not folders and not files:
        await session.rollback()
        return None, 0
    entry.files, entry.size = files, size
    await session.commit()
    logger.info(
        "Folder {} moved to trash {} with {} files",
        join_path(storage_id, path),
        entry.id,
        files,
    )
    return entry.id, files


def entry_target(entry: TrashEntryDB) -> tuple[str, bool]:
    if entry.kind == "folder":
        return entry.path, True
    return entry.path.rpartition("/")[0], False


class TrashService:
    def __init__(
        self,
        session: AsyncSession,
        runtime: AppRuntime,
        storage_service: StorageService,
    ) -> None:
        self._session = session
        self._runtime = runtime
        self._storage_service = storage_service
        self._repo = TrashRepository(session)
        self._files = FileRepository(session)
        self._folders = FolderRepository(session)

    @staticmethod
    def _visible(actor: Actor):
        return visible(
            None if actor.is_admin else actor.owned,
            actor.user_id,
            read_scopes(actor, permission=Permission.DELETE) or [],
        )

    async def _entry(self, actor: Actor, entry_id: UUID) -> TrashEntryDB:
        entry = await self._repo.get(entry_id)
        if entry and not manages(actor, entry.storage_id):
            folder, subtree = entry_target(entry)
            if entry.deleted_by != actor.user_id or not allowed(
                actor, entry.storage_id, folder, Permission.DELETE, subtree
            ):
                entry = None
        if not entry:
            raise TrashEntryNotFoundError("trash entry not found")
        return entry

    async def list(
        self, actor: Actor, storage_id: UUID | None, limit: int, offset: int
    ) -> TrashListServiceRead:
        condition = self._visible(actor)
        if storage_id:
            condition = condition & (TrashEntryDB.storage_id == storage_id)
        rows, total, purging = await self._repo.page(condition, limit, offset)
        remaining = await self._repo.remaining([entry.id for entry, _ in rows])
        chats = {
            storage.id: storage.tg_chat_id
            for storage in [
                await self._storage_service.get_db(storage_id)
                for storage_id in {entry.storage_id for entry, _ in rows}
            ]
        }
        infos = await self._storage_service.channel_infos(list(set(chats.values())))
        items = []
        for entry, login in rows:
            lost = max(entry.files - remaining.get(entry.id, 0), 0)
            info = infos.get(chats[entry.storage_id])
            items.append(
                TrashEntryServiceRead(
                    id=entry.id,
                    storage_id=entry.storage_id,
                    storage_name=info.title if info else None,
                    path=join_path(entry.storage_id, entry.path),
                    name=entry.path.rpartition("/")[2] or (info.title if info else ""),
                    kind=entry.kind,
                    size=entry.size,
                    files=entry.files,
                    deleted_by=login,
                    deleted_at=entry.created_at,
                    purge_at=entry.purge_at,
                    lost=bool(lost),
                    lost_files=lost,
                )
            )
        return TrashListServiceRead(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
            has_more=offset + len(items) < total,
            purging=purging,
        )

    async def _free_name(
        self, storage_id: UUID, folder: str, name: str, taken: set[tuple[str, str]]
    ) -> str:
        stem, dot, suffix = name.rpartition(".")
        if not stem:
            stem, dot, suffix = name, "", ""
        for index in range(2, 10_000):
            candidate = f"{stem}-{index}{dot}{suffix}"
            if (
                (folder, candidate) not in taken
                and not await self._files.get_by_path(storage_id, folder, candidate)
                and not await self._runtime.store.path_locked(
                    join_path(storage_id, folder, candidate)
                )
            ):
                check_segment(candidate, new=True)
                taken.add((folder, candidate))
                return candidate
        raise PathConflictError("no free name left")

    async def restore(
        self, actor: Actor, entry_id: UUID, on_conflict: Conflict | None
    ) -> TrashRestoreServiceRead:
        entry = await self._entry(actor, entry_id)
        storage = await self._storage_service.get_db(entry.storage_id)
        left = (await self._repo.remaining([entry.id])).get(entry.id, 0)
        if entry.kind == "file" and not left:
            raise TrashItemLostError(
                "the file was deleted from Telegram while in the trash"
            )
        clashes = await self._repo.clashes(entry.id)
        path = join_path(entry.storage_id, entry.path)
        replaced = 0
        if on_conflict == "replace" and clashes:
            stored = await self._files.messages_of([live.id for _, live in clashes])
            messages = [message_id for _, _, message_id in stored]
            async with self._runtime.store.active(entry.storage_id, "write"):
                self._runtime.media.forget(storage.tg_chat_id, messages)
                await self._runtime.telegram.delete(storage.tg_chat_id, messages)
            await self._files.delete_if_messages(
                {(ident, first) for ident, first, _ in stored}
            )
            await self._session.commit()
            replaced = len(clashes)
            clashes = await self._repo.clashes(entry.id)
        if clashes and on_conflict != "keep_both":
            taken = await self._repo.names(entry.id)
            trashed = clashes[0][0]
            extra = (
                {
                    "suggested_name": await self._free_name(
                        entry.storage_id, trashed.folder_path, trashed.name, taken
                    )
                }
                if entry.kind == "file"
                else {"conflicts": len(clashes)}
            )
            raise PathConflictError(
                (
                    f"{path} already exists"
                    if entry.kind == "file"
                    else f"{len(clashes)} files of {path} already exist"
                ),
                **extra,
            )
        if clashes:
            taken = await self._repo.names(entry.id)
            for trashed, _ in clashes:
                name = await self._free_name(
                    entry.storage_id, trashed.folder_path, trashed.name, taken
                )
                await self._repo.rename(trashed.id, name)
                if entry.kind == "file":
                    path = join_path(entry.storage_id, trashed.folder_path, name)
        restored = await self._repo.untrash(entry.id)
        folder, _ = entry_target(entry)
        await self._folders.ensure(entry.storage_id, folder)
        await self._repo.drop(entry)
        await self._session.commit()
        logger.info(
            "Trash {} restored to {} by {}: {} files",
            entry.id,
            path,
            actor.login,
            restored,
        )
        return TrashRestoreServiceRead(
            path=path,
            kind=entry.kind,
            restored_files=restored,
            lost_files=max(entry.files - left, 0),
            replaced=replaced,
            renamed=len(clashes),
        )

    async def purge(self, actor: Actor, entry_id: UUID) -> TrashPurgeServiceRead:
        entry = await self._entry(actor, entry_id)
        require_owner(actor, entry.storage_id)
        return await self._expire(actor, TrashEntryDB.id == entry.id)

    async def empty(
        self, actor: Actor, storage_id: UUID | None
    ) -> TrashPurgeServiceRead:
        if storage_id:
            require_owner(actor, storage_id)
            return await self._expire(actor, TrashEntryDB.storage_id == storage_id)
        if actor.is_admin:
            return await self._expire(actor, TrashEntryDB.id.is_not(None))
        return await self._expire(actor, TrashEntryDB.storage_id.in_(actor.owned))

    async def _expire(self, actor: Actor, condition) -> TrashPurgeServiceRead:
        entries, files = await self._repo.expire(condition)
        await self._session.commit()
        logger.info(
            "{} trash entries with {} files queued for purge by {}",
            entries,
            files,
            actor.login,
        )
        return TrashPurgeServiceRead(entries=entries, files=files)


class TrashPurger:
    def __init__(self, runtime: AppRuntime) -> None:
        self._runtime = runtime

    async def _delete(
        self, chat_id: int, storage_id: UUID, messages: list[int]
    ) -> None:
        while True:
            try:
                async with self._runtime.store.active(storage_id, "write"):
                    self._runtime.media.forget(chat_id, messages)
                    await self._runtime.telegram.delete(chat_id, messages)
                return
            except TelegramFloodWaitError as error:
                logger.warning("Trash purge: Telegram flood wait {} s", error.seconds)
                await asyncio.sleep(error.seconds)
            except (
                TelegramUnavailableError,
                TelegramUnauthorizedError,
                TelegramPausedError,
                TelegramRestrictedError,
            ):
                raise
            except TCloudError as error:
                logger.warning(
                    "Trash purge: messages {} left in Telegram chat {}: {}",
                    messages,
                    chat_id,
                    error.message,
                )
                return

    async def purge(self) -> int:
        with background(), origin(Origin.TRASH):
            return await self._purge()

    async def _purge(self) -> int:
        purged = 0
        config = settings.telegram
        while self._runtime.telegram.authorized:
            async with session_factory() as session:
                repo = TrashRepository(session)
                found = await repo.next_expired(datetime.now(UTC))
                if not found:
                    break
                entry, chat_id = found
                batch = await repo.file_batch(entry.id, config.TRASH_PURGE_BATCH)
                if not batch:
                    await repo.drop(entry)
                    await session.commit()
                    logger.info("Trash entry {} purged", entry.id)
                    continue
                files = FileRepository(session)
                stored = await files.messages_of(batch)
                messages = [message_id for _, _, message_id in stored]
                await self._delete(chat_id, entry.storage_id, messages)
                await files.delete_if_messages(
                    {(ident, first) for ident, first, _ in stored}
                )
                await session.commit()
            purged += len(batch)
            await asyncio.sleep(config.TRASH_PURGE_PAUSE)
        return purged

    async def run(self) -> None:
        while True:
            await asyncio.sleep(settings.telegram.TRASH_PURGE_INTERVAL)
            try:
                await self.purge()
            except (
                TelegramUnavailableError,
                TelegramUnauthorizedError,
                TelegramPausedError,
                TelegramRestrictedError,
            ) as error:
                logger.warning("Trash purge paused: {}", error.message)
            except Exception:
                logger.exception("Trash purge failed")
