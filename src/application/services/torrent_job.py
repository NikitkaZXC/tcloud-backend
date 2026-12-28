import asyncio
import shutil
import time
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

from loguru import logger

from src.application.exception import (
    FileTooLargeError,
    TooManyItemsError,
    TorrentMetadataTimeoutError,
    TorrentStalledError,
)
from src.application.schemas import TorrentSettingsServiceRead
from src.application.services.storage import root_settings
from src.application.services.temp import cancel_task, temp_path
from src.config import settings
from src.infrastructure.enums import TaskStage, TaskStatus, TaskStep, UploadQueue
from src.infrastructure.integrations.torrent import (
    InvalidTorrentError,
    Metainfo,
    TorrentFailedError,
    TorrentUnavailableError,
    parse_torrent,
)
from src.utilities.parsers import clean_segment

FAILED = ("error", "removed")
MINUTE = 60


def torrent_gid(task_id: UUID | str, kind: str) -> str:
    return {"metadata": "1", "download": "2"}[kind] + UUID(str(task_id)).hex[-15:]


def work_dir(task_id: UUID | str) -> Path:
    return settings.torrent.DIR / str(task_id)


def listing(meta: Metainfo, limits: TorrentSettingsServiceRead) -> list[dict]:
    if sum(not item.pad for item in meta.files) > limits.max_files:
        raise TooManyItemsError(
            f"torrent has more than {limits.max_files} files",
            limit=limits.max_files,
        )
    files = []
    for item in meta.files:
        segments = [clean_segment(segment) for segment in item.path]
        path = None if None in segments else "/".join(segments)
        files.append(
            {
                "index": item.index,
                "path": path,
                "size": item.size,
                "pad": item.pad,
                "skipped": None if path or item.pad else "invalid_path",
            }
        )
    return files


def choosing(meta: Metainfo, limits: TorrentSettingsServiceRead) -> dict:
    files = listing(meta, limits)
    return {
        "status": TaskStatus.QUEUED,
        "stage": TaskStage.DOWNLOADING,
        "step": TaskStep.CHOOSING_FILES,
        "claimed": None,
        "waiting": {
            "reason": "torrent_files",
            "until": time.time() + limits.choose_minutes * MINUTE,
        },
        "path": meta.name,
        "bytes_done": 0,
        "bytes_total": meta.size,
        "torrent": {
            "name": meta.name,
            "info_hash": meta.info_hash,
            "size": meta.size,
            "files": sum(not item["pad"] for item in files),
        },
        "torrent_files": files,
    }


def read_torrent(path: Path, limits: TorrentSettingsServiceRead) -> Metainfo:
    limit = limits.file_max_kb * 1024
    if path.stat().st_size > limit:
        raise FileTooLargeError(
            f".torrent file is larger than {limit} bytes", limit=limit
        )
    return parse_torrent(path.read_bytes())


