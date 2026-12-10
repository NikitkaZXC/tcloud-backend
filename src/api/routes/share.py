from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    Header,
    Path,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import FileResponse, StreamingResponse

from src.api.dependencies import (
    RateLimiter,
    client_ip,
    get_actor,
    get_rate_limiter,
    rate_limit_by_ip,
)
from src.api.routes.file import requested_range, stream_file
from src.api.routes.upload import archive_response
from src.api.schemas import (
    AccessEntryResponse,
    PublicArchiveCreate,
    PublicArchiveResponse,
    PublicListingResponse,
    PublicListParams,
    PublicShareResponse,
    PublicUploadParams,
    ShareClose,
    ShareCloseResponse,
    ShareCreate,
    ShareCreatedResponse,
    ShareResponse,
    ShareUnlock,
    ShareUpdate,
    ShareUploadResponse,
)
from src.application.exception import RateLimitedError, SharePasswordInvalidError
from src.application.factory import get_runtime, get_service_file, get_service_share
from src.application.schemas import (
    Actor,
    FolderListingServiceCreate,
    ShareServiceCreate,
    ShareServiceUpdate,
)
from src.application.services import FileService, ShareService
from src.application.services.file import file_tag
from src.application.services.share import Share, token_hash
from src.config import settings
from src.infrastructure.background import AppRuntime
from src.infrastructure.cache import TaskStore
from src.infrastructure.cache.tasks import ACTIVITY_TTL
from src.utilities.formatters import FileSize

UNLOCK_COOKIE = "share_unlock"
PUBLIC_PREFIX = "/public/shares/{token}"
PUBLIC_CACHE = "private, no-cache, no-transform"

router = APIRouter(tags=["Shares"])
public_router = APIRouter(
    prefix=PUBLIC_PREFIX,
    tags=["Public shares"],
    dependencies=[Depends(rate_limit_by_ip("share", settings.rate_limit.SHARE_IP))],
)

Token = Annotated[str, Path(min_length=1, max_length=128)]


async def stream_slot(runtime: AppRuntime, share: Share) -> str:
    member = await runtime.store.take_slot(
        "share_streams", share.link.id, settings.rate_limit.SHARE_LINK_STREAMS
    )
    if member is None:
        raise RateLimitedError(
            "too many downloads of this link at once, retry in a few seconds",
            retry_after=ACTIVITY_TTL,
        )
    return member


async def slotted(
    body: AsyncIterator[bytes], store: TaskStore, link_id: UUID, member: str
) -> AsyncIterator[bytes]:
    async with store.slot("share_streams", link_id, member):
        async for chunk in body:
            yield chunk


@router.post(
    path="/shares",
    name="shares:create",
    summary="Create a public link to a storage, folder or file (owner, admin); the token is shown only here",
    status_code=status.HTTP_201_CREATED,
)
async def create_share(
    data: ShareCreate,
    actor: Actor = Depends(get_actor),
    share_service: ShareService = Depends(get_service_share),
) -> ShareCreatedResponse:
    return await share_service.create(
        actor, ShareServiceCreate.model_validate(data.model_dump())
    )


@router.get(
    path="/shares",
    name="shares:mine",
    summary="Public links you created",
    status_code=status.HTTP_200_OK,
)
async def get_my_shares(
    actor: Actor = Depends(get_actor),
    share_service: ShareService = Depends(get_service_share),
) -> list[ShareResponse]:
    return await share_service.my_links(actor)


@router.get(
    path="/storages/{storage_id}/shares",
    name="storages:shares",
    summary="Public links of a storage, optionally of one folder (path) or file (owner, admin)",
    status_code=status.HTTP_200_OK,
)
async def get_storage_shares(
    storage_id: UUID,
    path: Annotated[str | None, Query(min_length=1, max_length=1024)] = None,
    file_id: UUID | None = None,
    actor: Actor = Depends(get_actor),
    share_service: ShareService = Depends(get_service_share),
) -> list[ShareResponse]:
    return await share_service.storage_links(actor, storage_id, path, file_id)


@router.get(
    path="/storages/{storage_id}/access",
    name="storages:access",
    summary="Who can open a storage or folder (path): user grants and active public links on it, below it and above it (owner, admin)",
    status_code=status.HTTP_200_OK,
)
async def get_storage_access(
    storage_id: UUID,
    path: Annotated[str | None, Query(min_length=1, max_length=1024)] = None,
    actor: Actor = Depends(get_actor),
    share_service: ShareService = Depends(get_service_share),
) -> list[AccessEntryResponse]:
    return await share_service.access(actor, storage_id, path)


