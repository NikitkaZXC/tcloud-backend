"""users.settings: removed themes become dark or light

Revision ID: 0023
Revises: 0022
"""

from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE users SET settings = jsonb_set(settings, '{interface,theme}', "
        "CASE WHEN settings->'interface'->>'theme' IN ('lavender', 'clay') "
        "THEN '\"light\"'::jsonb ELSE '\"dark\"'::jsonb END) "
        "WHERE settings->'interface'->>'theme' "
        "IN ('sunset', 'navy', 'lavender', 'clay')"
    )


def downgrade() -> None:
    pass
