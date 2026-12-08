import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid7

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import (
    ChunkTooLargeError,
    EncryptRequiresFileError,
    FileTooLargeError,
    ForbiddenError,
    LengthRequiredError,
    OffsetMismatchError,
    PathConflictError,
    ScanBypassForbiddenError,
    SendQuotaExceededError,
    SessionNotAuthorizedError,
    SizeMismatchError,
    TaskFinishedError,
    TaskNotFoundError,
    TaskNotQueuedError,
    TaskNotRetryableError,
    TempQuotaExceededError,
    TooManyTasksError,
    TooManyUploadSessionsError,
    UploadInProgressError,
    UploadSessionBusyError,
    UploadSessionNotFoundError,
)
from src.application.schemas import (
    SKIPPED,
    Actor,
    BatchItemServiceRead,
    BatchServiceRead,
    TaskServiceRead,
    UploadServiceCreate,
    UploadSessionServiceRead,
)
from src.application.services.access import allowed, require
from src.application.services.storage import StorageService, root_settings
from src.application.services.task import TaskService
from src.application.services.temp import (
    append_body,
    cancel_task,
    drop_session,
    temp_path,
    write_body,
)
from src.config import settings
from src.infrastructure.background import AppRuntime, enqueue
from src.infrastructure.database.repositories import FileRepository, UserRepository
from src.infrastructure.enums import (
    Permission,
    TaskPriority,
    TaskSource,
    TaskStage,
    TaskStatus,
    TelegramSession,
    UploadQueue,
    UserRole,
)
from src.infrastructure.integrations import session_exists
from src.infrastructure.integrations.web import check_scheme, check_webhook
from src.infrastructure.security import check_available
from src.utilities.errors import TCloudError
from src.utilities.parsers import check_segment, join_path, split_file

NO_LIMIT = 2**63 - 1


def task_priority(actor: Actor, priority: str) -> TaskPriority:
    level = TaskPriority(priority)
    if level == TaskPriority.HIGH and not actor.is_admin:
        return TaskPriority.NORMAL
    return level


async def start_task(
    runtime: AppRuntime, task: dict, queue: UploadQueue, generation: int
) -> None:
    await runtime.store.activate(task["id"])
    try:
        async with runtime.handoff_lock:
            await runtime.store.join_queue(task["id"], queue, task["priority_level"])
            await enqueue(
                queue,
                task["priority_level"],
                task_id=str(task["id"]),
                generation=generation,
            )
    except TCloudError as error:
        await runtime.store.update(
            task["id"], status=TaskStatus.FAILED, error=error.to_dict()
        )
        await runtime.store.release(task["id"], task["path"])
        raise


async def check_quota(store, actor: Actor, size: int, session: bool) -> None:
    if actor.role == UserRole.ROOT:
        return
    sessions, held = await store.user_disk(actor.user_id)
    limit = settings.upload.USER_MAX_SESSIONS
    if session and limit and sessions >= limit:
        raise TooManyUploadSessionsError(
            f"you already have {sessions} open upload sessions, finish or abort one",
            limit=limit,
        )
    quota = settings.upload.USER_DISK_QUOTA_MB * 1024 * 1024
    if quota and held + size > quota:
        raise TempQuotaExceededError(
            f"your uploads in progress already take {held} bytes on the server, "
            f"the limit is {quota}",
            limit=quota,
            used=held,
        )


async def hold_quota(store, actor: Actor, task_id: UUID, size: int) -> None:
    await check_quota(store, actor, size, False)
    await store.use_disk(task_id, actor.user_id, size, settings.upload.LOCK_TTL)


