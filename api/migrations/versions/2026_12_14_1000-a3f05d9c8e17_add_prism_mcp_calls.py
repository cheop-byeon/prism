"""Add prism_mcp_calls

Revision ID: a3f05d9c8e17
Revises: e91c6b2f7a04
Create Date: 2026-12-14 10:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

import models

# revision identifiers, used by Alembic.
revision = "a3f05d9c8e17"
down_revision = "e91c6b2f7a04"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "prism_mcp_calls",
        sa.Column("id", models.types.StringUUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("account_id", models.types.StringUUID(), nullable=False),
        sa.Column("tool", sa.String(length=64), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("is_error", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("prism_mcp_calls_pkey")),
    )
    op.create_index("prism_mcp_calls_created_at_idx", "prism_mcp_calls", ["created_at"])


def downgrade():
    op.drop_index("prism_mcp_calls_created_at_idx", table_name="prism_mcp_calls")
    op.drop_table("prism_mcp_calls")
