import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.application.exception import (
    ArchiveExpiredError,
    ArchiveNotReadyError,
    TaskNotFoundError,
)
from src.application.schemas import (
    Actor,
    FileServiceRead,
    TaskClearServiceRead,
    TaskCountsServiceRead,
    TaskListServiceRead,
    TaskServiceRead,
    TaskSummaryServiceRead,
    TaskWaitingServiceRead,
    TaskWarningServiceRead,
    task_warning,
)
from src.application.services.access import require_root, visible
from src.infrastructure.cache import TaskStore
from src.infrastructure.database.repositories import FileRepository
from src.infrastructure.enums import TaskSource, TaskStatus, TaskStep

VIEW_FIELDS = (
    "batch_id",
    "user_id",
    "status",
    "stage",
    "step",
    "priority",
    "source",
    "path",
    "bytes_done",
    "bytes_total",
    "stage_started",
    "waiting",
    "cancel",
    "error",
    "warnings",
    "file_id",
    "archive",
    "torrent",
    "share_id",
    "created_at",
    "updated_at",
)


async def drop_archive(store: TaskStore, task: dict) -> None:
    path = (task.get("archive") or {}).get("path")
    if path:
        Path(path).unlink(missing_ok=True)
        await store.forget_archive(path)
        await store.deactivate(f"archive:{task['id']}")


