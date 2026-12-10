from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, Integer, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.database.base import Base
from src.infrastructure.database.mixins import CreatedAtMixin, PrimaryKeyMixin


class TrashEntryDB(PrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "trash_entries"
    __table_args__ = (
        Index("ix_trash_entries_storage", "storage_id", "created_at"),
        Index("ix_trash_entries_created_at", "created_at"),
        Index("ix_trash_entries_purge_at", "purge_at"),
    )

    storage_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("storages.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    files: Mapped[int] = mapped_column(Integer, nullable=False)
    deleted_by: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    purge_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
