from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from src.api.schemas.base import RequestBody
from src.api.schemas.folder import LIST_LIMIT_MAX
from src.application.schemas import (
    AccessEntryServiceRead,
    PublicArchiveServiceRead,
    PublicListingServiceRead,
    PublicShareServiceRead,
    ShareCloseServiceRead,
    ShareCreatedServiceRead,
    ShareServiceRead,
    ShareUploadServiceRead,
)
from src.infrastructure.enums import ArchiveFormat
from src.utilities.formatters import FileSize, TcloudPath

ShareLabel = Annotated[str, Field(min_length=1, max_length=200)]
SharePassword = Annotated[str, Field(min_length=8, max_length=256)]
UnlockPassword = Annotated[str, Field(min_length=1, max_length=256)]


class ShareLimits(RequestBody):
    label: ShareLabel | None = None
    password: SharePassword | None = None
    expires_at: AwareDatetime | None = None
    max_file_size: FileSize | None = None
    max_upload_bytes: FileSize | None = None

    @field_validator("expires_at")
    @classmethod
    def check_future(cls, value: datetime | None) -> datetime | None:
        if value is not None and value <= datetime.now(UTC):
            raise ValueError("expires_at must be in the future")
        return value


class ShareTarget(RequestBody):
    path: TcloudPath | None = None
    file_id: UUID | None = None

    @model_validator(mode="after")
    def check_one(self):
        if (self.path is None) == (self.file_id is None):
            raise ValueError("give path or file_id")
        return self


class ShareCreate(ShareLimits, ShareTarget):
    can_read: bool = True
    can_upload: bool = False


class ShareUpdate(ShareLimits):
    pass


class ShareClose(ShareTarget):
    pass


class ShareUnlock(RequestBody):
    password: UnlockPassword


class AccessEntryResponse(AccessEntryServiceRead):
    pass


class ShareResponse(ShareServiceRead):
    pass


class ShareCreatedResponse(ShareCreatedServiceRead):
    pass


class ShareCloseResponse(ShareCloseServiceRead):
    pass


class PublicListParams(BaseModel):
    path: str | None = Field(None, max_length=1024)
    sort_by: Literal["name", "modified", "uploaded", "type", "size"] | None = None
    sort_order: Literal["asc", "desc"] | None = None
    folders_first: bool | None = None
    lang: Literal["ru", "en"] | None = None
    limit: int = Field(20, ge=1, le=LIST_LIMIT_MAX)
    cursor: str | None = Field(None, max_length=4096)


class PublicUploadParams(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    path: str | None = Field(None, max_length=1024)


class PublicShareResponse(PublicShareServiceRead):
    pass


class PublicListingResponse(PublicListingServiceRead):
    pass


class ShareUploadResponse(ShareUploadServiceRead):
    pass


class PublicArchiveCreate(RequestBody):
    files: list[UUID] = Field(default_factory=list)
    folders: list[Annotated[str, Field(max_length=1024)]] = Field(default_factory=list)
    format: ArchiveFormat | None = None


class PublicArchiveResponse(PublicArchiveServiceRead):
    pass
