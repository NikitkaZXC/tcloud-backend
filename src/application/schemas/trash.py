from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel


class TrashEntryServiceRead(BaseModel):
    id: UUID
    storage_id: UUID
    storage_name: str | None
    path: str
    name: str
    kind: Literal["file", "folder"]
    size: int
    files: int
    deleted_by: str | None
    deleted_at: datetime
    purge_at: datetime
    lost: bool
    lost_files: int


class TrashListServiceRead(BaseModel):
    items: list[TrashEntryServiceRead]
    total: int
    limit: int
    offset: int
    has_more: bool
    purging: int


class TrashRestoreServiceRead(BaseModel):
    path: str
    kind: Literal["file", "folder"]
    restored_files: int
    lost_files: int
    replaced: int
    renamed: int


class TrashPurgeServiceRead(BaseModel):
    entries: int
    files: int
