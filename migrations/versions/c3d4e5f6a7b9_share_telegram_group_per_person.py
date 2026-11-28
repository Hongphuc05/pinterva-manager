"""One Telegram group may serve the same person's accounts on several mother accounts.

Revision ID: c3d4e5f6a7b9
Revises: b2c3d4e5f6a8
Create Date: 2026-11-29
"""

import sqlalchemy as sa
from alembic import op

revision = "c3d4e5f6a7b9"
down_revision = "b2c3d4e5f6a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("uq_users_telegram_group_chat_id", table_name="users")
    op.create_index(
        "ix_users_telegram_group_chat_id",
        "users",
        ["telegram_group_chat_id"],
        postgresql_where=sa.text("telegram_group_chat_id IS NOT NULL"),
    )


def downgrade() -> None:
    # Fails while a group is shared by several accounts: clear the extra bindings first.
    op.drop_index("ix_users_telegram_group_chat_id", table_name="users")
    op.create_index(
        "uq_users_telegram_group_chat_id",
        "users",
        ["telegram_group_chat_id"],
        unique=True,
        postgresql_where=sa.text("telegram_group_chat_id IS NOT NULL"),
    )
