import hmac
import secrets
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import (
    StoredFileNotFoundError,
    UserBlockedError,
    UserPendingError,
    WebdavAuthError,
    WebdavBusyError,
    WebdavConflictError,
    WebdavDisabledError,
    WebdavExistsError,
    WebdavLockedError,
    WebdavPendingError,
    WebdavPreconditionError,
)
from src.application.schemas import (
    Actor,
    DrivePasswordServiceRead,
    DriveServiceRead,
    UploadServiceCreate,
)
from src.application.services.access import (
    allowed,
    can_see_storage,
    leads_to_grant,
    require,
    require_upload,
)
from src.application.services.drive import (
    assign_name,
    issue_password,
    secret_context,
)
from src.application.services.file import FileService
from src.application.services.folder import FolderService
from src.application.services.storage import StorageService, root_settings
from src.application.services.upload import UploadService
from src.application.services.user_auth import check_active, make_actor
from src.infrastructure.background import AppRuntime
from src.infrastructure.database.models import FileDB, StorageDB
from src.infrastructure.database.repositories import (
    FileRepository,
    FolderRepository,
    StorageRepository,
    UserRepository,
    WebdavRepository,
)
from src.infrastructure.enums import Permission
from src.infrastructure.security import (
    DecryptionError,
    check_available,
    open_secret,
)
from src.utilities.parsers import check_segment, join_path

DAV_PREFIX = "/dav"
UPLOAD_SLOTS = "dav_uploads"
BUSY_RETRY = 10
PENDING_RETRY = 5
PLACEHOLDER_TTL = 3600
LOCK_MAX = 3600
FINISHED = {"done", "failed", "cancelled"}
JUNK_NAMES = frozenset(
    {
        ".ds_store",
        ".spotlight-v100",
        ".trashes",
        ".fseventsd",
        ".temporaryitems",
        ".documentrevisions-v100",
        ".volumeicon.icns",
        ".localized",
        ".apdisk",
        ".metadata_never_index",
        ".metadata_never_index_unless_rootfs",
        ".metadata_direct_scope_only",
        "thumbs.db",
        "ehthumbs.db",
        "ehthumbs_vista.db",
        "desktop.ini",
        "$recycle.bin",
        "system volume information",
    }
)


def junk(path: str) -> bool:
    return any(
        segment.lower() in JUNK_NAMES or segment.startswith("._")
        for segment in path.split("/")
    )


def parent_of(path: str) -> tuple[str, str]:
    folder, _, name = path.rpartition("/")
    return folder, name


def drive_url(name: str) -> str:
    return f"{DAV_PREFIX}/{quote(name, safe='')}/"


@dataclass
class Drive:
    storage: StorageDB
    actor: Actor

    @property
    def storage_id(self) -> UUID:
        return self.storage.id


@dataclass
class Entry:
    path: str
    folder: bool
    created: datetime
    modified: datetime
    size: int = 0
    file: FileDB | None = None
    pending: dict | None = None

    @property
    def name(self) -> str:
        return parent_of(self.path)[1]

    @property
    def mime(self) -> str:
        return self.file.mime if self.file else "application/octet-stream"

    @property
    def etag(self) -> str:
        if self.pending:
            return f'"pending-{self.pending.get("task") or self.pending["at"]}"'
        return f'"{self.file.tg_message_id}"' if self.file else ""


def pending_entry(path: str, pending: dict, file: FileDB | None) -> Entry:
    at = datetime.fromtimestamp(pending["at"], UTC)
    return Entry(
        path=path,
        folder=False,
        created=file.created_at if file else at,
        modified=at,
        size=pending["size"],
        file=file,
        pending=pending,
    )


def file_entry(file: FileDB) -> Entry:
    return Entry(
        path="/".join(part for part in (file.folder_path, file.name) if part),
        folder=False,
        created=file.created_at,
        modified=file.updated_at,
        size=file.size,
        file=file,
    )


