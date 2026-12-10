from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from src.application.schemas.task import TaskArchiveServiceRead, TaskServiceRead
from src.infrastructure.database.models import FileDB, ShareLinkDB
from src.utilities.parsers import join_path

ShareKind = Literal["storage", "folder", "file"]
AccessMark = Literal["self", "inside"]
AccessRelation = Literal["self", "inside", "above"]


class AccessServiceRead(BaseModel):
    people: AccessMark | None
    links: AccessMark | None


class ShareServiceCreate(BaseModel):
    path: str | None = None
    file_id: UUID | None = None
    label: str | None = None
    can_read: bool = True
    can_upload: bool = False
    password: str | None = None
    expires_at: datetime | None = None
    max_file_size: int | None = None
    max_upload_bytes: int | None = None


class ShareServiceUpdate(BaseModel):
    label: str | None = None
    password: str | None = None
    expires_at: datetime | None = None
    max_file_size: int | None = None
    max_upload_bytes: int | None = None


class ShareServiceRead(BaseModel):
    id: UUID
    storage_id: UUID
    kind: ShareKind
    path: str
    folder_id: UUID | None
    file_id: UUID | None
    label: str | None
    can_read: bool
    can_upload: bool
    has_password: bool
    expires_at: datetime | None
    max_file_size: int | None
    max_upload_bytes: int | None
    uploaded_bytes: int
    created_by: UUID
    creator_login: str
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_row(
        cls,
        link: ShareLinkDB,
        folder: str | None,
        file_folder: str | None,
        file_name: str | None,
        login: str,
    ) -> "ShareServiceRead":
        return cls(
            id=link.id,
            storage_id=link.storage_id,
            kind="file" if link.file_id else "folder" if link.folder_id else "storage",
            path=(
                join_path(link.storage_id, file_folder or "", file_name)
                if link.file_id
                else join_path(link.storage_id, folder or "")
            ),
            folder_id=link.folder_id,
            file_id=link.file_id,
            label=link.label,
            can_read=link.can_read,
            can_upload=link.can_upload,
            has_password=link.password_hash is not None,
            expires_at=link.expires_at,
            max_file_size=link.max_file_size,
            max_upload_bytes=link.max_upload_bytes,
            uploaded_bytes=link.uploaded_bytes,
            created_by=link.created_by,
            creator_login=login,
            created_at=link.created_at,
            updated_at=link.updated_at,
        )


class AccessUserServiceRead(BaseModel):
    id: UUID
    login: str


class AccessInvitationServiceRead(BaseModel):
    id: UUID
    login: str
    expires_at: datetime


class AccessEntryServiceRead(BaseModel):
    kind: Literal["user", "link", "invitation"]
    id: UUID
    type: ShareKind
    path: str
    relative: str
    folder_id: UUID | None
    file_id: UUID | None
    relation: AccessRelation
    recursive: bool
    can_read: bool
    can_upload: bool
    can_delete: bool
    user: AccessUserServiceRead | None
    link: ShareServiceRead | None
    invitation: AccessInvitationServiceRead | None = None


class ShareCreatedServiceRead(ShareServiceRead):
    token: str
    url: str


class ShareCloseServiceRead(BaseModel):
    links: int
    grants: int


class PublicFileServiceRead(BaseModel):
    type: Literal["file"] = "file"
    id: UUID
    name: str
    size: int
    mime: str
    kind: str
    width: int | None
    height: int | None
    duration: float | None
    encrypted: bool
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_db(cls, file: FileDB) -> "PublicFileServiceRead":
        return cls(
            id=file.id,
            name=file.name,
            size=file.size,
            mime=file.mime,
            kind=file.kind,
            width=file.width,
            height=file.height,
            duration=file.duration,
            encrypted=file.encryption_header is not None,
            created_at=file.created_at,
            updated_at=file.updated_at,
        )


class PublicFolderServiceRead(BaseModel):
    type: Literal["folder"] = "folder"
    id: UUID
    name: str
    path: str
    size: int
    files: int
    created_at: datetime
    updated_at: datetime


class PublicListingServiceRead(BaseModel):
    path: str
    size: int | None
    total_files: int | None
    total_folders: int | None
    direct_files: int | None
    items: list[
        Annotated[
            PublicFolderServiceRead | PublicFileServiceRead,
            Field(discriminator="type"),
        ]
    ]
    next_cursor: str | None


class PublicShareServiceRead(BaseModel):
    kind: ShareKind
    name: str
    can_read: bool
    can_upload: bool
    expires_at: datetime | None
    max_file_size: int
    upload_bytes_left: int | None
    file: PublicFileServiceRead | None


class ShareUploadServiceRead(BaseModel):
    status: Literal["accepted"] = "accepted"
    size: int


class PublicArchiveServiceRead(BaseModel):
    id: UUID
    status: str
    stage: str
    progress: float | None
    queue_position: int | None
    error: dict | None
    archive: TaskArchiveServiceRead | None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_task(cls, task: TaskServiceRead) -> "PublicArchiveServiceRead":
        return cls(**task.model_dump(include=set(cls.model_fields)))
