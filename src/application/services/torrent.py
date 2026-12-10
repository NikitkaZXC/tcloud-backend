import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid7

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import (
    EmptySelectionError,
    FileTooLargeError,
    SessionNotAuthorizedError,
    TaskFinishedError,
    TaskNotFoundError,
    TooManyTorrentsError,
    TorrentNotReadyError,
    TorrentSelectionError,
)
from src.application.schemas import (
    Actor,
    BatchItemServiceRead,
    TorrentFileServiceRead,
    TorrentServiceRead,
    TorrentSettingsServiceRead,
    TorrentStartServiceCreate,
    TorrentStartServiceRead,
    UploadServiceCreate,
)
from src.application.services.access import require
from src.application.services.quota import (
    check_send,
    check_upload_volume,
    counts_volume,
    record_send,
    record_upload_volume,
    send_parts,
)
from src.application.services.storage import root_settings
from src.application.services.task import TaskService
from src.application.services.temp import cancel_task, temp_path, write_body
from src.application.services.torrent_job import choosing, read_torrent
from src.application.services.upload import (
    UploadService,
    hold_quota,
    start_task,
    task_priority,
)
from src.infrastructure.background import AppRuntime
from src.infrastructure.enums import (
    Permission,
    TaskPriority,
    TaskSource,
    TaskStage,
    TaskStatus,
    TaskStep,
    TelegramSession,
    UploadQueue,
    UserRole,
)
from src.infrastructure.integrations import session_exists
from src.infrastructure.integrations.torrent import parse_magnet
from src.utilities.errors import TCloudError
from src.utilities.parsers import split_folder


