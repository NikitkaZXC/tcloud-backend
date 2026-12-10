import re
import secrets
import unicodedata
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.infrastructure.database.models import StorageDB
from src.infrastructure.database.repositories import (
    StorageRepository,
    WebdavRepository,
)
from src.infrastructure.security import seal_secret

NAME_MAX = 64
NAME_TRIES = 50


def secret_context(user_id: UUID, storage_id: UUID) -> str:
    return f"webdav:{user_id}:{storage_id}"


def new_password() -> str:
    return secrets.token_urlsafe(24)


async def issue_password(
    session: AsyncSession, user_id: UUID, storage_id: UUID, replace: bool = False
) -> str | None:
    if settings.app.encryption_key is None:
        return None
    password = new_password()
    secret = seal_secret(password.encode(), secret_context(user_id, storage_id))
    await WebdavRepository(session).save(user_id, storage_id, secret, replace)
    return password


def slug(title: str) -> str:
    text = unicodedata.normalize("NFC", title).lower()
    text = re.sub(r"[^\w.-]+", "-", text).strip("-.")
    return text[:NAME_MAX].strip("-.") or "storage"


async def assign_name(session: AsyncSession, storage: StorageDB, title: str) -> str:
    if storage.dav_name:
        return storage.dav_name
    base = slug(title)
    candidates = [base, *(f"{base}-{index}" for index in range(2, NAME_TRIES))]
    taken = await StorageRepository(session).taken_dav_names(candidates)
    storage.dav_name = next(
        (name for name in candidates if name not in taken),
        f"{base}-{secrets.token_hex(4)}",
    )
    await session.flush()
    return storage.dav_name
