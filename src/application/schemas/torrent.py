from pydantic import BaseModel

from src.application.schemas.task import BatchItemServiceRead, TaskServiceRead


class TorrentFileServiceRead(BaseModel):
    index: int
    path: str | None
    size: int
    skipped: str | None = None


class TorrentServiceRead(BaseModel):
    task: TaskServiceRead
    files: list[TorrentFileServiceRead] | None


class TorrentStartServiceCreate(BaseModel):
    path: str
    files: list[int] | None = None
    send_as: str | None = None
    on_conflict: str | None = None
    priority: str | None = None
    allow_unscannable: bool | None = None
    skip_scan: bool = False
    encrypt: bool | None = None
    callback_url: str | None = None


class TorrentStartServiceRead(BaseModel):
    task: TaskServiceRead
    items: list[BatchItemServiceRead]
