"""Add ietf_announcements and ietf_announcement_optouts

Revision ID: b7e2d4a91c35
Revises: 9c3a8a561fcc
Create Date: 2026-12-13 10:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

import models

# revision identifiers, used by Alembic.
revision = "b7e2d4a91c35"
down_revision = "9c3a8a561fcc"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "ietf_announcements",
        sa.Column("id", models.types.StringUUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("sent_by_account_id", models.types.StringUUID(), nullable=False),
        sa.Column("recipient_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("sent_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("failed_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.PrimaryKeyConstraint("id", name=op.f("ietf_announcements_pkey")),
    )
    op.create_index("ietf_announcements_created_at_idx", "ietf_announcements", ["created_at"])
    op.create_table(
        "ietf_announcement_optouts",
        sa.Column("id", models.types.StringUUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("account_id", models.types.StringUUID(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("ietf_announcement_optouts_pkey")),
        sa.UniqueConstraint("account_id", name="ietf_announcement_optouts_account_id_key"),
    )


def downgrade():
    op.drop_table("ietf_announcement_optouts")
    op.drop_index("ietf_announcements_created_at_idx", table_name="ietf_announcements")
    op.drop_table("ietf_announcements")
