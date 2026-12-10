from uuid import UUID

from pydantic import BaseModel


class DriveServiceRead(BaseModel):
    storage_id: UUID
    title: str
    name: str
    url: str
    login: str
    has_password: bool


class DrivePasswordServiceRead(BaseModel):
    storage_id: UUID
    login: str
    password: str