@router.post(
    path="/shares/close",
    name="shares:close",
    summary="Delete every public link and folder grant on a folder and below, or every link of a file (owner, admin)",
    status_code=status.HTTP_200_OK,
)
async def close_shares(
    data: ShareClose,
    actor: Actor = Depends(get_actor),
    share_service: ShareService = Depends(get_service_share),
) -> ShareCloseResponse:
    return await share_service.close(actor, data.path, data.file_id)


@router.patch(
    path="/shares/{share_id}",
    name="shares:update",
    summary="Change the label, password or limits of a public link",
    status_code=status.HTTP_200_OK,
)
async def update_share(
    share_id: UUID,
    data: ShareUpdate,
    actor: Actor = Depends(get_actor),
    share_service: ShareService = Depends(get_service_share),
) -> ShareResponse:
    return await share_service.update(
        actor,
        share_id,
        ShareServiceUpdate.model_validate(data.model_dump(exclude_unset=True)),
    )


@router.delete(
    path="/shares/{share_id}",
    name="shares:delete",
    summary="Revoke a public link",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_share(
    share_id: UUID,
    actor: Actor = Depends(get_actor),
    share_service: ShareService = Depends(get_service_share),
) -> None:
    await share_service.delete(actor, share_id)


async def get_share(
    token: Token,
    unlock: Annotated[str | None, Cookie(alias=UNLOCK_COOKIE)] = None,
    share_service: ShareService = Depends(get_service_share),
) -> Share:
    return await share_service.resolve(token, unlock)


@public_router.get(
    path="",
    name="public:share",
    summary="What the link opens: kind, name, mode and limits left",
    status_code=status.HTTP_200_OK,
)
async def get_public_share(
    share: Share = Depends(get_share),
    share_service: ShareService = Depends(get_service_share),
) -> PublicShareResponse:
    return await share_service.info(share)


@public_router.post(
    path="/unlock",
    name="public:unlock",
    summary="Unlock a password-protected link: sets a short-lived HttpOnly cookie for this link",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def unlock_share(
    token: Token,
    data: ShareUnlock,
    request: Request,
    response: Response,
    limiter: RateLimiter = Depends(get_rate_limiter),
    share_service: ShareService = Depends(get_service_share),
) -> None:
    ip = client_ip(request)
    await limiter.hit("share_unlock", f"ip:{ip}", settings.rate_limit.SHARE_UNLOCK_IP)
    by_ip, by_link = (
        f"share_unlock_fail:ip:{ip}",
        f"share_unlock_fail:link:{token_hash(token)}",
    )
    await limiter.wait(by_ip, by_link)
    try:
        value, max_age = await share_service.unlock(token, data.password)
    except SharePasswordInvalidError:
        await limiter.back_off(
            settings.rate_limit.SHARE_UNLOCK_FREE,
            {
                by_ip: settings.rate_limit.SHARE_UNLOCK_IP_MAX_DELAY,
                by_link: settings.rate_limit.SHARE_UNLOCK_LINK_MAX_DELAY,
            },
        )
        raise
    response.set_cookie(
        key=UNLOCK_COOKIE,
        value=value,
        max_age=max_age,
        path=f"/api/public/shares/{token}",
        secure=settings.jwt.SECURE,
        httponly=True,
        samesite="strict",
    )


@public_router.get(
    path="/items",
    name="public:list",
    summary="One page of the shared folder or a subfolder (path relative to the link)",
    status_code=status.HTTP_200_OK,
)
async def list_public_share(
    params: Annotated[PublicListParams, Query()],
    share: Share = Depends(get_share),
    share_service: ShareService = Depends(get_service_share),
) -> PublicListingResponse:
    return await share_service.listing(
        share,
        params.path,
        FolderListingServiceCreate.model_validate(params.model_dump(exclude={"path"})),
    )


@public_router.get(
    path="/files/{file_id}/download",
    name="public:download",
    summary="Stream a shared file (Range, If-Range, ETag/304)",
    status_code=status.HTTP_200_OK,
    response_class=StreamingResponse,
    responses={206: {}, 304: {}},
)
async def download_public_file(
    file_id: UUID,
    range_header: str | None = Header(None, alias="range"),
    if_none_match: str | None = Header(None, alias="if-none-match"),
    if_range: str | None = Header(None, alias="if-range"),
    share: Share = Depends(get_share),
    share_service: ShareService = Depends(get_service_share),
    file_service: FileService = Depends(get_service_file),
    runtime: AppRuntime = Depends(get_runtime),
) -> Response:
    store, link_id = runtime.store, share.link.id
    member = await stream_slot(runtime, share)
    try:
        file, chat_id, media = await share_service.open_download(
            share, file_id, if_none_match
        )
        if media is None:
            await store.drop_slot("share_streams", link_id, member)
            return Response(
                status_code=status.HTTP_304_NOT_MODIFIED,
                headers={"ETag": file_tag(file), "Cache-Control": PUBLIC_CACHE},
            )
        start, end, ranged = requested_range(file, range_header, if_range)
    except BaseException:
        await store.drop_slot("share_streams", link_id, member)
        raise
    response = stream_file(
        file_service, runtime, file, chat_id, media, start, end, ranged, PUBLIC_CACHE
    )
    response.body_iterator = slotted(response.body_iterator, store, link_id, member)
    return response


@public_router.get(
    path="/files/{file_id}/thumb",
    name="public:thumb",
    summary="Small JPEG preview of a shared file",
    status_code=status.HTTP_200_OK,
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}, 304: {}},
)
async def get_public_thumbnail(
    file_id: UUID,
    if_none_match: str | None = Header(None, alias="if-none-match"),
    share: Share = Depends(get_share),
    share_service: ShareService = Depends(get_service_share),
    runtime: AppRuntime = Depends(get_runtime),
) -> Response:
    member = await stream_slot(runtime, share)
    async with runtime.store.slot("share_streams", share.link.id, member):
        tag, data = await share_service.thumbnail(share, file_id, if_none_match)
    headers = {
        "ETag": tag,
        "Cache-Control": PUBLIC_CACHE,
        "X-Content-Type-Options": "nosniff",
    }
    if data is None:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(data, media_type="image/jpeg", headers=headers)


