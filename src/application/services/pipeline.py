import asyncio
import base64
import hashlib
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid7

from loguru import logger

from src.application.exception import PathConflictError, TaskCancelledError
from src.application.schemas import SKIPPED, caption_token, task_warning
from src.application.services.access import require_upload, visible
from src.application.services.archive import build_archive
from src.application.services.file import layout
from src.application.services.quota import (
    record_send,
    record_upload_volume,
    take_send,
)
from src.application.services.send_queue import parked_waiting
from src.application.services.storage import root_settings
from src.application.services.temp import remove_task_files, temp_path
from src.application.services.torrent_job import TorrentJob
from src.application.services.user_auth import current_actor
from src.application.services.webhook import notify
from src.config import settings
from src.infrastructure.background import QueueUnavailableError, WorkerRuntime, enqueue
from src.infrastructure.cache import CLAIM_BUSY, TaskStore
from src.infrastructure.database.models import FileDB, FilePartDB
from src.infrastructure.database.repositories import (
    FileRepository,
    FolderRepository,
    ShareRepository,
    StorageRepository,
)
from src.infrastructure.enums import (
    MediaKind,
    TaskSource,
    TaskStage,
    TaskStatus,
    TaskStep,
    UploadQueue,
)
from src.infrastructure.integrations import (
    Action,
    Origin,
    ScannerUnavailableError,
    SentFile,
    TelegramFloodWaitError,
    TelegramPausedError,
    TelegramRestrictedError,
    TelegramUnauthorizedError,
    TelegramUnavailableError,
    UnscannableFileError,
    background,
    origin,
    probing,
)
from src.infrastructure.integrations.web import download
from src.infrastructure.limits import file_limit
from src.infrastructure.media import (
    Media,
    photo_fits,
    preview,
    probe,
    thumbnail,
    to_jpeg,
)
from src.infrastructure.security import cipher_size, encrypt_file, part_spans, seal
from src.utilities.errors import TCloudError
from src.utilities.parsers import split_file

TELEGRAM_PHOTO_SUFFIXES = {"image/jpeg": ".jpg", "image/png": ".png"}
DISK_SLOT_POLL = 1.0
CANCEL_POLL = 1.0
PROBE_POLL = 5.0
BROKER_WAIT = 600.0
BROKER_RETRY = 5.0
PROGRESS_FIELDS = ("cancel", "params")
LINK_CHECK = 5.0
USAGE_INTERVAL = 1.0
PREVIEW_KINDS = {MediaKind.PHOTO, MediaKind.ANIMATION, MediaKind.VIDEO}


def describe(error: BaseException) -> dict:
    if isinstance(error, TCloudError):
        return error.to_dict()
    if isinstance(error, asyncio.CancelledError):
        return {"code": "interrupted", "message": "task was interrupted"}
    return {"code": "internal", "message": "internal error"}


def sent_ids(recorded: dict) -> list[int]:
    return [
        item["message_id"] for item in recorded.get("parts") or [recorded["message"]]
    ]


def sent_warnings(prepared: dict, parts: int) -> list[dict]:
    if parts == 1 or prepared["as_file"]:
        return prepared["warnings"]
    return [
        *prepared["warnings"],
        task_warning(
            "too_big_sent_as_file",
            "file is bigger than one Telegram message, sent as a file in parts",
            parts=parts,
        ),
    ]


