from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from src.api.schemas.base import RequestBody
from src.application.schemas import (
    ApiKeyServiceRead,
    GrantServiceRead,
    InvitationServiceRead,
    SettingsServiceRead,
    StorageGrantServiceRead,
    UserServiceRead,
    UserSessionServiceRead,
)
from src.utilities.formatters import (
    ApiKeyName,
    ManagedRole,
    Password,
    TcloudPath,
    UserLogin,
    UserPassword,
)


class SignIn(RequestBody):
    login: str = Field(min_length=1, max_length=64)
    password: Password


class Register(RequestBody):
    login: UserLogin
    password: UserPassword
    challenge: str = Field(min_length=1, max_length=256)
    solution: str = Field(min_length=1, max_length=64)


class RegisterChallengeResponse(BaseModel):
    challenge: str
    difficulty: int
    expires_at: datetime


class RegisterResponse(BaseModel):
    status: Literal["pending"] = "pending"


class PasswordChange(RequestBody):
    current_password: Password
    new_password: UserPassword


class UserApprove(RequestBody):
    can_share: bool = False


class UserCreate(RequestBody):
    login: UserLogin
    password: UserPassword
    role: ManagedRole = "user"


class UserUpdate(RequestBody):
    role: ManagedRole | None = None
    blocked: bool | None = None
    can_share: bool | None = None
    password: UserPassword | None = None


class GrantCreate(RequestBody):
    path: TcloudPath
    recursive: bool = True
    can_read: bool = True
    can_upload: bool = False
    can_delete: bool = False


class StorageGrantCreate(GrantCreate):
    login: UserLogin


class ApiKeyCreate(RequestBody):
    name: ApiKeyName


class UserResponse(UserServiceRead):
    pass


class MeResponse(UserServiceRead):
    grants: list[GrantServiceRead]
    settings: SettingsServiceRead


class UserSessionResponse(UserSessionServiceRead):
    pass


class SessionsRevokedResponse(BaseModel):
    revoked: int


class GrantResponse(GrantServiceRead):
    pass


class StorageGrantResponse(StorageGrantServiceRead):
    pass


class InvitationResponse(InvitationServiceRead):
    pass


class GrantRightsUpdate(RequestBody):
    recursive: bool | None = None
    can_read: bool | None = None
    can_upload: bool | None = None
    can_delete: bool | None = None


class ApiKeyResponse(ApiKeyServiceRead):
    pass
