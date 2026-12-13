"""Add prism_access_tokens

Revision ID: d4e8a17c3b52
Revises: 9c3a8a561fcc
Create Date: 2026-12-13 12:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

import models

# revision identifiers, used by Alembic.
revision = "d4e8a17c3b52"
down_revision = "9c3a8a561fcc"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "prism_access_tokens",
        sa.Column("id", models.types.StringUUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("account_id", models.types.StringUUID(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("last_four", sa.String(length=4), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("expiry_reminder_sent_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("prism_access_tokens_pkey")),
        sa.UniqueConstraint("token_hash", name="prism_access_tokens_token_hash_key"),
    )
    op.create_index("prism_access_tokens_account_id_idx", "prism_access_tokens", ["account_id"])


def downgrade():
    op.drop_index("prism_access_tokens_account_id_idx", table_name="prism_access_tokens")
    op.drop_table("prism_access_tokens")
