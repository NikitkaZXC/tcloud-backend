"""storages.personal: one personal storage per account

Revision ID: 0022
Revises: 0021
"""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "storages",
        sa.Column(
            "personal", sa.Boolean, nullable=False, server_default=sa.text("false")
        ),
    )
    op.execute(
        "UPDATE storages SET personal = true WHERE id IN ("
        "SELECT DISTINCT ON (storages.owner_id) storages.id FROM storages "
        "JOIN users ON users.id = storages.owner_id AND users.role = 'user' "
        "ORDER BY storages.owner_id, storages.created_at, storages.id)"
    )
    op.create_index(
        "ux_storages_personal",
        "storages",
        ["owner_id"],
        unique=True,
        postgresql_where=sa.text("personal"),
    )


def downgrade() -> None:
    op.drop_index("ux_storages_personal", "storages")
    op.drop_column("storages", "personal")