@public_router.post(
    path="/uploads",
    dependencies=[
        Depends(rate_limit_by_ip("share_upload", settings.rate_limit.SHARE_UPLOAD_IP))
    ],
    name="public:upload",
    summary="Drop a file into the shared folder: the name in the query, the file in the body; never overwrites",
    status_code=status.HTTP_202_ACCEPTED,
)
async def upload_public_file(
    params: Annotated[PublicUploadParams, Query()],
    request: Request,
    content_length: Annotated[FileSize | None, Header()] = None,
    share: Share = Depends(get_share),
    share_service: ShareService = Depends(get_service_share),
) -> ShareUploadResponse:
    return await share_service.upload(
        share, params.path, params.name, content_length, request.stream()
    )


@public_router.post(
    path="/archives",
    dependencies=[
        Depends(rate_limit_by_ip("share_archive", settings.rate_limit.SHARE_ARCHIVE_IP))
    ],
    name="public:archive",
    summary="Build an archive of the shared folder, a subfolder or a selection (paths relative to the link) in the background",
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_public_archive(
    data: PublicArchiveCreate,
    share: Share = Depends(get_share),
    share_service: ShareService = Depends(get_service_share),
) -> PublicArchiveResponse:
    return await share_service.archive(share, data.files, data.folders, data.format)


@public_router.get(
    path="/archives/{task_id}",
    name="public:archive-status",
    summary="State of an archive built through this link",
    status_code=status.HTTP_200_OK,
)
async def get_public_archive(
    task_id: UUID,
    share: Share = Depends(get_share),
    share_service: ShareService = Depends(get_service_share),
) -> PublicArchiveResponse:
    return await share_service.archive_status(share, task_id)


class SlottedFile(FileResponse):
    store: TaskStore
    link_id: UUID
    member: str

    async def __call__(self, scope, receive, send) -> None:
        async with self.store.slot("share_streams", self.link_id, self.member):
            await super().__call__(scope, receive, send)


@public_router.get(
    path="/archives/{task_id}/download",
    name="public:archive-download",
    summary="Download an archive built through this link (Range supported)",
    status_code=status.HTTP_200_OK,
    response_class=FileResponse,
)
async def download_public_archive(
    task_id: UUID,
    share: Share = Depends(get_share),
    share_service: ShareService = Depends(get_service_share),
    runtime: AppRuntime = Depends(get_runtime),
) -> FileResponse:
    member = await stream_slot(runtime, share)
    try:
        archive = await share_service.open_archive(share, task_id)
    except BaseException:
        await runtime.store.drop_slot("share_streams", share.link.id, member)
        raise
    response = archive_response(archive, SlottedFile)
    response.store, response.link_id, response.member = (
        runtime.store,
        share.link.id,
        member,
    )
    return response
