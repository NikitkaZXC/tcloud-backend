"""users.pending, case-insensitive logins, storages.owner_id

Revision ID: 0016
Revises: 0015
"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    clashes = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT string_agg(login, ', ' ORDER BY login) FROM users "
                "GROUP BY lower(login) HAVING count(*) > 1"
            )
        )
        .scalars()
        .all()
    )
    if clashes:
        raise RuntimeError(
            "logins become case-insensitive, rename or delete users so that these "
            "differ by more than case: " + "; ".join(clashes)
        )
    op.add_column(
        "users",
        sa.Column(
            "pending", sa.Boolean, nullable=False, server_default=sa.text("false")
        ),
    )
    op.drop_constraint("users_login_key", "users", type_="unique")
    op.create_index(
        "ux_users_login_lower", "users", [sa.text("lower(login)")], unique=True
    )
    op.create_index(
        "ix_users_pending",
        "users",
        ["created_at"],
        postgresql_where=sa.text("pending"),
    )
    op.add_column(
        "storages",
        sa.Column(
            "owner_id",
            sa.Uuid,
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_storages_owner_id", "storages", ["owner_id"])


def downgrade() -> None:
    op.drop_index("ix_storages_owner_id", "storages")
    op.drop_column("storages", "owner_id")
    op.drop_index("ix_users_pending", "users")
    op.drop_index("ux_users_login_lower", "users")
    op.create_unique_constraint("users_login_key", "users", ["login"])
    op.drop_column("users", "pending")
