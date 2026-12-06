"""share_links: public links to a storage, folder or file

Revision ID: 0017
Revises: 0016
"""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "share_links",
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
            "storage_id",
            sa.Uuid,
            sa.ForeignKey("storages.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "folder_id", sa.Uuid, sa.ForeignKey("folders.id", ondelete="CASCADE")
        ),
        sa.Column("file_id", sa.Uuid, sa.ForeignKey("files.id", ondelete="CASCADE")),
        sa.Column(
            "created_by",
            sa.Uuid,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.Text, nullable=False, unique=True),
        sa.Column("label", sa.Text),
        sa.Column("can_read", sa.Boolean, nullable=False),
        sa.Column("can_upload", sa.Boolean, nullable=False),
        sa.Column("password_hash", sa.Text),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("max_downloads", sa.Integer),
        sa.Column(
            "downloads", sa.Integer, server_default=sa.text("0"), nullable=False
        ),
        sa.Column("max_file_size", sa.BigInteger),
        sa.Column("max_upload_bytes", sa.BigInteger),
        sa.Column(
            "uploaded_bytes",
            sa.BigInteger,
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.CheckConstraint("can_read OR can_upload", name="ck_share_links_mode"),
        sa.CheckConstraint(
            "folder_id IS NULL OR file_id IS NULL", name="ck_share_links_target"
        ),
        sa.CheckConstraint(
            "file_id IS NULL OR NOT can_upload", name="ck_share_links_file_read"
        ),
    )
    for column in ("storage_id", "folder_id", "file_id", "created_by"):
        op.create_index(f"ix_share_links_{column}", "share_links", [column])


def downgrade() -> None:
    op.drop_table("share_links")
