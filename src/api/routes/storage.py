from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response, status

from src.api.dependencies import (
    get_actor,
    rate_limit_by_user,
    rate_limit_telegram_write,
)
from src.api.schemas import (
    StorageActivityResponse,
    StorageCreate,
    StorageGrantCreate,
    StorageGrantResponse,
    StorageResponse,
    StorageUpdate,
)
from src.application.factory import get_service_grant, get_service_storage
from src.application.schemas import (
    Actor,
    GrantServiceCreate,
    StorageServiceCreate,
    StorageServiceUpdate,
)
from src.application.services import GrantService, StorageService
from src.config import settings

router = APIRouter(prefix="/storages", tags=["Storages"])


@router.post(
    path="",
    dependencies=[
        Depends(
            rate_limit_by_user(
                "storage_create", settings.rate_limit.STORAGE_CREATE_USER
            )
        )
    ],
    name="storages:create",
    summary="Create a private Telegram channel as a storage",
    status_code=status.HTTP_201_CREATED,
)
async def create_storage(
    data: StorageCreate,
    actor: Actor = Depends(get_actor),
    storage_service: StorageService = Depends(get_service_storage),
) -> StorageResponse:
    return await storage_service.create(
        actor, StorageServiceCreate.model_validate(data.model_dump())
    )


@router.get(
    path="",
    name="storages:list",
    summary="List storages",
    status_code=status.HTTP_200_OK,
)
async def get_storages(
    actor: Actor = Depends(get_actor),
    storage_service: StorageService = Depends(get_service_storage),
) -> list[StorageResponse]:
    return await storage_service.get_all(actor)


@router.get(
    path="/activity",
    name="storages:activity",
    summary="Which storages are being read or written now, for the read/write LEDs",
    status_code=status.HTTP_200_OK,
)
async def get_activity(
    actor: Actor = Depends(get_actor),
    storage_service: StorageService = Depends(get_service_storage),
) -> list[StorageActivityResponse]:
    return await storage_service.activity(actor)


@router.get(
    path="/{storage_id}",
    name="storages:get",
    summary="Storage with file count and total size",
    status_code=status.HTTP_200_OK,
)
async def get_storage(
    storage_id: UUID,
    actor: Actor = Depends(get_actor),
    storage_service: StorageService = Depends(get_service_storage),
) -> StorageResponse:
    return await storage_service.get(actor, storage_id)


@router.patch(
    dependencies=[Depends(rate_limit_telegram_write)],
    path="/{storage_id}",
    name="storages:update",
    summary="Rename a storage or change its description in Telegram",
    status_code=status.HTTP_200_OK,
)
async def update_storage(
    storage_id: UUID,
    data: StorageUpdate,
    actor: Actor = Depends(get_actor),
    storage_service: StorageService = Depends(get_service_storage),
) -> StorageResponse:
    update = StorageServiceUpdate.model_validate(data.model_dump(exclude_unset=True))
    return await storage_service.update(actor, storage_id, update)


@router.delete(
    dependencies=[Depends(rate_limit_telegram_write)],
    path="/{storage_id}",
    name="storages:delete",
    summary="Delete a storage with its files: the channel too, unless keep_channel",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_storage(
    storage_id: UUID,
    keep_channel: bool = False,
    actor: Actor = Depends(get_actor),
    storage_service: StorageService = Depends(get_service_storage),
) -> None:
    await storage_service.delete(actor, storage_id, keep_channel)


@router.put(
    dependencies=[Depends(rate_limit_telegram_write)],
    path="/{storage_id}/photo",
    name="storages:set-photo",
    summary="Set the channel photo (request body is the image)",
    status_code=status.HTTP_200_OK,
)
async def set_photo(
    storage_id: UUID,
    request: Request,
    actor: Actor = Depends(get_actor),
    storage_service: StorageService = Depends(get_service_storage),
) -> StorageResponse:
    return await storage_service.set_photo(actor, storage_id, request.stream())


@router.delete(
    dependencies=[Depends(rate_limit_telegram_write)],
    path="/{storage_id}/photo",
    name="storages:delete-photo",
    summary="Remove the channel photo",
    status_code=status.HTTP_200_OK,
)
async def delete_photo(
    storage_id: UUID,
    actor: Actor = Depends(get_actor),
    storage_service: StorageService = Depends(get_service_storage),
) -> StorageResponse:
    return await storage_service.delete_photo(actor, storage_id)


@router.get(
    path="/{storage_id}/photo",
    name="storages:get-photo",
    summary="Channel photo from Telegram, cached in Redis, ETag revalidation",
    status_code=status.HTTP_200_OK,
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}}}, 304: {}},
)
async def get_photo(
    storage_id: UUID,
    if_none_match: str | None = Header(None, alias="if-none-match"),
    actor: Actor = Depends(get_actor),
    storage_service: StorageService = Depends(get_service_storage),
) -> Response:
    tag, data = await storage_service.get_photo(actor, storage_id, if_none_match)
    headers = {"ETag": tag, "Cache-Control": "private, no-cache"}
    if data is None:
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    return Response(data, media_type="image/jpeg", headers=headers)


@router.get(
    path="/{storage_id}/grants",
    name="storages:grants",
    summary="Folder grants in a storage (owner, admin)",
    status_code=status.HTTP_200_OK,
)
async def get_storage_grants(
    storage_id: UUID,
    actor: Actor = Depends(get_actor),
    grant_service: GrantService = Depends(get_service_grant),
) -> list[StorageGrantResponse]:
    return await grant_service.storage_grants(actor, storage_id)


@router.put(
    path="/{storage_id}/grants",
    name="storages:grant",
    summary="Grant a user (by login) access to a folder of the storage (owner, admin)",
    status_code=status.HTTP_200_OK,
)
async def put_storage_grant(
    storage_id: UUID,
    data: StorageGrantCreate,
    actor: Actor = Depends(get_actor),
    grant_service: GrantService = Depends(get_service_grant),
) -> StorageGrantResponse:
    return await grant_service.put_storage_grant(
        actor,
        storage_id,
        data.login,
        GrantServiceCreate.model_validate(data.model_dump(exclude={"login"})),
    )


@router.delete(
    path="/{storage_id}/grants/{grant_id}",
    name="storages:revoke-grant",
    summary="Take a folder grant of the storage away (owner, admin)",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_storage_grant(
    storage_id: UUID,
    grant_id: UUID,
    actor: Actor = Depends(get_actor),
    grant_service: GrantService = Depends(get_service_grant),
) -> None:
    await grant_service.delete_storage_grant(actor, storage_id, grant_id)
