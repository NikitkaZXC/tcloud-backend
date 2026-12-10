"""webdav: per-user drive passwords and stable drive names of storages

Revision ID: 0021
Revises: 0020
"""

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("storages", sa.Column("dav_name", sa.Text))
    op.create_unique_constraint("storages_dav_name_key", "storages", ["dav_name"])
    op.create_table(
        "webdav_credentials",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.Uuid,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "storage_id",
            sa.Uuid,
            sa.ForeignKey("storages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("secret", sa.LargeBinary, nullable=False),
        sa.UniqueConstraint("user_id", "storage_id"),
    )
    op.create_index(
        "ix_webdav_credentials_storage_id", "webdav_credentials", ["storage_id"]
    )


def downgrade() -> None:
    op.drop_table("webdav_credentials")
    op.drop_constraint("storages_dav_name_key", "storages")
    op.drop_column("storages", "dav_name")
