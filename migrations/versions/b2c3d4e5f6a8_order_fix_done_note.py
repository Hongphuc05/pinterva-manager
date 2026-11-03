"""orders.fix_done_note: "Đã sửa gì", which Printerval requires to take a job out of Fix

Revision ID: b2c3d4e5f6a8
Revises: a1b2c3d4e5f7
Create Date: 2026-11-03
"""

import sqlalchemy as sa
from alembic import op

revision = "b2c3d4e5f6a8"
down_revision = "a1b2c3d4e5f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("fix_done_note", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "fix_done_note")