class TorrentService:
    def __init__(
        self,
        session: AsyncSession,
        runtime: AppRuntime,
        upload_service: UploadService,
        task_service: TaskService,
    ) -> None:
        self._session = session
        self._runtime = runtime
        self._store = runtime.store
        self._uploads = upload_service
        self._tasks = task_service

    async def _limits(self) -> TorrentSettingsServiceRead:
        return (await root_settings(self._session)).torrents

    async def _live(self, task_ids: list[str]) -> int:
        tasks = await self._store.get_many(task_ids, ("status", "source"))
        return sum(
            task.get("source") == TaskSource.TORRENT
            and task["status"] not in TaskStatus.finished()
            for task in tasks
        )

    async def _check_running(
        self, actor: Actor, limits: TorrentSettingsServiceRead
    ) -> None:
        mine = await self._live(await self._store.user_task_ids(actor.user_id))
        if (
            limits.max_per_user
            and actor.role != UserRole.ROOT
            and mine >= limits.max_per_user
        ):
            raise TooManyTorrentsError(
                f"you already have {mine} torrents in progress",
                limit=limits.max_per_user,
            )
        running = await self._live(await self._store.active_ids())
        if limits.max_active and running >= limits.max_active:
            raise TooManyTorrentsError(
                f"{running} torrents are already in progress, try later",
                limit=limits.max_active,
                retry_after=60,
            )

    @staticmethod
    def _new(actor: Actor, **fields) -> dict:
        return {
            "id": uuid7(),
            "batch_id": None,
            "user_id": actor.user_id,
            "priority": TaskPriority.NORMAL,
            "priority_level": TaskPriority.NORMAL.level,
            "source": TaskSource.TORRENT,
            "error": None,
            "warnings": [],
            "file_id": None,
            "generation": 0,
            "children": [],
            **fields,
        }

    @staticmethod
    def _check_session() -> None:
        if not session_exists(TelegramSession.UPLOAD):
            raise SessionNotAuthorizedError(
                "the upload Telegram session is not logged in, use /api/telegram/upload"
            )

    async def add_file(
        self, actor: Actor, body: AsyncIterator[bytes]
    ) -> TorrentServiceRead:
        self._check_session()
        limits = await self._limits()
        path = temp_path("upload.torrent")
        try:
            await write_body(body, path, limits.file_max_kb * 1024)
            meta = await asyncio.to_thread(read_torrent, path, limits)
            fields = choosing(meta, limits)
            async with self._store.disk_lock():
                await self._check_running(actor, limits)
                task = self._new(
                    actor,
                    **fields,
                    params={"source": TaskSource.TORRENT, "file": str(path)},
                )
                await self._store.create(task)
                await self._store.activate(task["id"])
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        logger.info("Torrent {} added from a file: {}", task["id"], meta.name)
        return await self.get(actor, task["id"])

    async def add_magnet(self, actor: Actor, magnet: str) -> TorrentServiceRead:
        self._check_session()
        parsed = parse_magnet(magnet)
        limits = await self._limits()
        queue = UploadQueue.DOWNLOAD
        async with self._store.disk_lock():
            await self._check_running(actor, limits)
            task = self._new(
                actor,
                status=TaskStatus.QUEUED,
                stage=TaskStage.DOWNLOADING,
                step=queue.step,
                path=parsed.name or parsed.info_hash,
                bytes_done=0,
                bytes_total=None,
                waiting={"reason": f"queue:{queue}"},
                torrent={"name": parsed.name, "info_hash": parsed.info_hash},
                params={
                    "source": TaskSource.TORRENT,
                    "magnet": parsed.uri,
                    "info_hash": parsed.info_hash,
                    "file": None,
                },
            )
            await self._store.create(task)
        await start_task(self._runtime, task, queue, 0)
        logger.info("Torrent {} added from a magnet link", task["id"])
        return await self.get(actor, task["id"])

    async def _own(self, actor: Actor, task_id: UUID) -> dict:
        task = await self._store.get(task_id)
        if (
            not task
            or task.get("source") != TaskSource.TORRENT
            or task.get("user_id") != str(actor.user_id)
        ):
            raise TaskNotFoundError("task not found")
        return task

    async def get(self, actor: Actor, task_id: UUID) -> TorrentServiceRead:
        task = await self._own(actor, task_id)
        files = task.get("torrent_files")
        return TorrentServiceRead(
            task=await self._tasks.get(task_id, actor),
            files=(
                None
                if files is None
                else [
                    TorrentFileServiceRead(**item) for item in files if not item["pad"]
                ]
            ),
        )

    @staticmethod
    def _choose(task: dict, wanted: list[int] | None) -> list[dict]:
        files = {
            item["index"]: item for item in task["torrent_files"] if not item["pad"]
        }
        if wanted is None:
            return [item for item in files.values() if not item["skipped"]]
        chosen = []
        for index in dict.fromkeys(wanted):
            item = files.get(index)
            if not item or item["skipped"]:
                raise TorrentSelectionError(
                    f"file {index} is not in the torrent or cannot be stored",
                    index=index,
                )
            chosen.append(item)
        return chosen

    async def _child(
        self, actor: Actor, task: dict, item: dict, data: UploadServiceCreate
    ) -> tuple[dict, bool]:
        child, queued = await self._uploads._new_task(
            actor, data, task["id"], check_send=False
        )
        if queued:
            child.update(
                source=TaskSource.TORRENT,
                step=None,
                stage=TaskStage.DOWNLOADING,
                waiting={"reason": "torrent"},
            )
            child["params"].update(
                source=TaskSource.TORRENT, torrent=str(task["id"]), index=item["index"]
            )
            await self._store.create(child)
            await self._store.activate(child["id"])
        return child, queued

    async def start(
        self, actor: Actor, task_id: UUID, data: TorrentStartServiceCreate
    ) -> TorrentStartServiceRead:
        async with self._store.holding(f"torrent:{task_id}") as held:
            if not held:
                raise TorrentNotReadyError("files of this torrent are being chosen")
            return await self._start(actor, task_id, data)

    async def _start(
        self, actor: Actor, task_id: UUID, data: TorrentStartServiceCreate
    ) -> TorrentStartServiceRead:
        task = await self._own(actor, task_id)
        if (task.get("waiting") or {}).get("reason") != "torrent_files":
            raise TorrentNotReadyError("torrent does not wait for a choice of files")
        storage_id, folder = split_folder(data.path, new=True)
        require(actor, storage_id, folder, Permission.UPLOAD)
        chosen = self._choose(task, data.files)
        if not chosen:
            raise EmptySelectionError("choose at least one file")
        limits = await self._limits()
        size = sum(item["size"] for item in chosen)
        limit = limits.max_size_mb * 1024 * 1024
        if limit and size > limit:
            raise FileTooLargeError(
                f"chosen files take {size} bytes, the torrent limit is {limit}",
                limit=limit,
            )
        base = UploadServiceCreate(
            path=data.path, **data.model_dump(exclude={"path", "files"})
        )
        encrypt = base.with_defaults(actor.settings.uploads).encrypt
        await self._runtime.disk.check(size * (2 if encrypt else 1))
        parts = sum(send_parts(item["size"], encrypt) for item in chosen)
        await check_send(self._runtime.rate_limits, actor, parts=parts, minute_parts=1)
        await check_upload_volume(
            self._runtime.rate_limits, self._runtime.guard, actor, size
        )
        items, children, queued_size, largest, queued_parts = [], [], 0, 0, 0
        try:
            for item in chosen:
                path = f"{data.path.rstrip('/')}/{item['path']}"
                try:
                    child, queued = await self._child(
                        actor,
                        task,
                        item,
                        base.model_copy(update={"path": path, "size": item["size"]}),
                    )
                except TCloudError as error:
                    items.append((path, None, error.to_dict()))
                    continue
                items.append((path, child["id"], None))
                if queued:
                    children.append([item["index"], str(child["id"])])
                    queued_size += item["size"]
                    largest = max(largest, item["size"])
                    queued_parts += child["params"]["quota_parts"]
            if children:
                await self._launch(
                    actor, task, data, children, queued_size, largest, queued_parts
                )
            else:
                await self._store.update(
                    task_id,
                    status=TaskStatus.DONE,
                    stage=TaskStage.DONE,
                    step=None,
                    waiting=None,
                    path=data.path,
                    bytes_done=0,
                    bytes_total=0,
                )
                await self._store.release(task_id, task["path"])
                Path(task["params"]["file"]).unlink(missing_ok=True)
        except BaseException:
            for _, child_id in children:
                await cancel_task(self._store, child_id, None)
            raise
        views = {
            str(view.id): view
            for view in (
                await self._tasks.get_many(
                    actor, [child_id for _, child_id, _ in items if child_id]
                )
            ).items
        }
        return TorrentStartServiceRead(
            task=await self._tasks.get(task_id, actor),
            items=[
                BatchItemServiceRead(
                    path=path, task=views.get(str(child_id)), error=error
                )
                for path, child_id, error in items
            ],
        )

    async def _launch(
        self,
        actor: Actor,
        task: dict,
        data: TorrentStartServiceCreate,
        children: list,
        size: int,
        largest: int,
        parts: int,
    ) -> None:
        encrypt = (await self._store.get(children[0][1]))["params"]["encrypt"]
        needed = size * (2 if encrypt else 1) + largest
        async with self._store.disk_lock():
            await hold_quota(self._store, actor, task["id"], needed)
            try:
                await self._runtime.disk.hold(task["id"], needed)
            except BaseException:
                await self._store.deactivate(task["id"])
                await self._store.activate(task["id"])
                raise
        priority = task_priority(
            actor, data.priority or actor.settings.uploads.priority
        )
        generation = (task.get("generation") or 0) + 1
        queue = UploadQueue.DOWNLOAD
        await self._store.update(
            task["id"],
            children=children,
            generation=generation,
            claimed=None,
            step=queue.step,
            waiting={"reason": f"queue:{queue}"},
            path=data.path,
            bytes_done=0,
            bytes_total=size,
            priority=priority,
            priority_level=priority.level,
            params={
                **task["params"],
                "selected": [index for index, _ in children],
                "needed": needed,
            },
        )
        current = await self._store.get(task["id"], ("status",))
        if not current or current["status"] in TaskStatus.finished():
            raise TaskFinishedError("torrent was cancelled")
        await start_task(
            self._runtime,
            {**task, "priority_level": priority.level, "path": data.path},
            queue,
            generation,
        )
        await record_send(self._runtime.rate_limits, actor, parts=parts, minute_parts=1)
        if counts_volume(actor):
            await record_upload_volume(self._runtime.rate_limits, actor.user_id, size)
        logger.info(
            "Torrent {} started: {} files, {} bytes", task["id"], len(children), size
        )
