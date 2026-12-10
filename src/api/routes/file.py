from typing import Annotated
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, status
from fastapi.responses import Response, StreamingResponse

from src.api.dependencies import (
    get_actor,
    get_root,
    rate_limit_by_user,
    rate_limit_telegram_write,
)
from src.api.schemas import (
    ActivityResponse,
    FileDeleteResponse,
    FileResponse,
    FileSearchParams,
    FileSearchResponse,
    MimeCountResponse,
    PreviewsBackfillResponse,
    PreviewsClearResponse,
)
from src.application.factory import get_runtime, get_service_file
from src.application.schemas import Actor, FileSearchServiceCreate
from src.application.services import FileService
from src.application.services.file import Piece, file_tag, tracked
from src.config import settings
from src.infrastructure.background import AppRuntime
from src.infrastructure.database.models import FileDB
from src.infrastructure.enums import MediaKind
from src.utilities.parsers import parse_range

THUMB_MAX_AGE = 24 * 3600
DOWNLOAD_CACHE = "private, no-cache, no-transform"


def requested_range(
    file: FileDB, range_header: str | None, if_range: str | None
) -> tuple[int, int, bool]:
    if if_range is not None and if_range != file_tag(file):
        range_header = None
    if not range_header:
        return 0, file.size - 1, False
    start, end = parse_range(range_header, file.size)
    return start, end, True


def stream_file(
    file_service: FileService,
    runtime: AppRuntime,
    file: FileDB,
    chat_id: int,
    media: list[Piece],
    start: int,
    end: int,
    ranged: bool,
    cache: str,
) -> StreamingResponse:
    document = file.kind == MediaKind.DOCUMENT
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "Content-Disposition": f"{'attachment' if document else 'inline'}; filename*=UTF-8''{quote(file.name)}",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
        "Cache-Control": cache,
        "ETag": file_tag(file),
    }
    if ranged:
        headers["Content-Range"] = f"bytes {start}-{end}/{file.size}"
    return StreamingResponse(
        tracked(
            file_service.body(file, chat_id, media, start, end),
            runtime.store,
            file.storage_id,
            "read",
        ),
        status_code=status.HTTP_206_PARTIAL_CONTENT if ranged else status.HTTP_200_OK,
        media_type="application/octet-stream" if document else file.mime,
        headers=headers,
    )


router = APIRouter(prefix="/files", tags=["Files"])
stream_router = APIRouter(
    prefix="/files",
    tags=["Files"],
    dependencies=[
        Depends(rate_limit_by_user("file_read", settings.rate_limit.FILE_READ_USER))
    ],
)


@router.get(
    path="/search",
    name="files:search",
    summary="Search readable files by name and filters in a folder subtree, a storage or everywhere",
    status_code=status.HTTP_200_OK,
)
async def search_files(
    params: Annotated[FileSearchParams, Query()],
    actor: Actor = Depends(get_actor),
    file_service: FileService = Depends(get_service_file),
) -> FileSearchResponse:
    return await file_service.search(
        actor, FileSearchServiceCreate.model_validate(params.model_dump())
    )


@router.get(
    path="/search/mimes",
    name="files:search-mimes",
    summary="MIME types with file counts among readable files of the scope",
    status_code=status.HTTP_200_OK,
)
async def search_mimes(
    path: Annotated[str | None, Query(min_length=1, max_length=1024)] = None,
    actor: Actor = Depends(get_actor),
    file_service: FileService = Depends(get_service_file),
) -> list[MimeCountResponse]:
    return await file_service.mime_counts(actor, path)


@router.get(
    path="/activity",
    name="files:activity",
    summary="Files uploaded per UTC day over the last days among readable files of the scope",
    status_code=status.HTTP_200_OK,
)
async def get_activity(
    path: Annotated[str | None, Query(min_length=1, max_length=1024)] = None,
    days: Annotated[int, Query(ge=1, le=366)] = 365,
    actor: Actor = Depends(get_actor),
    file_service: FileService = Depends(get_service_file),
) -> ActivityResponse:
    return await file_service.activity(actor, path, days)