class TaskService:
    def __init__(self, session: AsyncSession, store: TaskStore) -> None:
        self._session = session
        self._store = store
        self._files = FileRepository(session)

    @staticmethod
    def render(
        task: dict, file: FileServiceRead | None, position: int | None = None
    ) -> TaskServiceRead:
        fields = {name: task.get(name) for name in TaskServiceRead.model_fields}
        fields.update(
            progress=None,
            speed=None,
            eta=None,
            waiting=None,
            warnings=[],
            warning_details=[],
            file=file,
            queue_position=position,
            cancel_requested=bool(task.get("cancel")),
            retryable=task.get("source") == TaskSource.URL
            and task["status"] in (TaskStatus.FAILED, TaskStatus.CANCELLED),
        )
        view = TaskServiceRead(**fields)
        for warning in task.get("warnings") or []:
            if isinstance(warning, str):
                warning = task_warning("other", warning)
            view.warnings.append(warning["message"])
            view.warning_details.append(TaskWarningServiceRead(**warning))
        waiting = task.get("waiting")
        if waiting:
            until = waiting.get("until")
            code, _, queue = waiting["reason"].partition(":")
            view.waiting = TaskWaitingServiceRead(
                reason=waiting["reason"],
                code=code,
                params={"queue": queue} if queue else {},
                seconds=max(0, round(until - time.time())) if until else None,
                until=datetime.fromtimestamp(until, UTC) if until else None,
            )
        if task["status"] == TaskStatus.DONE:
            view.progress = 100.0
        elif view.bytes_total:
            view.progress = round(100 * view.bytes_done / view.bytes_total, 1)
        if (
            task["status"] == TaskStatus.RUNNING
            and view.step in TaskStep.measured()
            and view.bytes_total
        ):
            view.step_progress = round(min(1, view.bytes_done / view.bytes_total), 3)
        elapsed = time.time() - (task.get("stage_started") or time.time())
        if task["status"] == TaskStatus.RUNNING and not view.waiting and elapsed > 0:
            if view.bytes_done:
                view.speed = round(view.bytes_done / elapsed)
                if view.bytes_total and view.speed:
                    view.eta = round(
                        (view.bytes_total - view.bytes_done) / view.speed, 1
                    )
        return view

    async def render_many(
        self, tasks: list[dict], actor: Actor | None = None
    ) -> list[TaskServiceRead]:
        legacy = [str(task["id"]) for task in tasks if not task.get("source")]
        if legacy:
            found = await self._store.get_many(legacy, ("params",))
            sources = {
                item["id"]: (item.get("params") or {}).get("source") for item in found
            }
            tasks = [
                (
                    task
                    if task.get("source")
                    else {**task, "source": sources.get(task["id"])}
                )
                for task in tasks
            ]
        files = await self._files.get_many_with_chat(
            [UUID(task["file_id"]) for task in tasks if task.get("file_id")]
        )
        positions = await self._store.positions(tasks)
        views = []
        for task in tasks:
            found = files.get(UUID(task["file_id"])) if task.get("file_id") else None
            if found and actor and not visible(actor, found[0]):
                found = None
            views.append(
                self.render(
                    task,
                    FileServiceRead.from_db(*found) if found else None,
                    positions.get(str(task["id"])),
                )
            )
        return views

    @staticmethod
    def visible(task: dict, actor: Actor | None) -> bool:
        return (
            actor is None or actor.is_admin or task.get("user_id") == str(actor.user_id)
        )

    @staticmethod
    def linked(task: dict | None, share_id: UUID | None) -> bool:
        return bool(task) and (
            share_id is None or task.get("share_id") == str(share_id)
        )

    async def get_raw(self, task_id: UUID, actor: Actor | None) -> dict:
        task = await self._store.get(task_id)
        if not task or not self.visible(task, actor):
            raise TaskNotFoundError("task not found")
        return task

    async def open_archive(
        self, task_id: UUID, actor: Actor, share_id: UUID | None = None
    ) -> dict:
        task = await self._store.get(task_id)
        if (
            not self.linked(task, share_id)
            or not task.get("archive")
            or task.get("user_id") != str(actor.user_id)
        ):
            raise TaskNotFoundError("task not found")
        if task["status"] != TaskStatus.DONE:
            raise ArchiveNotReadyError(f"archive task is {task['status']}")
        archive = task["archive"]
        expired = (
            datetime.fromisoformat(archive["expires_at"]).timestamp() < time.time()
        )
        if expired or not Path(archive["path"]).is_file():
            raise ArchiveExpiredError(
                "archive was removed from the server, build it again"
            )
        await self._session.commit()
        return archive

    async def get(
        self, task_id: UUID, actor: Actor | None, share_id: UUID | None = None
    ) -> TaskServiceRead:
        task = await self._store.get(task_id, VIEW_FIELDS)
        if not self.linked(task, share_id) or not self.visible(task, actor):
            raise TaskNotFoundError("task not found")
        return (await self.render_many([task], actor))[0]

    async def get_batch(self, actor: Actor, batch_id: UUID) -> TaskListServiceRead:
        return await self.get_many(actor, await self._store.batch(batch_id))

    async def counts(self, actor: Actor) -> TaskCountsServiceRead:
        statuses = await self._store.statuses(actor.user_id)
        return TaskCountsServiceRead(
            total=len(statuses), by_status=dict(Counter(statuses))
        )

    async def clear(
        self, actor: Actor, statuses: list[str], all_users: bool = False
    ) -> TaskClearServiceRead:
        if all_users:
            require_root(actor)
        owners = await self._store.user_ids() if all_users else [str(actor.user_id)]
        deleted = 0
        for owner in owners:
            tasks = await self._store.get_many(
                await self._store.user_task_ids(owner),
                ("user_id", "status", "batch_id", "archive"),
            )
            for task in tasks:
                if task.get("status") not in statuses:
                    continue
                if await self._store.drop_finished(task, statuses):
                    deleted += 1
                    await drop_archive(self._store, task)
        return TaskClearServiceRead(deleted=deleted)

    async def get_many(self, actor: Actor, task_ids: list) -> TaskListServiceRead:
        tasks = await self._store.get_many(
            [str(task_id) for task_id in task_ids], VIEW_FIELDS
        )
        views = await self.render_many(
            [task for task in tasks if self.visible(task, actor)], actor
        )
        finished = sum(view.status in TaskStatus.finished() for view in views)
        summary = TaskSummaryServiceRead(
            total=len(views),
            by_status=dict(Counter(view.status for view in views)),
            bytes_done=sum(view.bytes_done for view in views),
            bytes_total=sum(view.bytes_total or 0 for view in views),
            finished=finished,
            progress=round(100 * finished / len(views), 1) if views else None,
        )
        return TaskListServiceRead(items=views, summary=summary)