class UploadService:
    def __init__(
        self,
        session: AsyncSession,
        runtime: AppRuntime,
        storage_service: StorageService,
        task_service: TaskService,
    ) -> None:
        self._session = session
        self._runtime = runtime
        self._store = runtime.store
        self._storages = storage_service
        self._tasks = task_service
        self._files = FileRepository(session)
        self._users = UserRepository(session)

    async def _taken(self, storage_id: UUID, folder: str, name: str) -> bool:
        if await self._files.get_by_path(storage_id, folder, name):
            return True
        return await self._store.path_locked(join_path(storage_id, folder, name))

    async def _free_name(self, storage_id: UUID, folder: str, name: str) -> str:
        stem, dot, suffix = name.rpartition(".")
        if not stem:
            stem, dot, suffix = name, "", ""
        for index in range(2, 10_000):
            candidate = f"{stem}-{index}{dot}{suffix}"
            if not await self._taken(storage_id, folder, candidate):
                check_segment(candidate, new=True)
                return candidate
        raise PathConflictError("no free name left")

    async def _check_active(self) -> None:
        limit = settings.upload.MAX_ACTIVE_TASKS
        active = await self._store.count_active() if limit else 0
        if limit and active >= limit:
            raise TooManyTasksError(
                f"{active} uploads are already in progress, try later", retry_after=30
            )

    @staticmethod
    def _check_access(actor: Actor, path: str, on_conflict: str) -> None:
        storage_id, folder, _ = split_file(path)
        require(actor, storage_id, folder, Permission.UPLOAD)
        if on_conflict == "replace":
            require(actor, storage_id, folder, Permission.DELETE)

    async def _new_task(
        self,
        actor: Actor,
        data: UploadServiceCreate,
        batch_id: UUID | None,
        check_send: bool = True,
    ) -> tuple[dict, bool]:
        if not actor.is_admin:
            if data.skip_scan or data.allow_unscannable:
                raise ScanBypassForbiddenError(
                    "only admin and root can skip or relax the antivirus scan"
                )
            data = data.model_copy(update={"allow_unscannable": False})
        data = data.with_defaults(actor.settings.uploads)
        storage_id, folder, name = split_file(data.path, new=True)
        self._check_access(actor, data.path, data.on_conflict)
        if data.callback_url:
            check_webhook(data.callback_url)
        if data.url:
            check_scheme(data.url)
        if not session_exists(TelegramSession.UPLOAD):
            raise SessionNotAuthorizedError(
                "the upload Telegram session is not logged in, use /api/telegram/upload"
            )
        encrypt = data.encrypt
        if encrypt:
            if data.send_as != "file":
                raise EncryptRequiresFileError(
                    "only files sent with send_as=file can be encrypted"
                )
            check_available()
        limit = (await root_settings(self._session)).uploads.max_file_size or NO_LIMIT
        if data.size is not None and data.size > limit:
            raise FileTooLargeError(
                f"file is {data.size} bytes, the server limit is {limit}", limit=limit
            )
        if data.size is not None:
            await self._runtime.disk.check(data.size * 2 if encrypt else data.size)
        await self._check_active()
        await self._storages.get_db(storage_id)
        readable = allowed(actor, storage_id, folder, Permission.READ)
        existing = await self._files.get_by_path(storage_id, folder, name)
        if existing and data.on_conflict == "error":
            suggestion = (
                {"suggested_name": await self._free_name(storage_id, folder, name)}
                if readable
                else {}
            )
            raise PathConflictError(
                f"{join_path(storage_id, folder, name)} already exists", **suggestion
            )
        if data.on_conflict == "keep_both" and await self._taken(
            storage_id, folder, name
        ):
            name, existing = await self._free_name(storage_id, folder, name), None
        path = join_path(storage_id, folder, name)
        priority = task_priority(actor, data.priority)
        source = TaskSource.URL if data.url else TaskSource.DEVICE
        queue = UploadQueue.DOWNLOAD if data.url else UploadQueue.PREPARE
        task = {
            "id": uuid7(),
            "batch_id": batch_id,
            "user_id": actor.user_id,
            "status": TaskStatus.QUEUED,
            "stage": TaskStage.DOWNLOADING if data.url else TaskStage.SCANNING,
            "step": queue.step,
            "priority": priority,
            "priority_level": priority.level,
            "source": source,
            "path": path,
            "bytes_done": 0,
            "bytes_total": data.size,
            "error": None,
            "warnings": [],
            "file_id": None,
            "waiting": {"reason": f"queue:{queue}"},
            "generation": 0,
            "params": {
                "source": source,
                "send_as": data.send_as,
                "on_conflict": data.on_conflict,
                "allow_unscannable": data.allow_unscannable,
                "skip_scan": data.skip_scan,
                "force_scan": data.force_scan,
                "encrypt": encrypt,
                "callback_url": data.callback_url,
                "url": data.url,
                "size": data.size,
                "limit": limit,
                "readable": readable,
                "file": str(temp_path(path)),
            },
        }
        if existing and data.on_conflict == "skip":
            task.update(
                status=TaskStatus.DONE,
                stage=TaskStage.DONE,
                step=None,
                file_id=existing.id if readable else None,
                waiting=None,
                warnings=[SKIPPED],
            )
            await self._store.create(task)
            return task, False
        if check_send:
            await self._check_send(actor)
        if not await self._store.lock_path(path, task["id"]):
            raise UploadInProgressError(f"{path} is already being uploaded")
        return task, True

    @staticmethod
    def _send_rules(actor: Actor) -> tuple:
        if actor.role == UserRole.ROOT or not settings.rate_limit.ENABLED:
            return ()
        return (
            ("telegram_send_minute", settings.rate_limit.TELEGRAM_SEND_MINUTE_USER),
            ("telegram_send_day", settings.rate_limit.TELEGRAM_SEND_DAY_USER),
        )

    async def _check_send(self, actor: Actor, files: int = 1) -> None:
        for scope, rule in self._send_rules(actor):
            count, retry_after = await self._runtime.rate_limits.hit(
                f"{scope}:user:{actor.user_id}", rule.limit, rule.window, False
            )
            if count + (files - 1 if scope == "telegram_send_day" else 0) > rule.limit:
                raise SendQuotaExceededError(
                    f"at most {rule.limit} uploads to Telegram per {rule.window} s",
                    retry_after=max(retry_after, 1),
                    limit=rule.limit,
                    window=rule.window,
                )

    async def _record_send(self, actor: Actor, files: int = 1) -> None:
        for scope, rule in self._send_rules(actor):
            try:
                for _ in range(files if scope == "telegram_send_day" else 1):
                    await self._runtime.rate_limits.hit(
                        f"{scope}:user:{actor.user_id}", rule.limit, rule.window
                    )
            except Exception:
                logger.exception("Telegram send quota not recorded: scope={}", scope)

    async def _take_disk_slot(self, task: dict) -> None:
        if not await self._store.take_disk_slot(task["id"]):
            raise TooManyTasksError(
                f"{settings.upload.MAX_FILES_ON_DISK} files are already on the "
                "server waiting for Telegram, try later",
                retry_after=30,
            )

    async def _drop_upload(self, task: dict) -> None:
        Path(task["params"]["file"]).unlink(missing_ok=True)
        await self._store.release(task["id"], task["path"])

    async def _queue_device(self, actor: Actor, task: dict) -> TaskServiceRead:
        try:
            await self._store.create(task)
            await start_task(self._runtime, task, UploadQueue.PREPARE, 0)
        except BaseException:
            await self._drop_upload(task)
            raise
        await self._record_send(actor)
        return await self._tasks.get(task["id"], actor)

    async def upload(
        self, actor: Actor, data: UploadServiceCreate, body: AsyncIterator[bytes]
    ) -> TaskServiceRead:
        if data.size is None:
            raise LengthRequiredError("Content-Length header is required")
        task, queued = await self._new_task(actor, data, None)
        if not queued:
            return await self._tasks.get(task["id"], actor)
        path = Path(task["params"]["file"])
        encrypt = task["params"]["encrypt"]
        reservation = None
        try:
            async with self._store.disk_lock():
                needed = data.size * 2 if encrypt else data.size
                await hold_quota(self._store, actor, task["id"], needed)
                reservation = await self._runtime.disk.reserve(task["id"], needed)
            await self._take_disk_slot(task)
            limit = min(data.size, task["params"]["limit"])
            received = await write_body(body, path, limit, reservation.update)
            if received != data.size:
                raise SizeMismatchError(
                    f"declared {data.size} bytes, received {received}"
                )
        except BaseException:
            if reservation:
                await reservation.release()
            await self._drop_upload(task)
            raise
        await reservation.release(data.size if encrypt else 0)
        return await self._queue_device(actor, task)

    @staticmethod
    def _session_read(session: dict) -> UploadSessionServiceRead:
        task = session["task"]
        return UploadSessionServiceRead(
            session_id=task["id"],
            user_id=task["user_id"],
            path=task["path"],
            size=task["bytes_total"],
            offset=session["offset"],
            chunk_size=settings.upload.CHUNK_SIZE,
            expires_at=datetime.fromtimestamp(session["expires_at"], UTC),
        )

    async def _save_session(
        self, task: dict, offset: int, started_at: float | None = None
    ) -> dict:
        now = time.time()
        started_at = started_at or now
        session = {
            "task": task,
            "offset": offset,
            "started_at": started_at,
            "expires_at": min(
                now + settings.upload.SESSION_IDLE_TTL,
                started_at + settings.upload.SESSION_TTL,
            ),
        }
        await self._store.save_session(session)
        return session

    async def create_session(
        self, actor: Actor, data: UploadServiceCreate
    ) -> UploadSessionServiceRead | TaskServiceRead:
        task, queued = await self._new_task(actor, data, None)
        if not queued:
            return await self._tasks.get(task["id"], actor)
        try:
            await self._take_disk_slot(task)
            Path(task["params"]["file"]).touch(mode=0o600)
            async with self._store.disk_lock():
                needed = task["bytes_total"] * (2 if task["params"]["encrypt"] else 1)
                await check_quota(self._store, actor, needed, True)
                await self._runtime.disk.check(needed)
                session = await self._save_session(task, 0)
        except BaseException:
            await self._drop_upload(task)
            raise
        return self._session_read(session)

    async def _get_session(self, actor: Actor, session_id: UUID) -> dict:
        session = await self._store.get_session(session_id)
        if (
            not session
            or session["task"]["user_id"] != str(actor.user_id)
            or session["expires_at"] < time.time()
        ):
            raise UploadSessionNotFoundError("upload session not found")
        return session

    async def get_session(
        self, actor: Actor, session_id: UUID
    ) -> UploadSessionServiceRead:
        return self._session_read(await self._get_session(actor, session_id))

    async def put_chunk(
        self,
        actor: Actor,
        session_id: UUID,
        offset: int,
        size: int | None,
        body: AsyncIterator[bytes],
    ) -> UploadSessionServiceRead | TaskServiceRead:
        await self._get_session(actor, session_id)
        if size is None:
            raise LengthRequiredError("Content-Length header is required")
        async with self._store.holding(f"upload:{session_id}") as held:
            if not held:
                raise UploadSessionBusyError(
                    "another chunk of this upload is still being received",
                    retry_after=5,
                )
            session = await self._get_session(actor, session_id)
            task = session["task"]
            try:
                self._check_access(actor, task["path"], task["params"]["on_conflict"])
            except ForbiddenError:
                await drop_session(self._store, session)
                raise
            if offset != session["offset"]:
                raise OffsetMismatchError(
                    f"the next chunk starts at {session['offset']}",
                    offset=session["offset"],
                )
            remaining = task["bytes_total"] - offset
            allowed = min(settings.upload.CHUNK_SIZE, remaining)
            if size > allowed:
                raise ChunkTooLargeError(
                    f"chunk is {size} bytes, at most {allowed} fit", limit=allowed
                )
            await self._runtime.disk.check(size, exclude=session_id)
            await append_body(body, Path(task["params"]["file"]), offset, size)
            if offset + size < task["bytes_total"]:
                return self._session_read(
                    await self._save_session(
                        task, offset + size, session.get("started_at")
                    )
                )
            factor = 2 if task["params"]["encrypt"] else 1
            await self._store.use_disk(
                session_id,
                actor.user_id,
                task["bytes_total"] * factor,
                settings.upload.LOCK_TTL,
            )
            if task["params"]["encrypt"]:
                await self._runtime.disk.park(session_id, task["bytes_total"])
            await self._store.drop_session(session_id, task["user_id"])
        return await self._queue_device(actor, task)

    async def _manages(self, actor: Actor, owner: UUID | str) -> bool:
        if str(owner) == str(actor.user_id):
            return True
        if not actor.is_admin:
            return False
        user = await self._users.get_by_id(UUID(str(owner)))
        return (
            user is None
            or user.role == UserRole.USER
            or (user.role == UserRole.ADMIN and actor.role == UserRole.ROOT)
        )

    async def _managed_session(self, actor: Actor, session_id: UUID) -> dict:
        session = await self._store.get_session(session_id)
        if (
            not session
            or session["expires_at"] < time.time()
            or not await self._manages(actor, session["task"]["user_id"])
        ):
            raise UploadSessionNotFoundError("upload session not found")
        return session

    async def list_sessions(
        self, actor: Actor, user_id: UUID | None
    ) -> list[UploadSessionServiceRead]:
        owner = user_id or actor.user_id
        if not await self._manages(actor, owner):
            raise UploadSessionNotFoundError("upload sessions of this user not found")
        return [
            self._session_read(session)
            for _, _, session in await self._store.user_sessions(owner)
        ]

    async def abort_session(self, actor: Actor, session_id: UUID) -> None:
        await self._managed_session(actor, session_id)
        async with self._store.holding(f"upload:{session_id}") as held:
            if not held:
                raise UploadSessionBusyError(
                    "a chunk of this upload is still being received", retry_after=5
                )
            session = await self._managed_session(actor, session_id)
            await drop_session(self._store, session)
        if session["task"]["user_id"] != str(actor.user_id):
            logger.info(
                "Upload session {} of user {} cancelled by {}",
                session_id,
                session["task"]["user_id"],
                actor.user_id,
            )

    async def _hold_url(self, actor: Actor, task: dict) -> None:
        size = task["params"].get("size")
        try:
            async with self._store.disk_lock():
                if size is None:
                    await check_quota(self._store, actor, 1, False)
                    return
                needed = size * 2 if task["params"]["encrypt"] else size
                await hold_quota(self._store, actor, task["id"], needed)
                await self._runtime.disk.hold(task["id"], needed)
        except BaseException:
            await self._store.release(task["id"], task["path"])
            raise

    async def upload_url(
        self, actor: Actor, data: UploadServiceCreate, batch_id: UUID | None = None
    ) -> TaskServiceRead:
        task, queued = await self._new_task(actor, data, batch_id)
        if queued:
            await self._hold_url(actor, task)
            await self._store.create(task)
            await start_task(self._runtime, task, UploadQueue.DOWNLOAD, 0)
            await self._record_send(actor)
        return await self._tasks.get(task["id"], actor)

    async def cancel(self, actor: Actor, task_id: UUID) -> TaskServiceRead:
        await self._tasks.get_raw(task_id, actor)
        result = await cancel_task(self._store, task_id, self._runtime.spawn)
        if result == "missing":
            raise TaskNotFoundError("task not found")
        if result == "finished":
            raise TaskFinishedError("task is already finished")
        return await self._tasks.get(task_id, actor)

    async def set_priority(
        self, actor: Actor, task_id: UUID, priority: str
    ) -> TaskServiceRead:
        await self._tasks.get_raw(task_id, actor)
        priority = task_priority(actor, priority)
        level = priority.level
        requeued = await self._store.requeue(task_id, priority, level)
        if not requeued:
            raise TaskNotQueuedError("task is not waiting in a queue")
        generation, queue = requeued
        async with self._runtime.handoff_lock:
            await self._store.join_queue(task_id, queue, level)
            await enqueue(
                UploadQueue(queue), level, task_id=str(task_id), generation=generation
            )
        return await self._tasks.get(task_id, actor)

    async def retry(self, actor: Actor, task_id: UUID) -> TaskServiceRead:
        task = await self._tasks.get_raw(task_id, actor)
        if task["params"]["source"] != TaskSource.URL:
            raise TaskNotRetryableError(
                "only uploads from links can be retried: upload the file again "
                "or build the archive again"
            )
        self._check_access(actor, task["path"], task["params"]["on_conflict"])
        if task["status"] not in (TaskStatus.FAILED, TaskStatus.CANCELLED):
            raise TaskNotRetryableError("only failed or cancelled tasks can be retried")
        await self._check_active()
        await self._check_send(actor)
        if not await self._store.lock_path(task["path"], task_id):
            raise UploadInProgressError(f"{task['path']} is already being uploaded")
        await self._hold_url(actor, task)
        generation = (task.get("generation") or 0) + 1
        await self._store.update(
            task_id,
            status=TaskStatus.QUEUED,
            stage=TaskStage.DOWNLOADING,
            step=UploadQueue.DOWNLOAD.step,
            waiting={"reason": f"queue:{UploadQueue.DOWNLOAD}"},
            generation=generation,
            bytes_done=0,
            bytes_total=task["params"].get("size"),
            error=None,
            warnings=[],
            file_id=None,
            cancel=False,
            claimed=None,
            prepared=None,
            sent=None,
            sending=None,
            stale=None,
            committed=False,
        )
        await start_task(self._runtime, task, UploadQueue.DOWNLOAD, generation)
        await self._record_send(actor)
        return await self._tasks.get(task_id, actor)

    async def create_batch(
        self, actor: Actor, items: list[UploadServiceCreate]
    ) -> BatchServiceRead:
        batch_id = uuid7()
        results = []
        for item in items:
            try:
                task = await self.upload_url(actor, item, batch_id)
                results.append(
                    BatchItemServiceRead(path=item.path, task=task, error=None)
                )
            except TCloudError as error:
                results.append(
                    BatchItemServiceRead(
                        path=item.path, task=None, error=error.to_dict()
                    )
                )
        return BatchServiceRead(batch_id=batch_id, items=results)