@router.get(
    path="/by-path",
    name="files:by-path",
    summary="File metadata by path",
    status_code=status.HTTP_200_OK,
)
async def get_file_by_path(
    path: str,
    actor: Actor = Depends(get_actor),
    file_service: FileService = Depends(get_service_file),
) -> FileResponse:
    return await file_service.get_by_path(actor, path)


@router.get(
    path="/{file_id}",
    name="files:get",
    summary="File metadata",
    status_code=status.HTTP_200_OK,
)
async def get_file(
    file_id: UUID,
    actor: Actor = Depends(get_actor),
    file_service: FileService = Depends(get_service_file),
) -> FileResponse:
    return await file_service.get(actor, file_id)


@stream_router.get(
    path="/{file_id}/download",
    name="files:download",
    summary="Stream the file from Telegram (Range, If-Range, ETag/304)",
    status_code=status.HTTP_200_OK,
    response_class=StreamingResponse,
    responses={206: {}, 304: {}},
)
async def download_file(
    file_id: UUID,
    range_header: str | None = Header(None, alias="range"),
    if_none_match: str | None = Header(None, alias="if-none-match"),
    if_range: str | None = Header(None, alias="if-range"),
    actor: Actor = Depends(get_actor),
    file_service: FileService = Depends(get_service_file),
    runtime: AppRuntime = Depends(get_runtime),
) -> Response:
    file, chat_id, media = await file_service.open_download(
        actor, file_id, if_none_match
    )
    tag = file_tag(file)
    if media is None:
        return Response(
            status_code=status.HTTP_304_NOT_MODIFIED,
            headers={"ETag": tag, "Cache-Control": DOWNLOAD_CACHE},
        )
    start, end, ranged = requested_range(file, range_header, if_range)
    return stream_file(
        file_service, runtime, file, chat_id, media, start, end, ranged, DOWNLOAD_CACHE
    )


@stream_router.get(
    path="/{file_id}/thumb",
    name="files:thumb",
    summary="Small JPEG preview: Telegram's for open files, our own encrypted one for encrypted files",
    status_code=status.HTTP_200_OK,
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}, 304: {}},
)
async def get_thumbnail(
    file_id: UUID,
    if_none_match: str | None = Header(None, alias="if-none-match"),
    actor: Actor = Depends(get_actor),
    file_service: FileService = Depends(get_service_file),
) -> Response:
    tag, data = await file_service.get_thumbnail(actor, file_id, if_none_match)
    headers = {
        "ETag": tag,
        "Cache-Control": f"private, max-age={THUMB_MAX_AGE}",
        "X-Content-Type-Options": "nosniff",
    }
    if data is None:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(data, media_type="image/jpeg", headers=headers)


@router.post(
    path="/previews/backfill",
    dependencies=[
        Depends(
            rate_limit_by_user(
                "previews_backfill", settings.rate_limit.PREVIEWS_BACKFILL_USER
            )
        )
    ],
    name="files:previews-backfill",
    summary="Root: queue a background job that builds missing previews of encrypted photos, GIFs and videos",
    status_code=status.HTTP_202_ACCEPTED,
)
async def backfill_previews(
    actor: Actor = Depends(get_root),
    file_service: FileService = Depends(get_service_file),
) -> PreviewsBackfillResponse:
    await file_service.backfill_previews(actor)
    return PreviewsBackfillResponse(status="queued")


@router.delete(
    path="/previews",
    dependencies=[
        Depends(
            rate_limit_by_user(
                "previews_clear", settings.rate_limit.PREVIEWS_CLEAR_USER
            )
        )
    ],
    name="files:previews-clear",
    summary="Root: delete every stored preview of encrypted files, the files stay",
    status_code=status.HTTP_200_OK,
)
async def clear_previews(
    actor: Actor = Depends(get_root),
    file_service: FileService = Depends(get_service_file),
) -> PreviewsClearResponse:
    return await file_service.clear_previews(actor)


@router.delete(
    dependencies=[Depends(rate_limit_telegram_write)],
    path="/{file_id}",
    name="files:delete",
    summary="Delete the file (to the trash when it is on)",
    status_code=status.HTTP_200_OK,
)
async def delete_file(
    file_id: UUID,
    actor: Actor = Depends(get_actor),
    file_service: FileService = Depends(get_service_file),
) -> FileDeleteResponse:
    return await file_service.delete(actor, file_id)