def sha256_of(path: Path, progress: Callable[[int], None]) -> str:
    digest = hashlib.sha256()
    done = 0
    with open(path, "rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
            done += len(chunk)
            progress(done)
    return digest.hexdigest()


async def restricted_since(guard, restriction: dict) -> bool:
    current = await guard.restriction()
    return bool(current) and current.get("probe_at") == restriction.get("probe_at")


def task_origin(task: dict) -> Origin:
    return {TaskSource.ARCHIVE: Origin.ARCHIVE, TaskSource.TORRENT: Origin.TORRENT}.get(
        task["params"].get("source"), Origin.UPLOAD
    )


class UploadPipeline:
    def __init__(self, runtime: WorkerRuntime) -> None:
        self._runtime = runtime
        self._progress_at: dict[str, float] = {}
        self._progress_save: dict[str, asyncio.Task] = {}
        self._cancelled: set[str] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def _store(self) -> TaskStore:
        return self._runtime.store

    async def run(
        self, queue: UploadQueue, task_id: UUID, generation: int, redelivered: bool
    ) -> None:
        claimed = await self._store.claim(task_id, queue, generation, redelivered)
        if claimed == CLAIM_BUSY:
            logger.info("Task {} redelivered to {} while still running", task_id, queue)
        while claimed == CLAIM_BUSY:
            await asyncio.sleep(settings.upload.HEARTBEAT_INTERVAL)
            claimed = await self._store.claim(
                task_id, queue, generation, redelivered, waited=True
            )
        if not claimed:
            logger.info("Task {} skipped in {}: stale or cancelled", task_id, queue)
            return
        self._loop = asyncio.get_running_loop()
        task = await self._store.get(task_id)
        step = {
            UploadQueue.DOWNLOAD: self._download,
            UploadQueue.PREPARE: self._prepare,
            UploadQueue.TELEGRAM: self._send,
            UploadQueue.ARCHIVE: self._archive,
        }[queue]
        beat = self._runtime.spawn(self._beat(task_id, task["path"]))
        watch = self._runtime.spawn(self._watch(task["id"]))
        kind = {UploadQueue.TELEGRAM: "write", UploadQueue.ARCHIVE: "read"}.get(queue)
        activity = (
            self._store.active(task["path"].split("/")[1], kind)
            if kind
            else nullcontext()
        )
        driven = (
            background()
            if task["params"].get("source") == TaskSource.TORRENT
            else nullcontext()
        )
        try:
            with driven, origin(task_origin(task)):
                async with activity:
                    await step(task)
        except BaseException as error:
            if isinstance(error, TelegramUnauthorizedError):
                await self._runtime.forget_telegram()
            await self.fail(task, error)
            if isinstance(error, asyncio.CancelledError):
                raise
        finally:
            beat.cancel()
            watch.cancel()

    async def _beat(self, task_id: UUID, path: str) -> None:
        while True:
            try:
                await self._store.touch(task_id)
                await self._store.renew(task_id, path)
            except Exception as error:
                logger.warning("Task {}: heartbeat failed: {!r}", task_id, error)
            await asyncio.sleep(settings.upload.HEARTBEAT_INTERVAL)

    async def _watch(self, task_id: str) -> None:
        while True:
            try:
                if await self._store.cancel_requested(task_id):
                    break
            except Exception as error:
                logger.warning("Task {}: cancel check failed: {!r}", task_id, error)
            await asyncio.sleep(CANCEL_POLL)
        self._cancelled.add(task_id)

    def _check_cancel(self, task_id: str) -> None:
        if task_id in self._cancelled:
            raise TaskCancelledError("task was cancelled")

    async def _checkpoint(self, task: dict) -> None:
        current = await self._store.get(task["id"]) or {}
        if current.get("cancel"):
            raise TaskCancelledError("task was cancelled")

    async def _handoff(
        self, task: dict, queue: UploadQueue, stage: TaskStage, total: int | None
    ) -> None:
        await self._checkpoint(task)
        if queue == UploadQueue.TELEGRAM and await self._park(task, stage, total):
            return
        waiting = {"reason": f"queue:{queue}"}
        await self.stage(task, stage, total, waiting=waiting, step=queue.step)
        deadline = time.monotonic() + BROKER_WAIT
        while True:
            current = await self._store.get(task["id"])
            try:
                async with self._runtime.handoff_lock:
                    await self._store.join_queue(
                        task["id"], queue, current["priority_level"]
                    )
                    await enqueue(
                        queue,
                        current["priority_level"],
                        task_id=str(task["id"]),
                        generation=current.get("generation") or 0,
                    )
                return
            except QueueUnavailableError:
                if time.monotonic() > deadline:
                    raise
                logger.warning(
                    "Task {}: broker unavailable, handoff to {} retried in {:.0f} s",
                    task["id"],
                    queue,
                    BROKER_RETRY,
                )
                await self._wait(task, "broker", BROKER_RETRY)
                await self._store.update(task["id"], waiting=waiting)

    async def _park(self, task: dict, stage: TaskStage, total: int | None) -> bool:
        params = task["params"]
        if not params.get("send_quota"):
            return False
        user_id = task["user_id"]
        behind = bool(await self._store.send_parked(user_id))
        wait = await take_send(
            self._runtime.rate_limits,
            user_id,
            params.get("quota_parts", 1),
            record=not behind,
        )
        if not behind and not wait:
            return False
        await self._store.update(task["id"], status=TaskStatus.QUEUED)
        await self.stage(
            task,
            stage,
            total,
            waiting=parked_waiting(wait),
            step=UploadQueue.TELEGRAM.step,
        )
        await self._store.park_send(task["id"], user_id)
        logger.info("Task {} waits for the send quota of {}", task["id"], user_id)
        return True

    async def _download(self, task: dict) -> None:
        params = task["params"]
        if params.get("source") == TaskSource.TORRENT:
            await TorrentJob(self).run(task)
            return
        await self.stage(
            task, TaskStage.DOWNLOADING, params.get("size"), step=TaskStep.DOWNLOADING
        )
        await self._disk_slot(task)
        factor = 2 if params.get("encrypt") else 1
        reservation = await self._runtime.disk.reserve(
            task["id"], (params.get("size") or 0) * factor
        )
        usage = {"at": 0.0, "save": None}

        def progress(done: int, total: int | None) -> None:
            reservation.update(done, (total or 0) * factor)
            self.progress(task["id"], done, total)
            now = time.monotonic()
            if params.get("size") is not None or now - usage["at"] < USAGE_INTERVAL:
                return
            if usage["save"] and not usage["save"].done():
                return
            usage["at"] = now
            usage["save"] = self._runtime.spawn(
                self._store.use_disk(
                    task["id"],
                    task.get("user_id"),
                    max(done, total or 0) * factor,
                    settings.upload.LOCK_TTL,
                )
            )

        try:
            await download(
                params["url"],
                Path(params["file"]),
                params["limit"],
                progress,
                params.get("size"),
            )
        except BaseException:
            await asyncio.gather(*filter(None, [usage["save"]]), return_exceptions=True)
            await reservation.release()
            raise
        await asyncio.gather(*filter(None, [usage["save"]]), return_exceptions=True)
        size = Path(params["file"]).stat().st_size
        if params.get("volume") and params.get("size") is None:
            await record_upload_volume(
                self._runtime.rate_limits, task.get("user_id"), size
            )
        await self._store.use_disk(
            task["id"], task.get("user_id"), size * factor, settings.upload.LOCK_TTL
        )
        await reservation.release(size if params.get("encrypt") else 0)
        await self._handoff(task, UploadQueue.PREPARE, TaskStage.SCANNING, None)

    async def _disk_slot(self, task: dict) -> None:
        if await self._store.take_disk_slot(task["id"]):
            return
        await self._store.update(task["id"], waiting={"reason": "disk_slots"})
        self.hook(task)
        while not await self._store.take_disk_slot(task["id"]):
            await self._checkpoint(task)
            await asyncio.sleep(DISK_SLOT_POLL)
        await self._store.update(task["id"], waiting=None)

    async def _prepare(self, task: dict) -> None:
        prepared = task.get("prepared") or {}
        encrypted = (
            prepared.get("encryption_header") and Path(prepared["send_path"]).exists()
        )
        if not encrypted:
            source = Path(task["params"]["file"])
            await self.stage(
                task,
                TaskStage.SCANNING,
                source.stat().st_size,
                step=TaskStep.ANALYZING,
            )
            prepared = await self._scan(task, source)
            if task["params"].get("encrypt"):
                prepared = await self._encrypt(task, prepared)
            await self._store.update(task["id"], prepared=prepared)
        await self._handoff(
            task,
            UploadQueue.TELEGRAM,
            TaskStage.UPLOADING_TG,
            Path(prepared["send_path"]).stat().st_size,
        )
        if task["params"].get("encrypt"):
            Path(task["params"]["file"]).unlink(missing_ok=True)

    async def _encrypt(self, task: dict, prepared: dict) -> dict:
        source = Path(prepared["send_path"])
        plain_size = source.stat().st_size
        target = temp_path("file.bin")
        prepared = {**prepared, "send_path": str(target), "plain_size": plain_size}
        await self._store.update(task["id"], prepared=prepared)
        await self.step(task, TaskStep.ENCRYPTING, plain_size)
        reservation = await self._runtime.disk.reserve(
            task["id"], cipher_size(plain_size)
        )

        def progress(done: int) -> None:
            reservation.update(done)
            self.progress(task["id"], done, plain_size)

        try:
            header = await asyncio.to_thread(encrypt_file, source, target, progress)
        finally:
            await reservation.release()
        return {
            **prepared,
            "encryption_header": base64.b64encode(header).decode(),
            "thumbnail": await self._preview(task, prepared, source, header),
        }

    async def _preview(
        self, task: dict, prepared: dict, source: Path, header: bytes
    ) -> str | None:
        kind = prepared["media"]["kind"]
        if kind == MediaKind.VIDEO:
            source = prepared["thumb"] and Path(prepared["thumb"])
        if kind not in PREVIEW_KINDS or not source:
            return None
        async with self._runtime.session_factory() as session:
            if not (await root_settings(session)).uploads.previews:
                return None
        await self.step(task, TaskStep.PREVIEWING)
        try:
            data = await asyncio.to_thread(preview, source)
        except Exception as error:
            logger.warning("Task {}: no preview: {!r}", task["id"], error)
            return None
        return base64.b64encode(seal(header, data)).decode()

    async def _retry(
        self,
        task: dict,
        call: Callable[[], Awaitable],
        retryable: type[BaseException],
    ):
        for attempt in range(settings.upload.RETRIES + 1):
            try:
                return await call()
            except retryable as error:
                if attempt == settings.upload.RETRIES:
                    raise
                delay = settings.upload.RETRY_DELAY * 2**attempt
                logger.warning(
                    "Task {}: {!r}, retry {} in {:.1f} s",
                    task["id"],
                    error,
                    attempt + 1,
                    delay,
                )
                await self._wait(task, "retry", delay)

    async def _wait(
        self,
        task: dict,
        reason: str,
        seconds: float,
        still: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        await self._store.update(
            task["id"], waiting={"reason": reason, "until": time.time() + seconds}
        )
        self.hook(task)
        deadline = time.monotonic() + seconds
        checked = time.monotonic()
        try:
            while (left := deadline - time.monotonic()) > 0:
                self._check_cancel(task["id"])
                if still and time.monotonic() - checked >= PROBE_POLL:
                    checked = time.monotonic()
                    if not await still():
                        return
                await asyncio.sleep(min(left, CANCEL_POLL))
        finally:
            await self._store.update(task["id"], waiting=None)

    async def _scan_skipped(self, task: dict) -> str | None:
        if task["params"].get("force_scan"):
            return None
        if task["params"].get("skip_scan"):
            return "requested"
        async with self._runtime.session_factory() as session:
            if not (await root_settings(session)).uploads.antivirus:
                return "disabled"
        return None

    async def _scan(self, task: dict, path: Path) -> dict:
        _, _, name = split_file(task["path"])
        size = path.stat().st_size
        media = await asyncio.to_thread(probe, path, name)
        self._check_cancel(task["id"])
        sha256 = await asyncio.to_thread(
            sha256_of, path, lambda done: self.progress(task["id"], done, size)
        )
        await self.step(task, TaskStep.SCANNING, size)
        warnings: list[dict] = []
        limit = settings.antivirus.MAX_FILE_SIZE
        skipped = await self._scan_skipped(task)
        try:
            if skipped:
                warnings.append(
                    task_warning(
                        "scan_skipped",
                        "not scanned by the antivirus",
                        reason=skipped,
                    )
                )
            elif size > limit:
                warnings.append(
                    task_warning(
                        "too_big_to_scan",
                        f"file is bigger than the antivirus limit ({limit} bytes), not scanned",
                        limit=limit,
                    )
                )
            else:
                await self._retry(
                    task,
                    lambda: self._runtime.scanner.scan(
                        path, lambda done: self.progress(task["id"], done, size)
                    ),
                    ScannerUnavailableError,
                )
        except UnscannableFileError as error:
            if not task["params"].get("allow_unscannable"):
                raise
            warnings.append(
                task_warning(
                    "unscannable_accepted",
                    f"{error.message}, accepted by allow_unscannable",
                    **error.extra,
                )
            )
        as_file = task["params"]["send_as"] == "file"
        if media.kind == MediaKind.DOCUMENT and not as_file:
            as_file = True
            warnings.append(
                task_warning(
                    "not_media_sent_as_file", "file is not media, sent as file"
                )
            )
        prepared = {"send_path": str(path), "thumb": None}
        if not as_file and media.kind == MediaKind.PHOTO:
            if not photo_fits(media, path.stat().st_size):
                as_file = True
                warnings.append(
                    task_warning(
                        "photo_too_big_sent_as_file",
                        "photo does not fit Telegram photo limits (10 MB, sides), sent as file",
                    )
                )
            elif media.mime not in TELEGRAM_PHOTO_SUFFIXES:
                await self.step(task, TaskStep.CONVERTING)
                send_path = temp_path("photo.jpg")
                prepared["send_path"] = str(send_path)
                await self._store.update(task["id"], prepared=prepared)
                await asyncio.to_thread(to_jpeg, path, send_path)
            elif path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                send_path = temp_path(f"photo{TELEGRAM_PHOTO_SUFFIXES[media.mime]}")
                prepared["send_path"] = str(send_path)
                await self._store.update(task["id"], prepared=prepared)
                await asyncio.to_thread(os.link, path, send_path)
        if not as_file and media.kind == MediaKind.VIDEO and media.mime != "video/mp4":
            warnings.append(
                task_warning(
                    "video_may_show_as_file",
                    f"{media.mime} may be shown as a file instead of a player in Telegram",
                    mime=media.mime,
                )
            )
        if media.kind == MediaKind.VIDEO:
            await self.step(task, TaskStep.CONVERTING)
            thumb = temp_path("thumb.jpg")
            prepared["thumb"] = str(thumb)
            await self._store.update(task["id"], prepared=prepared)
            if not await asyncio.to_thread(thumbnail, path, thumb, media.duration):
                prepared["thumb"] = None
        return {
            **prepared,
            "media": asdict(media),
            "sha256": sha256,
            "as_file": as_file,
            "warnings": warnings,
        }

    async def _location(
        self, storage_id: UUID, folder: str, name: str
    ) -> tuple[FileDB | None, int, list[int]]:
        async with self._runtime.session_factory() as session:
            storage = await StorageRepository(session).get_by_id(storage_id)
            files = FileRepository(session)
            existing = await files.get_by_path(storage_id, folder, name)
            parts = await files.get_parts([existing.id]) if existing else {}
        messages = (
            [
                message_id
                for message_id, _, _ in layout(existing, parts.get(existing.id, []))
            ]
            if existing
            else []
        )
        return existing, storage.tg_chat_id, messages

    async def _spans(self, telegram, path: Path, encrypted: bool) -> list:
        size = path.stat().st_size
        if size <= file_limit(False):
            return [(0, size)]
        premium = await self._store.cached("account", "premium")
        if premium is None:
            premium = await telegram.is_premium()
            await self._store.keep(premium, "account", "premium")
        return part_spans(size, file_limit(premium), encrypted)

    async def _send_to_telegram(self, task: dict, **kwargs):
        telegram = await self._runtime.telegram()
        guard = self._runtime.guard
        while True:
            pause = await guard.paused(Action.SEND)
            if pause > 0:
                await self._wait(task, "flood_wait", pause)
                continue
            restriction = await guard.restriction()
            probe = False
            if restriction:
                left = restriction["probe_at"] - time.time()
                if left > 0 or not await guard.take_probe():
                    await self._wait(
                        task,
                        "telegram_restricted",
                        left if left > 0 else PROBE_POLL,
                        lambda: restricted_since(guard, restriction),
                    )
                    continue
                probe = True
                logger.warning("Task {}: probing the Telegram restriction", task["id"])
            try:
                with probing() if probe else nullcontext():
                    sent = await self._retry(
                        task, lambda: telegram.send(**kwargs), TelegramUnavailableError
                    )
                if probe:
                    await guard.recovered()
                return sent
            except TelegramRestrictedError:
                logger.warning("Task {}: Telegram account restricted", task["id"])
            except TelegramFloodWaitError as error:
                if not await guard.paused(Action.SEND):
                    await guard.flood(Action.SEND, error.seconds, error.kind)
                logger.warning(
                    "Telegram flood wait {} s: all uploads paused", error.seconds
                )
            except TelegramPausedError as error:
                await self._wait(
                    task, "telegram_paused", error.extra.get("retry_after") or 60
                )
            finally:
                if probe:
                    await guard.drop_probe()

    async def _send(self, task: dict) -> None:
        await self.step(task, TaskStep.SENDING, task.get("bytes_total"))
        prepared = task["prepared"]
        on_conflict = task["params"]["on_conflict"]
        async with self._runtime.session_factory() as session:
            actor = await current_actor(session, UUID(task["user_id"]))
        require_upload(actor, task["path"], on_conflict)
        storage_id, folder, name = split_file(task["path"])
        existing, chat_id, old_messages = await self._location(storage_id, folder, name)
        telegram = await self._runtime.telegram()
        recorded = task.get("sent")
        sending = task.get("sending")
        planned = (
            UUID((recorded or sending)["file_id"]) if recorded or sending else None
        )
        header = prepared.get("encryption_header")
        path = Path(prepared["send_path"])
        if recorded:
            spans = recorded.get("spans") or [(0, recorded["message"]["size"])]
        elif sending:
            spans = sending["spans"]
        else:
            spans = await self._spans(telegram, path, bool(header))
            extra = len(spans) - task["params"].get("quota_parts", 1)
            if extra > 0:
                await record_send(
                    self._runtime.rate_limits,
                    actor,
                    task["params"].get("force_scan", False),
                    extra,
                )
        parted = len(spans) > 1
        as_file = prepared["as_file"] or parted
        warnings = sent_warnings(prepared, len(spans))
        if recorded and await self._saved(recorded):
            await self._drop_stale(task, telegram, chat_id, task.get("stale"))
            await self.finish(task, planned, warnings)
            return
        if existing and existing.id != planned:
            if on_conflict in ("error", "keep_both"):
                raise PathConflictError(f"{name} already exists")
            if on_conflict == "skip":
                await self._discard(telegram, recorded, sending)
                readable = task["params"].get("readable", True)
                await self.finish(task, existing.id if readable else None, [SKIPPED])
                return
        file_id = planned or (existing.id if existing else uuid7())
        media = Media(**prepared["media"])
        messages = (
            [
                SentFile(**item)
                for item in recorded.get("parts") or [recorded["message"]]
            ]
            if recorded
            else []
        )
        names = [
            (
                (f"{file_id}.part{index}.bin" if header else f"{name}.part{index}")
                if parted
                else (f"{file_id}.bin" if header else name)
            )
            for index in range(len(spans))
        ]
        resumed = bool(recorded or sending)
        if not sending:
            after = (
                max(sent_ids(recorded))
                if recorded
                else await telegram.last_message_id(chat_id)
            )
            sending = {
                "file_id": file_id,
                "chat_id": chat_id,
                "after": after,
                "spans": spans,
            }
            await self._store.update(task["id"], sending=sending)
        if resumed:
            messages = await self._adopt(
                task, telegram, sending, file_id, messages, spans, names
            )
        total = sum(size for _, size in spans)
        while len(messages) < len(spans):
            index = len(messages)
            offset, size = spans[index]
            part_name = names[index]
            await self._checkpoint(task)
            messages.append(
                await self._send_to_telegram(
                    task,
                    chat_id=chat_id,
                    path=path,
                    name=part_name,
                    caption=caption_token(file_id),
                    media=media,
                    as_file=as_file,
                    thumb=(
                        Path(prepared["thumb"])
                        if prepared["thumb"] and not header and not index
                        else None
                    ),
                    progress=lambda done, _, offset=offset: self.progress(
                        task["id"], offset + done, total
                    ),
                    span=(offset, size) if parted else None,
                )
            )
            await self._record(task, file_id, chat_id, messages, spans)
            await self._checkpoint(task)
        sent = messages[0]
        await self.step(task, TaskStep.FINISHING)
        compressed = media.kind == MediaKind.PHOTO and not as_file
        values = dict(
            folder_path=folder,
            name=name,
            trash_id=None,
            size=(
                prepared["plain_size"]
                if header
                else sum(item.size for item in messages)
            ),
            mime=(sent.mime or "image/jpeg") if compressed else media.mime,
            kind=media.kind,
            sent_as="file" if as_file else "media",
            width=sent.width or media.width,
            height=sent.height or media.height,
            duration=media.duration,
            sha256=prepared["sha256"],
            tg_message_id=sent.message_id,
            encryption_header=base64.b64decode(header) if header else None,
            thumbnail=(
                base64.b64decode(prepared["thumbnail"])
                if prepared.get("thumbnail")
                else None
            ),
        )
        parts = [
            FilePartDB(
                file_id=file_id,
                index=index,
                tg_message_id=item.message_id,
                offset=offset,
                size=size,
            )
            for index, (item, (offset, size)) in enumerate(zip(messages, spans))
            if parted
        ]
        replaced = existing and existing.id == file_id
        sent_now = {item.message_id for item in messages}
        stale = [item for item in old_messages if replaced and item not in sent_now]
        if stale:
            await self._store.update(task["id"], stale=stale)
        async with self._runtime.session_factory() as session:
            await FolderRepository(session).ensure(storage_id, folder)
            files = FileRepository(session)
            if not replaced or not await files.update(file_id, values):
                await files.create(FileDB(id=file_id, storage_id=storage_id, **values))
            if parts or replaced:
                await files.set_parts(file_id, parts)
            await session.commit()
        await self._store.update(
            task["id"], committed=True, prepared={**prepared, "thumbnail": None}
        )
        await self._drop_stale(task, telegram, chat_id, stale)
        await self.finish(task, file_id, warnings)

    async def _drop_stale(
        self, task: dict, telegram, chat_id: int, stale: list[int] | None
    ) -> None:
        if not stale:
            return
        try:
            await telegram.delete(chat_id, stale)
        except TCloudError as error:
            logger.warning(
                "Task {}: replaced messages {} left in Telegram: {}",
                task["id"],
                stale,
                error.message,
            )

    async def _record(
        self,
        task: dict,
        file_id: UUID,
        chat_id: int,
        messages: list[SentFile],
        spans: list,
    ) -> None:
        record = {
            "file_id": file_id,
            "chat_id": chat_id,
            "message": asdict(messages[0]),
        }
        if len(spans) > 1:
            record.update(parts=[asdict(item) for item in messages], spans=spans)
        await self._store.update(task["id"], sent=record)

    async def _unrecorded(
        self, telegram, sending: dict | None, known: list[int]
    ) -> list[tuple[str | None, SentFile]]:
        if not sending:
            return []
        found = await telegram.find_sent(
            sending["chat_id"],
            sending["after"],
            caption_token(UUID(str(sending["file_id"]))),
        )
        return [(name, item) for name, item in found if item.message_id not in known]

    async def _adopt(
        self,
        task: dict,
        telegram,
        sending: dict,
        file_id: UUID,
        messages: list[SentFile],
        spans: list,
        names: list[str],
    ) -> list[SentFile]:
        known = [item.message_id for item in messages]
        stray = []
        adopted = 0
        for name, item in await self._unrecorded(telegram, sending, known):
            index = len(messages)
            if (
                index < len(spans)
                and name == names[index]
                and item.size == spans[index][1]
            ):
                messages.append(item)
                adopted += 1
            else:
                stray.append(item.message_id)
        if adopted:
            logger.info("Task {}: {} sent part(s) adopted", task["id"], adopted)
            await self._record(task, file_id, sending["chat_id"], messages, spans)
        if stray:
            logger.warning(
                "Task {}: {} stray message(s) deleted", task["id"], len(stray)
            )
            await telegram.delete(sending["chat_id"], stray)
        return messages

    async def _saved(self, recorded: dict) -> bool:
        async with self._runtime.session_factory() as session:
            stored = await FileRepository(session).messages_of(
                [UUID(recorded["file_id"])]
            )
        return recorded["message"]["message_id"] in {item for _, _, item in stored}

    async def _finish_saved(self, task: dict, current: dict) -> None:
        recorded = current["sent"]
        if stale := current.get("stale"):
            try:
                telegram = await self._runtime.telegram()
                await self._drop_stale(task, telegram, recorded["chat_id"], stale)
            except Exception as error:
                logger.warning(
                    "Task {}: replaced messages {} left in Telegram: {!r}",
                    task["id"],
                    stale,
                    error,
                )
        warnings = sent_warnings(
            current["prepared"], len(recorded.get("parts") or [recorded["message"]])
        )
        await self.finish(task, UUID(recorded["file_id"]), warnings)

    async def _discard(self, telegram, recorded: dict | None, sending: dict | None):
        if not recorded and not sending:
            return
        ids = sent_ids(recorded) if recorded else []
        ids += [
            item.message_id
            for _, item in await self._unrecorded(telegram, sending, ids)
        ]
        if ids:
            await telegram.delete((recorded or sending)["chat_id"], ids)

    async def _link_alive(self, share_id: str) -> None:
        async with self._runtime.session_factory() as session:
            if not await ShareRepository(session).is_valid(UUID(share_id)):
                raise TaskCancelledError("the share link was revoked or expired")

    async def _archive(self, task: dict) -> None:
        params = task["params"]
        share_id = params.get("share_id")
        next_check = 0.0

        async def checkpoint() -> None:
            nonlocal next_check
            await self._checkpoint(task)
            if share_id and time.monotonic() >= next_check:
                next_check = time.monotonic() + LINK_CHECK
                await self._link_alive(share_id)

        await checkpoint()
        await self.stage(
            task, TaskStage.ARCHIVING, task["bytes_total"], step=TaskStep.ARCHIVING
        )
        async with self._runtime.session_factory() as session:
            actor = await current_actor(session, UUID(task["user_id"]))
            found = {
                file_id: row
                for file_id, row in (
                    await FileRepository(session).get_many_with_chat(
                        [UUID(file_id) for file_id in params["file_ids"]]
                    )
                ).items()
                if visible(actor, row[0])
            }
            storage = await StorageRepository(session).get_by_id(
                UUID(params["storage_id"])
            )
            parts = await FileRepository(session).get_parts(list(found))
        files = sorted(
            (file for file, _ in found.values()),
            key=lambda file: (file.folder_path, file.name),
        )
        missing = len(params["file_ids"]) - len(files)
        sizes = [file.size for file in files]
        reservation = await self._runtime.disk.reserve(
            task["id"], sum(sizes) + max(sizes, default=0)
        )

        def progress(done: int) -> None:
            reservation.update(done)
            self.progress(task["id"], done)

        async def wait(error: TCloudError) -> None:
            logger.warning("Task {}: archive waits: {}", task["id"], error.message)
            if isinstance(error, TelegramFloodWaitError):
                await self._wait(task, "flood_wait", error.seconds)
            else:
                await self._wait(task, "retry", error.extra["retry_after"])
            await checkpoint()

        try:
            pause = await self._runtime.guard.paused(Action.DOWNLOAD)
            if pause > 0:
                await self._wait(task, "flood_wait", pause)
            warnings = await build_archive(
                await self._runtime.telegram(),
                storage.tg_chat_id,
                files,
                parts,
                params["folder"],
                params["format"],
                Path(params["file"]),
                progress,
                checkpoint,
                wait,
            )
        finally:
            await reservation.release()
        if missing:
            warnings.append(
                task_warning(
                    "archive_files_deleted",
                    f"{missing} files were deleted before archiving",
                    count=missing,
                )
            )
        next_check = 0.0
        await checkpoint()
        archive = Path(params["file"])
        until = time.time() + settings.upload.ARCHIVE_TTL
        await self._store.keep_archive(str(archive), until)
        await self._store.update(
            task["id"],
            params={**params, "file": None},
            archive={
                **task["archive"],
                "path": str(archive),
                "size": archive.stat().st_size,
                "expires_at": datetime.fromtimestamp(until, UTC),
            },
        )
        await self._store.use_disk(
            f"archive:{task['id']}",
            task.get("user_id"),
            archive.stat().st_size,
            until - time.time(),
        )
        await self._close(
            task,
            status=TaskStatus.DONE,
            stage=TaskStage.DONE,
            warnings=warnings,
            bytes_done=task["bytes_total"],
        )
        logger.info("Task {} archive ready: {}", task["id"], task["path"])

    async def stage(
        self,
        task: dict,
        stage: TaskStage,
        total: int | None,
        waiting: dict | None = None,
        step: TaskStep | None = None,
    ) -> None:
        await self._flush_progress(task["id"])
        await self._store.update(
            task["id"],
            stage=stage,
            step=step,
            bytes_done=0,
            bytes_total=total,
            waiting=waiting,
            stage_started=time.time(),
        )
        self.hook(task)

    async def step(self, task: dict, step: TaskStep, total: int | None = None) -> None:
        await self._flush_progress(task["id"])
        values = {"step": step}
        if step in TaskStep.measured():
            values.update(bytes_done=0, bytes_total=total, stage_started=time.time())
        await self._store.update(task["id"], **values)
        self.hook(task)

    def progress(self, task_id: str, done: int, total: int | None = None) -> None:
        self._check_cancel(task_id)
        now = time.monotonic()
        if now - self._progress_at.get(task_id, 0) < settings.upload.WEBHOOK_INTERVAL:
            return
        self._progress_at[task_id] = now
        values = {"bytes_done": done}
        if total:
            values["bytes_total"] = total
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            self._loop.call_soon_threadsafe(self._save_later, task_id, values)
        else:
            self._save_later(task_id, values)

    def _save_later(self, task_id: str, values: dict) -> None:
        self._progress_save[task_id] = self._runtime.spawn(
            self._save_progress(task_id, values)
        )

    async def _save_progress(self, task_id: str, values: dict) -> None:
        await self._store.update(task_id, **values)
        task = await self._store.get(task_id, PROGRESS_FIELDS)
        if task and task.get("cancel"):
            self._cancelled.add(task_id)
        if task:
            self.hook(task)

    async def _flush_progress(self, task_id: str) -> None:
        self._progress_at.pop(task_id, None)
        pending = self._progress_save.pop(task_id, None)
        if pending:
            await asyncio.gather(pending, return_exceptions=True)

    async def _close(self, task: dict, **values) -> None:
        await self._flush_progress(task["id"])
        remove_task_files(await self._store.get(task["id"]) or task)
        await self._store.update(task["id"], waiting=None, **values)
        await self._store.release(task["id"], task["path"])
        self.hook(task)

    async def finish(self, task: dict, file_id: UUID, warnings: list[dict]) -> None:
        current = await self._store.get(task["id"]) or {}
        await self._close(
            task,
            status=TaskStatus.DONE,
            stage=TaskStage.DONE,
            file_id=file_id,
            warnings=warnings,
            bytes_done=current.get("bytes_total") or current.get("bytes_done") or 0,
        )
        logger.info("Task {} done: {}", task["id"], task["path"])

    async def fail(self, task: dict, error: BaseException) -> None:
        current = await self._store.get(task["id"]) or task
        try:
            recorded, sending = current.get("sent"), current.get("sending")
            saved = bool(current.get("committed"))
            if recorded and not saved:
                try:
                    saved = await self._saved(recorded)
                except Exception as lookup:
                    saved = None
                    logger.warning(
                        "Task {}: sent messages kept, file not checked: {!r}",
                        task["id"],
                        lookup,
                    )
            if recorded and saved:
                logger.warning(
                    "Task {}: error after the file was saved: {!r}", task["id"], error
                )
                await asyncio.shield(self._finish_saved(task, current))
                return
            if (recorded or sending) and saved is False:
                try:
                    if isinstance(error, TelegramUnauthorizedError):
                        raise error
                    telegram = await self._runtime.telegram()
                    await self._discard(telegram, recorded, sending)
                    await self._store.update(task["id"], sent=None, sending=None)
                except TCloudError as cleanup:
                    logger.warning(
                        "Task {}: sent messages not deleted: {}",
                        task["id"],
                        cleanup.message,
                    )
            if current.get("cancel") or isinstance(error, TaskCancelledError):
                logger.info("Task {} cancelled", task["id"])
                await asyncio.shield(
                    self._close(
                        task,
                        status=TaskStatus.CANCELLED,
                        error=TaskCancelledError("task was cancelled").to_dict(),
                    )
                )
                return
            details = describe(error)
            if details["code"] == "internal":
                logger.opt(exception=error).error("Task {} failed", task["id"])
            else:
                logger.warning("Task {} failed: {}", task["id"], details["message"])
            await asyncio.shield(
                self._close(task, status=TaskStatus.FAILED, error=details)
            )
        except Exception:
            logger.exception("Cannot save failed task {}", task["id"])

    def hook(self, task: dict) -> None:
        url = task["params"].get("callback_url")
        if url:
            notify(
                self._runtime.spawn,
                self._store,
                self._runtime.session_factory,
                task["id"],
                url,
            )
