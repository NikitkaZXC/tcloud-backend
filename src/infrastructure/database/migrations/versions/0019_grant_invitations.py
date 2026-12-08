"""grant_invitations: folder grants offered by login, accepted by the invitee

Revision ID: 0019
Revises: 0018
"""

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "grant_invitations",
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
        sa.Column("path", sa.Text, nullable=False),
        sa.Column("login", sa.Text, nullable=False),
        sa.Column("user_id", sa.Uuid, sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column(
            "invited_by",
            sa.Uuid,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("recursive", sa.Boolean, nullable=False),
        sa.Column("can_read", sa.Boolean, nullable=False),
        sa.Column("can_upload", sa.Boolean, nullable=False),
        sa.Column("can_delete", sa.Boolean, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("storage_id", "path", "login"),
    )
    for column in ("user_id", "invited_by"):
        op.create_index(
            f"ix_grant_invitations_{column}", "grant_invitations", [column]
        )


def downgrade() -> None:
    op.drop_table("grant_invitations")
