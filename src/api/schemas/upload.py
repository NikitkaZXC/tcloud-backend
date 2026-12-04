from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from src.api.schemas.base import RequestBody
from src.application.schemas import (
    BatchServiceRead,
    TaskClearServiceRead,
    TaskCountsServiceRead,
    TaskListServiceRead,
    TaskServiceRead,
    TorrentServiceRead,
    TorrentStartServiceRead,
    UploadSessionServiceRead,
)
from src.utilities.formatters import (
    FileSize,
    OnConflict,
    Priority,
    SendAs,
    TcloudPath,
)

BATCH_MAX = 100


class UploadParams(BaseModel):
    path: TcloudPath
    send_as: SendAs | None = None
    on_conflict: OnConflict | None = None
    priority: Priority | None = None
    allow_unscannable: bool | None = None
    skip_scan: bool = False
    encrypt: bool | None = None
    callback_url: str | None = None


class UploadSessionParams(UploadParams):
    size: FileSize


class UploadSessionResponse(UploadSessionServiceRead):
    pass


class UrlUploadCreate(UploadParams, RequestBody):
    url: str
    size: FileSize | None = None


class BatchCreate(RequestBody):
    items: list[UrlUploadCreate] = Field(min_length=1, max_length=BATCH_MAX)


class TaskListParams(BaseModel):
    batch_id: UUID | None = None
    ids: list[UUID] = Field([], max_length=BATCH_MAX)

    @model_validator(mode="after")
    def check_one(self) -> "TaskListParams":
        if bool(self.batch_id) == bool(self.ids):
            raise ValueError("give batch_id or ids")
        return self


class TaskClearParams(BaseModel):
    status: list[Literal["failed", "cancelled", "done"]] = Field(min_length=1)
    all_users: bool = False


class TaskClearResponse(TaskClearServiceRead):
    pass


class TaskCountsResponse(TaskCountsServiceRead):
    pass


class PriorityUpdate(RequestBody):
    priority: Priority


class TaskResponse(TaskServiceRead):
    pass


class TaskListResponse(TaskListServiceRead):
    pass


class BatchResponse(BatchServiceRead):
    pass


class MagnetCreate(RequestBody):
    magnet: str = Field(min_length=1, max_length=8192)


class TorrentStart(RequestBody):
    path: TcloudPath
    files: list[int] | None = Field(None, min_length=1, max_length=10000)
    send_as: SendAs | None = None
    on_conflict: OnConflict | None = None
    priority: Priority | None = None
    allow_unscannable: bool | None = None
    skip_scan: bool = False
    encrypt: bool | None = None
    callback_url: str | None = None


class TorrentResponse(TorrentServiceRead):
    pass


class TorrentStartResponse(TorrentStartServiceRead):
    pass
