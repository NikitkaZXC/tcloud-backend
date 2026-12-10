from uuid import UUID

from pydantic import BaseModel, Field

from src.application.schemas import (
    TrashListServiceRead,
    TrashPurgeServiceRead,
    TrashRestoreServiceRead,
)

TRASH_LIMIT_MAX = 200


class TrashListParams(BaseModel):
    storage_id: UUID | None = None
    limit: int = Field(50, ge=1, le=TRASH_LIMIT_MAX)
    offset: int = Field(0, ge=0)


class TrashListResponse(TrashListServiceRead):
    pass


class TrashRestoreResponse(TrashRestoreServiceRead):
    pass


class TrashPurgeResponse(TrashPurgeServiceRead):
    pass