class WebdavService:
    def __init__(
        self,
        session: AsyncSession,
        runtime: AppRuntime,
        storage_service: StorageService,
        file_service: FileService,
        folder_service: FolderService,
        upload_service: UploadService,
    ) -> None:
        self._session = session
        self._runtime = runtime
        self._store = runtime.store
        self._storages = storage_service
        self._file_service = file_service
        self._folder_service = folder_service
        self._uploads = upload_service
        self._repo = WebdavRepository(session)
        self._storage_repo = StorageRepository(session)
        self._users = UserRepository(session)
        self._files = FileRepository(session)
        self._folders = FolderRepository(session)

    async def check_enabled(self) -> None:
        if not (await root_settings(self._session)).webdav.enabled:
            raise WebdavDisabledError("WebDAV drives are switched off by root")

    async def drives(self, actor: Actor) -> list[DriveServiceRead]:
        storages = [
            storage
            for storage in await self._storage_repo.get_all()
            if can_see_storage(actor, storage.id)
        ]
        infos = await self._storages.channel_infos(
            [storage.tg_chat_id for storage in storages]
        )
        titles = {
            storage.id: (info.title if (info := infos.get(storage.tg_chat_id)) else "")
            for storage in storages
        }
        for storage in storages:
            await assign_name(self._session, storage, titles[storage.id])
        await self._session.commit()
        issued = await self._repo.storage_ids(actor.user_id)
        return [
            DriveServiceRead(
                storage_id=storage.id,
                title=titles[storage.id],
                name=storage.dav_name,
                url=drive_url(storage.dav_name),
                login=actor.login,
                has_password=storage.id in issued,
            )
            for storage in storages
        ]

    async def password(
        self, actor: Actor, storage_id: UUID, regenerate: bool = False
    ) -> DrivePasswordServiceRead:
        self._storages.check_visible(actor, storage_id)
        await self._storages.get_db(storage_id)
        found = None if regenerate else await self._repo.get(actor.user_id, storage_id)
        if found:
            password = open_secret(
                found.secret, secret_context(actor.user_id, storage_id)
            ).decode()
        else:
            check_available()
            password = await issue_password(
                self._session, actor.user_id, storage_id, replace=True
            )
            await self._session.commit()
            logger.info(
                "WebDAV password of user {} for storage {} {}",
                actor.user_id,
                storage_id,
                "regenerated" if regenerate else "issued",
            )
        return DrivePasswordServiceRead(
            storage_id=storage_id, login=actor.login, password=password
        )

    async def authenticate(self, name: str, login: str, password: str) -> Drive:
        storage = await self._storage_repo.get_by_dav_name(name)
        user = await self._users.get_by_login(login) if login else None
        found = await self._repo.get(user.id, storage.id) if user and storage else None
        expected = secrets.token_bytes(32)
        if found:
            try:
                expected = open_secret(
                    found.secret, secret_context(user.id, storage.id)
                )
            except DecryptionError:
                logger.warning(
                    "WebDAV password of user {} for storage {} does not decrypt",
                    user.id,
                    storage.id,
                )
        matched = hmac.compare_digest(password.encode(), expected)
        if not (found and matched):
            raise WebdavAuthError("wrong drive, login or password")
        try:
            check_active(user)
        except UserBlockedError, UserPendingError:
            raise WebdavAuthError("wrong drive, login or password") from None
        actor = await make_actor(self._session, user)
        if not can_see_storage(actor, storage.id):
            raise WebdavAuthError("wrong drive, login or password")
        return Drive(storage, actor)

    @staticmethod
    def _browsable(drive: Drive, folder: str) -> bool:
        return allowed(
            drive.actor, drive.storage_id, folder, Permission.READ
        ) or leads_to_grant(drive.actor, drive.storage_id, folder)

    @staticmethod
    def _readable(drive: Drive, folder: str) -> bool:
        return allowed(drive.actor, drive.storage_id, folder, Permission.READ)

    async def _pending(self, drive: Drive) -> dict[str, dict]:
        entries = await self._store.dav_pending(drive.storage_id)
        if not entries:
            return {}
        tasks = [entry["task"] for entry in entries.values() if entry.get("task")]
        statuses = {
            task["id"]: task.get("status")
            for task in await self._store.get_many(tasks, ("status",))
        }
        now = time.time()
        stale = [
            path
            for path, entry in entries.items()
            if (
                statuses.get(entry["task"], "done") in FINISHED
                if entry.get("task")
                else entry["at"] + PLACEHOLDER_TTL < now
            )
        ]
        await self._store.drop_dav_pending(drive.storage_id, *stale)
        return {path: entry for path, entry in entries.items() if path not in stale}

    def _root(self, drive: Drive) -> Entry:
        storage = drive.storage
        return Entry(
            path="",
            folder=True,
            created=storage.created_at,
            modified=storage.updated_at,
        )

    async def resolve(self, drive: Drive, path: str) -> Entry | None:
        if not path:
            return self._root(drive)
        folder = await self._folders.get_by_path(drive.storage_id, path)
        if folder:
            if not self._browsable(drive, path):
                return None
            return Entry(
                path=path,
                folder=True,
                created=folder.created_at,
                modified=folder.updated_at,
            )
        parent, name = parent_of(path)
        if not self._readable(drive, parent):
            return None
        file = await self._files.get_by_path(drive.storage_id, parent, name)
        pending = (await self._pending(drive)).get(path)
        if pending:
            return pending_entry(path, pending, file)
        return file_entry(file) if file else None

    async def children(self, drive: Drive, entry: Entry) -> list[Entry]:
        storage_id, path = drive.storage_id, entry.path
        items = [
            Entry(
                path=folder.path,
                folder=True,
                created=folder.created_at,
                modified=folder.updated_at,
            )
            for folder in await self._folders.get_children(storage_id, path)
            if self._browsable(drive, folder.path)
        ]
        if not self._readable(drive, path):
            return items
        files = {
            file.name: file
            for file in await self._files.get_in_folder(storage_id, path)
        }
        pending = {
            name: entry
            for item, entry in (await self._pending(drive)).items()
            for parent, name in [parent_of(item)]
            if parent == path
        }
        items += [
            (
                pending_entry(item.path, pending[item.name], item.file)
                if item.name in pending
                else item
            )
            for item in map(file_entry, files.values())
        ]
        items += [
            pending_entry("/".join(filter(None, (path, name))), entry, None)
            for name, entry in pending.items()
            if name not in files
        ]
        return items

    async def check_unlocked(
        self, drive: Drive, if_header: str | None, *paths: str
    ) -> None:
        for path in paths:
            lock = await self._store.dav_lock(drive.storage_id, path)
            if lock and lock["token"] not in (if_header or ""):
                raise WebdavLockedError(f"/{path} is locked")

    async def _parent_folder(self, drive: Drive, path: str) -> str:
        parent, _ = parent_of(path)
        if not await self._folders.exists(drive.storage_id, parent):
            raise WebdavConflictError("the parent folder does not exist")
        return parent

    async def put(
        self, drive: Drive, path: str, size: int, body: AsyncIterator[bytes]
    ) -> bool:
        parent, name = parent_of(path)
        check_segment(name, new=True)
        if not path or await self._folders.exists(drive.storage_id, path):
            raise WebdavExistsError("a folder cannot be overwritten with a file")
        await self._parent_folder(drive, path)
        target = join_path(drive.storage_id, parent, name)
        existing = await self._files.get_by_path(drive.storage_id, parent, name)
        on_conflict = "replace" if existing else "error"
        require_upload(drive.actor, target, on_conflict)
        if size == 0:
            await self._store.keep_dav_pending(
                drive.storage_id,
                path,
                {
                    "task": None,
                    "size": 0,
                    "user": str(drive.actor.user_id),
                    "at": time.time(),
                },
            )
            return existing is None
        limit = (await root_settings(self._session)).webdav.max_uploads
        owner = drive.actor.user_id
        member = await self._store.take_slot(UPLOAD_SLOTS, owner, limit)
        if member is None:
            raise WebdavBusyError(
                f"at most {limit} WebDAV uploads at once, retry later",
                retry_after=BUSY_RETRY,
                limit=limit,
            )
        data = UploadServiceCreate(
            path=target,
            size=size,
            send_as="file",
            on_conflict=on_conflict,
            priority="normal",
            callback_url="",
        )
        async with self._store.slot(UPLOAD_SLOTS, owner, member):
            task = await self._uploads.upload(drive.actor, data, body)
        await self._store.keep_dav_pending(
            drive.storage_id,
            path,
            {"task": str(task.id), "size": size, "user": str(owner), "at": time.time()},
        )
        logger.info("WebDAV upload {} queued as task {}", target, task.id)
        return existing is None

    async def pending_body(self, drive: Drive, entry: Entry) -> Path | None:
        pending = entry.pending
        if not pending or not pending.get("task"):
            return None
        if pending["user"] != str(drive.actor.user_id):
            return None
        task = await self._store.get(pending["task"], ("params",))
        source = Path(task["params"]["file"]) if task and task.get("params") else None
        return source if source and source.is_file() else None

    def check_readable(self, entry: Entry) -> None:
        if entry.pending and entry.pending.get("task") and not entry.file:
            raise WebdavPendingError(
                "the file is still being uploaded to Telegram, retry later",
                retry_after=PENDING_RETRY,
            )

    async def mkcol(self, drive: Drive, path: str) -> None:
        if not path or await self.resolve(drive, path):
            raise WebdavExistsError("the resource already exists")
        check_segment(parent_of(path)[1], new=True)
        await self._parent_folder(drive, path)
        await self._folder_service.create(
            drive.actor, join_path(drive.storage_id, path)
        )

    async def delete(self, drive: Drive, path: str) -> None:
        entry = await self.resolve(drive, path)
        if entry is None:
            raise StoredFileNotFoundError("not found")
        if not path:
            raise WebdavExistsError("the root of a drive cannot be deleted")
        if entry.folder:
            await self._folder_service.delete(
                drive.actor, join_path(drive.storage_id, path)
            )
            return
        if entry.pending:
            if entry.pending.get("task"):
                raise WebdavConflictError("the file is still being uploaded")
            require(
                drive.actor, drive.storage_id, parent_of(path)[0], Permission.DELETE
            )
            await self._store.drop_dav_pending(drive.storage_id, path)
        if entry.file:
            await self._file_service.delete(drive.actor, entry.file.id)

    async def move(
        self, drive: Drive, source: str, target: str, overwrite: bool
    ) -> bool:
        entry = await self.resolve(drive, source)
        if entry is None:
            raise StoredFileNotFoundError("not found")
        if not source or not target or source == target:
            raise WebdavExistsError("this resource cannot be moved there")
        if entry.folder and target.startswith(source + "/"):
            raise WebdavConflictError("a folder cannot be moved into itself")
        if source.startswith(target + "/"):
            raise WebdavConflictError("a resource cannot replace its own parent folder")
        if entry.pending:
            raise WebdavConflictError("the file is still being uploaded")
        actor, storage_id = drive.actor, drive.storage_id
        new_parent, new_name = parent_of(target)
        check_segment(new_name, new=True)
        await self._parent_folder(drive, target)
        old_parent, _ = parent_of(source)
        require(actor, storage_id, old_parent, Permission.DELETE)
        require(actor, storage_id, new_parent, Permission.UPLOAD)
        busy = await self._store.path_locked(join_path(storage_id, target))
        if entry.folder:
            require(actor, storage_id, source, Permission.DELETE, subtree=True)
            busy = busy or await self._store.busy_below(join_path(storage_id, source))
        if busy:
            raise WebdavConflictError("uploads are in progress at the source or target")
        existing = await self.resolve(drive, target)
        if existing and not overwrite:
            raise WebdavPreconditionError("the destination exists")
        if existing:
            await self.delete(drive, target)
        try:
            if entry.folder:
                await self._folders.move_tree(storage_id, source, target)
            else:
                await self._files.update(
                    entry.file.id, {"folder_path": new_parent, "name": new_name}
                )
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            raise WebdavConflictError("the destination is taken") from None
        logger.info("WebDAV moved {} to {} in storage {}", source, target, storage_id)
        return existing is None

    async def lock(
        self, drive: Drive, path: str, owner: str, depth: str, timeout: int
    ) -> tuple[dict, bool]:
        entry = await self.resolve(drive, path)
        folder = path if entry and entry.folder else parent_of(path)[0]
        if entry is None and not self._readable(drive, folder):
            raise StoredFileNotFoundError("not found")
        require(drive.actor, drive.storage_id, folder, Permission.UPLOAD)
        lock = {
            "token": f"opaquelocktoken:{uuid4()}",
            "user": str(drive.actor.user_id),
            "owner": owner,
            "depth": depth,
            "timeout": min(timeout, LOCK_MAX),
        }
        if not await self._store.take_dav_lock(
            drive.storage_id, path, lock, lock["timeout"]
        ):
            raise WebdavLockedError(f"/{path} is locked")
        return lock, entry is None

    async def refresh_lock(
        self, drive: Drive, path: str, token: str, timeout: int
    ) -> dict:
        lock = await self._store.dav_lock(drive.storage_id, path)
        timeout = min(timeout, LOCK_MAX)
        if not lock or not await self._store.refresh_dav_lock(
            drive.storage_id, path, token, timeout
        ):
            raise WebdavPreconditionError("the lock token does not match")
        return {**lock, "timeout": timeout}

    async def unlock(self, drive: Drive, path: str, token: str) -> None:
        if not await self._store.drop_dav_lock(drive.storage_id, path, token):
            raise WebdavConflictError("the lock token does not match")
