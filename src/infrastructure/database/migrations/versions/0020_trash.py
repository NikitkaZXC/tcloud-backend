"""trash: soft-deleted files and folders kept in trash_entries until purge

Revision ID: 0020
Revises: 0019
"""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

LIVE = sa.text("trash_id IS NULL")
TRASHED = sa.text("trash_id IS NOT NULL")


def upgrade() -> None:
    op.create_table(
        "trash_entries",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column(
            "created_at",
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
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("size", sa.BigInteger, nullable=False),
        sa.Column("files", sa.Integer, nullable=False),
        sa.Column(
            "deleted_by", sa.Uuid, sa.ForeignKey("users.id", ondelete="SET NULL")
        ),
        sa.Column("purge_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_trash_entries_storage", "trash_entries", ["storage_id", "created_at"]
    )
    op.create_index("ix_trash_entries_created_at", "trash_entries", ["created_at"])
    op.create_index("ix_trash_entries_purge_at", "trash_entries", ["purge_at"])
    op.create_index("ix_trash_entries_deleted_by", "trash_entries", ["deleted_by"])
    for table in ("files", "folders"):
        op.add_column(
            table,
            sa.Column(
                "trash_id",
                sa.Uuid,
                sa.ForeignKey("trash_entries.id", ondelete="CASCADE"),
            ),
        )
        op.create_index(
            f"ix_{table}_trash", table, ["trash_id"], postgresql_where=TRASHED
        )
    op.drop_constraint("files_storage_id_folder_path_name_key", "files")
    op.create_index(
        "ux_files_path",
        "files",
        ["storage_id", "folder_path", "name"],
        unique=True,
        postgresql_where=LIVE,
    )
    op.drop_constraint("folders_storage_id_path_key", "folders")
    op.create_index(
        "ux_folders_path",
        "folders",
        ["storage_id", "path"],
        unique=True,
        postgresql_where=LIVE,
    )


def downgrade() -> None:
    op.execute("DELETE FROM files WHERE trash_id IS NOT NULL")
    op.execute("DELETE FROM folders WHERE trash_id IS NOT NULL")
    op.drop_index("ux_folders_path", "folders")
    op.create_unique_constraint(
        "folders_storage_id_path_key", "folders", ["storage_id", "path"]
    )
    op.drop_index("ux_files_path", "files")
    op.create_unique_constraint(
        "files_storage_id_folder_path_name_key",
        "files",
        ["storage_id", "folder_path", "name"],
    )
    for table in ("files", "folders"):
        op.drop_index(f"ix_{table}_trash", table)
        op.drop_column(table, "trash_id")
    op.drop_table("trash_entries")
