"""Add prism_answer_votes

Revision ID: c4a9e2f71b35
Revises: b81e4c7d2a90
Create Date: 2026-12-14 16:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

import models

# revision identifiers, used by Alembic.
revision = "c4a9e2f71b35"
down_revision = "b81e4c7d2a90"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "prism_answer_votes",
        sa.Column("id", models.types.StringUUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("conversation_id", models.types.StringUUID(), nullable=False),
        sa.Column("account_id", models.types.StringUUID(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("prism_answer_votes_pkey")),
        sa.UniqueConstraint("conversation_id", "account_id", name="prism_answer_votes_conversation_account_key"),
    )
    op.create_index("prism_answer_votes_conversation_id_idx", "prism_answer_votes", ["conversation_id"])


def downgrade():
    op.drop_index("prism_answer_votes_conversation_id_idx", table_name="prism_answer_votes")
    op.drop_table("prism_answer_votes")
