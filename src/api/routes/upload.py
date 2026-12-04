from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.responses import FileResponse

from src.api.dependencies import get_actor, rate_limit_by_user
from src.api.schemas import (
    BatchCreate,
    BatchResponse,
    MagnetCreate,
    PriorityUpdate,
    TaskClearParams,
    TaskClearResponse,
    TaskCountsResponse,
    TaskListParams,
    TaskListResponse,
    TaskResponse,
    TorrentResponse,
    TorrentStart,
    TorrentStartResponse,
    UploadParams,
    UploadSessionParams,
    UploadSessionResponse,
    UrlUploadCreate,
)
from src.application.factory import (
    get_service_task,
    get_service_torrent,
    get_service_upload,
)
from src.application.schemas import (
    Actor,
    TaskServiceRead,
    TorrentStartServiceCreate,
    UploadServiceCreate,
)
from src.application.services import TaskService, TorrentService, UploadService
from src.config import settings
from src.infrastructure.archive import MEDIA_TYPES
from src.utilities.formatters import FileSize

router = APIRouter(tags=["Uploads"])
stream_router = APIRouter(
    tags=["Uploads"],
    dependencies=[
        Depends(rate_limit_by_user("file_read", settings.rate_limit.FILE_READ_USER))
    ],
)


@router.post(
    path="/uploads",
    dependencies=[
        Depends(rate_limit_by_user("upload", settings.rate_limit.UPLOAD_USER))
    ],
    name="uploads:create",
    summary="Upload a file: parameters in the query, the file in the body",
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_upload(
    params: Annotated[UploadParams, Query()],
    request: Request,
    content_length: Annotated[FileSize | None, Header()] = None,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> TaskResponse:
    data = UploadServiceCreate(**params.model_dump(), size=content_length)
    return await upload_service.upload(actor, data, request.stream())


@router.post(
    path="/uploads/sessions",
    dependencies=[
        Depends(rate_limit_by_user("upload", settings.rate_limit.UPLOAD_USER))
    ],
    name="uploads:sessions:create",
    summary="Start a resumable upload sent in chunks; a skipped upload answers with its done task",
    status_code=status.HTTP_201_CREATED,
)
async def create_upload_session(
    params: Annotated[UploadSessionParams, Query()],
    response: Response,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> UploadSessionResponse | TaskResponse:
    data = UploadServiceCreate(**params.model_dump())
    result = await upload_service.create_session(actor, data)
    if isinstance(result, TaskServiceRead):
        response.status_code = status.HTTP_200_OK
    return result


@router.get(
    path="/uploads/sessions",
    name="uploads:sessions:list",
    summary="Open resumable uploads: yours, or of a user you manage (admin)",
    status_code=status.HTTP_200_OK,
)
async def list_upload_sessions(
    user_id: UUID | None = None,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> list[UploadSessionResponse]:
    return await upload_service.list_sessions(actor, user_id)


@router.put(
    path="/uploads/sessions/{session_id}",
    dependencies=[
        Depends(rate_limit_by_user("upload", settings.rate_limit.UPLOAD_USER))
    ],
    name="uploads:sessions:put",
    summary="Send the chunk that starts at offset; the last chunk queues the task (202)",
    status_code=status.HTTP_200_OK,
)
async def put_upload_chunk(
    session_id: UUID,
    offset: Annotated[int, Query(ge=0)],
    request: Request,
    response: Response,
    content_length: Annotated[FileSize | None, Header()] = None,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> UploadSessionResponse | TaskResponse:
    result = await upload_service.put_chunk(
        actor, session_id, offset, content_length, request.stream()
    )
    if isinstance(result, TaskServiceRead):
        response.status_code = status.HTTP_202_ACCEPTED
    return result


@router.get(
    path="/uploads/sessions/{session_id}",
    name="uploads:sessions:get",
    summary="State of a resumable upload: received offset, size, chunk size, expiry",
    status_code=status.HTTP_200_OK,
)
async def get_upload_session(
    session_id: UUID,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> UploadSessionResponse:
    return await upload_service.get_session(actor, session_id)


@router.head(
    path="/uploads/sessions/{session_id}",
    name="uploads:sessions:head",
    summary="Received offset of a resumable upload in the Upload-Offset header",
    status_code=status.HTTP_200_OK,
)
async def head_upload_session(
    session_id: UUID,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> Response:
    session = await upload_service.get_session(actor, session_id)
    return Response(headers={"Upload-Offset": str(session.offset)})


@router.delete(
    path="/uploads/sessions/{session_id}",
    name="uploads:sessions:delete",
    summary="Abort a resumable upload (yours or, for admins, of a user you manage)",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_upload_session(
    session_id: UUID,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> None:
    await upload_service.abort_session(actor, session_id)


@router.post(
    path="/uploads/from-url",
    dependencies=[
        Depends(rate_limit_by_user("upload", settings.rate_limit.UPLOAD_USER))
    ],
    name="uploads:from-url",
    summary="Upload a file from a link under its own name",
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_url_upload(
    data: UrlUploadCreate,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> TaskResponse:
    return await upload_service.upload_url(
        actor, UploadServiceCreate.model_validate(data.model_dump())
    )


@router.post(
    path="/uploads/batch",
    dependencies=[
        Depends(
            rate_limit_by_user("upload_batch", settings.rate_limit.UPLOAD_BATCH_USER)
        )
    ],
    name="uploads:batch",
    summary="Queue up to 100 uploads from links; an error in one item does not stop the others",
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_batch(
    data: BatchCreate,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> BatchResponse:
    items = [
        UploadServiceCreate.model_validate(item.model_dump()) for item in data.items
    ]
    return await upload_service.create_batch(actor, items)


@router.post(
    path="/uploads/torrents",
    dependencies=[
        Depends(rate_limit_by_user("upload", settings.rate_limit.UPLOAD_USER))
    ],
    name="uploads:torrents:magnet",
    summary="Add a torrent from a magnet link; the server fetches its file list",
    status_code=status.HTTP_202_ACCEPTED,
)
async def add_magnet(
    data: MagnetCreate,
    actor: Actor = Depends(get_actor),
    torrent_service: TorrentService = Depends(get_service_torrent),
) -> TorrentResponse:
    return await torrent_service.add_magnet(actor, data.magnet)


@router.post(
    path="/uploads/torrents/file",
    dependencies=[
        Depends(rate_limit_by_user("upload", settings.rate_limit.UPLOAD_USER))
    ],
    name="uploads:torrents:file",
    summary="Add a torrent from a .torrent file sent as the body; answers with its file list",
    status_code=status.HTTP_202_ACCEPTED,
)
async def add_torrent_file(
    request: Request,
    actor: Actor = Depends(get_actor),
    torrent_service: TorrentService = Depends(get_service_torrent),
) -> TorrentResponse:
    return await torrent_service.add_file(actor, request.stream())


@router.get(
    path="/uploads/torrents/{task_id}",
    name="uploads:torrents:get",
    summary="Torrent task with its file list once the metadata is known",
    status_code=status.HTTP_200_OK,
)
async def get_torrent(
    task_id: UUID,
    actor: Actor = Depends(get_actor),
    torrent_service: TorrentService = Depends(get_service_torrent),
) -> TorrentResponse:
    return await torrent_service.get(actor, task_id)


@router.post(
    path="/uploads/torrents/{task_id}/start",
    dependencies=[
        Depends(rate_limit_by_user("upload", settings.rate_limit.UPLOAD_USER))
    ],
    name="uploads:torrents:start",
    summary="Choose files (all by default) and the target folder, start the download",
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_torrent(
    task_id: UUID,
    data: TorrentStart,
    actor: Actor = Depends(get_actor),
    torrent_service: TorrentService = Depends(get_service_torrent),
) -> TorrentStartResponse:
    return await torrent_service.start(
        actor, task_id, TorrentStartServiceCreate.model_validate(data.model_dump())
    )


@router.delete(
    path="/uploads/torrents/{task_id}",
    name="uploads:torrents:cancel",
    summary="Cancel a torrent: stops it, deletes partial data and its files not yet handed over",
    status_code=status.HTTP_202_ACCEPTED,
)
async def cancel_torrent(
    task_id: UUID,
    actor: Actor = Depends(get_actor),
    torrent_service: TorrentService = Depends(get_service_torrent),
    upload_service: UploadService = Depends(get_service_upload),
) -> TaskResponse:
    await torrent_service.get(actor, task_id)
    return await upload_service.cancel(actor, task_id)


@router.get(
    path="/tasks",
    name="tasks:list",
    summary="Tasks of a batch or up to 100 tasks by id, with a summary; only tasks you may see",
    status_code=status.HTTP_200_OK,
)
async def get_tasks(
    params: Annotated[TaskListParams, Query()],
    actor: Actor = Depends(get_actor),
    task_service: TaskService = Depends(get_service_task),
) -> TaskListResponse:
    if params.batch_id:
        return await task_service.get_batch(actor, params.batch_id)
    return await task_service.get_many(actor, list(dict.fromkeys(params.ids)))


@router.delete(
    path="/tasks",
    dependencies=[
        Depends(rate_limit_by_user("task_clear", settings.rate_limit.TASK_CLEAR_USER))
    ],
    name="tasks:clear",
    summary="Remove your finished tasks with the given statuses; all_users=true (root) for everyone",
    status_code=status.HTTP_200_OK,
)
async def clear_tasks(
    params: Annotated[TaskClearParams, Query()],
    actor: Actor = Depends(get_actor),
    task_service: TaskService = Depends(get_service_task),
) -> TaskClearResponse:
    return await task_service.clear(actor, params.status, params.all_users)


@router.get(
    path="/tasks/counts",
    name="tasks:counts",
    summary="Your tasks of the last UPLOAD_TASK_TTL by status",
    status_code=status.HTTP_200_OK,
)
async def get_task_counts(
    actor: Actor = Depends(get_actor),
    task_service: TaskService = Depends(get_service_task),
) -> TaskCountsResponse:
    return await task_service.counts(actor)


@router.get(
    path="/tasks/{task_id}",
    name="tasks:get",
    summary="Upload progress",
    status_code=status.HTTP_200_OK,
)
async def get_task(
    task_id: UUID,
    actor: Actor = Depends(get_actor),
    task_service: TaskService = Depends(get_service_task),
) -> TaskResponse:
    return await task_service.get(task_id, actor)


@router.post(
    path="/tasks/{task_id}/cancel",
    name="tasks:cancel",
    summary="Cancel a task: queued ones stop at once, running ones within seconds",
    status_code=status.HTTP_202_ACCEPTED,
)
async def cancel_task(
    task_id: UUID,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> TaskResponse:
    return await upload_service.cancel(actor, task_id)


@router.post(
    path="/tasks/{task_id}/priority",
    name="tasks:priority",
    summary="Change the priority of a task that waits in a queue",
    status_code=status.HTTP_200_OK,
)
async def set_task_priority(
    task_id: UUID,
    data: PriorityUpdate,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> TaskResponse:
    return await upload_service.set_priority(actor, task_id, data.priority)


@router.post(
    path="/tasks/{task_id}/retry",
    name="tasks:retry",
    summary="Retry a failed or cancelled upload from a link",
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_task(
    task_id: UUID,
    actor: Actor = Depends(get_actor),
    upload_service: UploadService = Depends(get_service_upload),
) -> TaskResponse:
    return await upload_service.retry(actor, task_id)


def archive_response(
    archive: dict, response_class: type[FileResponse] = FileResponse
) -> FileResponse:
    return response_class(
        archive["path"],
        media_type=MEDIA_TYPES[archive["format"]],
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(archive['name'])}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            "Cache-Control": "no-transform",
        },
    )


@stream_router.get(
    path="/tasks/{task_id}/archive",
    name="tasks:archive",
    summary="Download the archive built by the task (Range supported)",
    status_code=status.HTTP_200_OK,
    response_class=FileResponse,
)
async def download_archive(
    task_id: UUID,
    actor: Actor = Depends(get_actor),
    task_service: TaskService = Depends(get_service_task),
) -> FileResponse:
    return archive_response(await task_service.open_archive(task_id, actor))
