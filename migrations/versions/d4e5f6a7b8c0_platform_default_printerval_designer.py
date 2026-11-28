"""Each mother account names its own default Printerval Designer.

Revision ID: d4e5f6a7b8c0
Revises: c3d4e5f6a7b9
Create Date: 2026-11-29
"""

import sqlalchemy as sa
from alembic import op

revision = "d4e5f6a7b8c0"
down_revision = "c3d4e5f6a7b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("platforms", sa.Column("default_printerval_designer", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("platforms", "default_printerval_designer")
