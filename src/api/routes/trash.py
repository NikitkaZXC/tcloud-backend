from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status

from src.api.dependencies import get_actor, rate_limit_telegram_write
from src.api.schemas import (
    TrashListParams,
    TrashListResponse,
    TrashPurgeResponse,
    TrashRestoreResponse,
)
from src.application.factory import get_service_trash
from src.application.schemas import Actor
from src.application.services import TrashService

router = APIRouter(prefix="/trash", tags=["Trash"])


@router.get(
    path="",
    name="trash:list",
    summary="Trash entries the caller may see, newest first",
    status_code=status.HTTP_200_OK,
)
async def list_trash(
    params: Annotated[TrashListParams, Query()],
    actor: Actor = Depends(get_actor),
    trash_service: TrashService = Depends(get_service_trash),
) -> TrashListResponse:
    return await trash_service.list(
        actor, params.storage_id, params.limit, params.offset
    )


@router.post(
    dependencies=[Depends(rate_limit_telegram_write)],
    path="/{entry_id}/restore",
    name="trash:restore",
    summary="Restore a trash entry to its original path",
    status_code=status.HTTP_200_OK,
)
async def restore_trash(
    entry_id: UUID,
    on_conflict: Literal["replace", "keep_both"] | None = None,
    actor: Actor = Depends(get_actor),
    trash_service: TrashService = Depends(get_service_trash),
) -> TrashRestoreResponse:
    return await trash_service.restore(actor, entry_id, on_conflict)


@router.delete(
    path="/{entry_id}",
    name="trash:purge",
    summary="Delete a trash entry forever (purged from Telegram in the background)",
    status_code=status.HTTP_200_OK,
)
async def purge_trash(
    entry_id: UUID,
    actor: Actor = Depends(get_actor),
    trash_service: TrashService = Depends(get_service_trash),
) -> TrashPurgeResponse:
    return await trash_service.purge(actor, entry_id)


@router.delete(
    path="",
    name="trash:empty",
    summary="Empty the trash of one storage or of every storage the caller owns",
    status_code=status.HTTP_200_OK,
)
async def empty_trash(
    storage_id: UUID | None = None,
    actor: Actor = Depends(get_actor),
    trash_service: TrashService = Depends(get_service_trash),
) -> TrashPurgeResponse:
    return await trash_service.empty(actor, storage_id)