class TorrentJob:
    def __init__(self, pipeline) -> None:
        self._pipeline = pipeline
        self._runtime = pipeline._runtime
        self._store = pipeline._runtime.store
        self._client = pipeline._runtime.torrent

    async def run(self, task: dict) -> None:
        await self._sweep_orphans()
        if task["params"].get("selected"):
            await self._download(task)
        else:
            await self._metadata(task)

    async def _limits(self) -> TorrentSettingsServiceRead:
        async with self._runtime.session_factory() as session:
            return (await root_settings(session)).torrents

    async def _rpc(self, task: dict, call):
        return await self._pipeline._retry(task, call, TorrentUnavailableError)

    async def _status(self, task: dict, gid: str) -> dict:
        status = await self._rpc(task, lambda: self._client.status(gid))
        if status is None or status["status"] in FAILED:
            message = (status or {}).get("errorMessage") or "download was removed"
            raise TorrentFailedError(f"torrent daemon: {message}")
        return status

    async def _metadata(self, task: dict) -> None:
        params = task["params"]
        limits = await self._limits()
        await self._pipeline.step(task, TaskStep.FETCHING_METADATA)
        gid = torrent_gid(task["id"], "metadata")
        directory = work_dir(task["id"])
        directory.mkdir(parents=True, exist_ok=True)
        target = temp_path("meta.torrent")
        try:
            if await self._rpc(task, lambda: self._client.status(gid)) is None:
                await self._rpc(
                    task,
                    lambda: self._client.fetch_metadata(
                        gid, params["magnet"], directory
                    ),
                )
            deadline = time.monotonic() + limits.metadata_minutes * MINUTE
            while (await self._status(task, gid))["status"] != "complete":
                if time.monotonic() > deadline:
                    raise TorrentMetadataTimeoutError(
                        f"no metadata from peers in {limits.metadata_minutes} min"
                    )
                self._pipeline._check_cancel(task["id"])
                await asyncio.sleep(settings.torrent.POLL_INTERVAL)
            source = directory / f"{params['info_hash']}.torrent"
            if not source.is_file() or source.is_symlink():
                raise TorrentFailedError("torrent daemon saved no metadata")
            meta = read_torrent(source, limits)
            if meta.info_hash != params["info_hash"]:
                raise InvalidTorrentError("metadata does not match the magnet link")
            shutil.copyfile(source, target)
            target.chmod(0o600)
            fields = choosing(meta, limits)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        finally:
            await asyncio.shield(self._drop(gid, directory))
        await self._store.update(
            task["id"], **fields, params={**params, "file": str(target)}
        )
        if await self._store.cancel_requested(task["id"]):
            await cancel_task(self._store, task["id"], None)
        logger.info("Torrent {}: metadata of {} received", task["id"], meta.name)

    async def _drop(self, gid: str, directory: Path) -> None:
        try:
            await self._client.remove(gid)
        except TorrentUnavailableError as error:
            logger.warning("Torrent {} not removed: {}", gid, error.message)
        await asyncio.to_thread(shutil.rmtree, directory, True)

    async def _download(self, task: dict) -> None:
        gid = torrent_gid(task["id"], "download")
        directory = work_dir(task["id"])
        total = task["bytes_total"]
        await self._pipeline.stage(
            task, TaskStage.DOWNLOADING, total, step=TaskStep.DOWNLOADING
        )
        try:
            await self._pipeline._checkpoint(task)
            missing = []
            async for index, child in self._not_taken(task):
                if self._moved(child):
                    await self._hand_over(child)
                else:
                    missing.append(index)
            if missing:
                await self._fetch(task, gid, directory, missing)
        except BaseException:
            await asyncio.shield(self._abort(task, gid))
            raise
        finally:
            await asyncio.shield(self._drop(gid, directory))
            await self._store.drop_disk(task["id"])
        await self._pipeline._close(
            task, status=TaskStatus.DONE, stage=TaskStage.DONE, bytes_done=total
        )
        logger.info("Torrent {} done: {} files downloaded", task["id"], len(missing))

    async def _fetch(
        self, task: dict, gid: str, directory: Path, missing: list[int]
    ) -> None:
        params = task["params"]
        limits = await self._limits()
        directory.mkdir(parents=True, exist_ok=True)
        reservation = await self._runtime.disk.reserve(task["id"], params["needed"])
        try:
            if await self._rpc(task, lambda: self._client.status(gid)) is None:
                data = Path(params["file"]).read_bytes()
                await self._rpc(
                    task, lambda: self._client.add(gid, data, directory, missing)
                )
            files = await self._rpc(task, lambda: self._client.files(gid))
            expected = [item["size"] for item in task["torrent_files"]]
            if [int(item["length"]) for item in files] != expected:
                raise TorrentFailedError("torrent daemon sees another file list")
            await self._wait_done(task, gid, task["bytes_total"], reservation, limits)
            files = await self._rpc(task, lambda: self._client.files(gid))
            paths = {int(item["index"]): item for item in files}
            async for index, child in self._not_taken(task):
                if index in missing:
                    await self._hand_over(child, directory, paths.get(index))
        finally:
            await reservation.release()

    async def _wait_done(
        self, task: dict, gid: str, total: int, reservation, limits
    ) -> None:
        last, changed = -1, time.monotonic()
        stall = limits.stall_minutes * MINUTE
        while True:
            self._pipeline._check_cancel(task["id"])
            status = await self._status(task, gid)
            done = min(int(status["completedLength"]), total)
            reservation.update(done)
            now = time.monotonic()
            if done > last:
                last, changed = done, now
            elif now - changed > stall:
                raise TorrentStalledError(
                    f"no progress for {limits.stall_minutes} min", done=done
                )
            await self._store.update(
                task["id"],
                bytes_done=done,
                torrent={
                    **task["torrent"],
                    "peers": int(status["connections"]),
                    "seeders": int(status.get("numSeeders") or 0),
                    "download_speed": int(status["downloadSpeed"]),
                    "upload_speed": int(status["uploadSpeed"]),
                },
            )
            if status["status"] == "complete":
                return
            await asyncio.sleep(settings.torrent.POLL_INTERVAL)

    @staticmethod
    def _source(directory: Path, entry: dict | None, size: int) -> Path:
        source = Path(entry["path"]) if entry else None
        if (
            source is None
            or not source.resolve().is_relative_to(directory.resolve())
            or source.is_symlink()
            or not source.is_file()
            or source.stat().st_size != size
        ):
            raise TorrentFailedError("downloaded file is missing or has another size")
        return source

    async def _not_taken(self, task: dict) -> AsyncIterator[tuple[int, dict]]:
        current = await self._store.get(task["id"]) or task
        for index, child_id in current.get("children") or []:
            child = await self._store.get(child_id)
            if (
                child
                and child["status"] not in TaskStatus.finished()
                and not child.get("claimed")
            ):
                yield index, child

    @staticmethod
    def _moved(child: dict) -> bool:
        target = Path(child["params"]["file"])
        return target.is_file() and target.stat().st_size == child["params"]["size"]

    async def _hand_over(
        self, child: dict, directory: Path | None = None, entry: dict | None = None
    ) -> None:
        reason = (child.get("waiting") or {}).get("reason") or ""
        if reason.startswith("queue:") and not await self._store.requeue(
            child["id"], child["priority"], child["priority_level"]
        ):
            return
        try:
            size = child["params"]["size"]
            target = Path(child["params"]["file"])
            if directory:
                source = self._source(directory, entry, size)
                await asyncio.to_thread(shutil.move, source, target)
            target.chmod(0o600)
            encrypt = child["params"].get("encrypt")
            await self._store.use_disk(
                child["id"],
                child.get("user_id"),
                size * (2 if encrypt else 1),
                settings.upload.LOCK_TTL,
            )
            if encrypt:
                await self._runtime.disk.park(child["id"], size)
            await self._pipeline._handoff(
                child, UploadQueue.PREPARE, TaskStage.SCANNING, None
            )
        except Exception as error:
            await self._pipeline.fail(child, error)

    async def _abort(self, task: dict, gid: str) -> None:
        try:
            await self._client.remove(gid)
        except TorrentUnavailableError as error:
            logger.warning("Torrent {} not removed: {}", task["id"], error.message)
        current = await self._store.get(task["id"]) or task
        for _, child_id in current.get("children") or []:
            child = await self._store.get(child_id, ("status", "waiting"))
            if child and (child.get("waiting") or {}).get("reason") == "torrent":
                await cancel_task(self._store, child_id, self._runtime.spawn)

    async def _sweep_orphans(self) -> None:
        root = settings.torrent.DIR
        if not root.is_dir():
            return
        active = set(await self._store.active_ids())
        old = time.time() - settings.upload.ORPHAN_AGE
        for item in root.iterdir():
            try:
                if item.name in active or item.stat().st_mtime > old:
                    continue
                UUID(item.name)
            except ValueError, FileNotFoundError:
                continue
            for kind in ("metadata", "download"):
                await self._drop(torrent_gid(item.name, kind), item)
            logger.info("Orphaned torrent directory {} removed", item.name)
