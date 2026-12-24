from uuid import UUID

from sqlalchemy import BigInteger, Boolean, ForeignKey, Index, Text, Uuid, text
from sqlalchemy.orm import Mapped, mapped_column

from src.infrastructure.database.base import Base
from src.infrastructure.database.mixins import (
    CreatedAtMixin,
    PrimaryKeyMixin,
    UpdatedAtMixin,
)


class StorageDB(PrimaryKeyMixin, CreatedAtMixin, UpdatedAtMixin, Base):
    __tablename__ = "storages"
    __table_args__ = (
        Index(
            "ux_storages_personal",
            "owner_id",
            unique=True,
            postgresql_where=text("personal"),
        ),
    )

    tg_chat_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False)
    owner_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), index=True
    )
    personal: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    dav_name: Mapped[str | None] = mapped_column(Text, unique=True)
