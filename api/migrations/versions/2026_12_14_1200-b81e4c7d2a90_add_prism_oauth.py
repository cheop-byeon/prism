"""Add Prism OAuth tables

Revision ID: b81e4c7d2a90
Revises: a3f05d9c8e17
Create Date: 2026-12-14 12:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

import models

# revision identifiers, used by Alembic.
revision = "b81e4c7d2a90"
down_revision = "a3f05d9c8e17"
branch_labels = None
depends_on = None


def _timestamps():
    return [
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
    ]


def upgrade():
    op.create_table(
        "prism_oauth_clients",
        sa.Column("id", models.types.StringUUID(), nullable=False),
        *_timestamps(),
        sa.Column("client_name", sa.String(length=100), nullable=False),
        sa.Column("redirect_uris", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("prism_oauth_clients_pkey")),
    )
    op.create_table(
        "prism_oauth_codes",
        sa.Column("id", models.types.StringUUID(), nullable=False),
        *_timestamps(),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("client_id", models.types.StringUUID(), nullable=False),
        sa.Column("account_id", models.types.StringUUID(), nullable=False),
        sa.Column("redirect_uri", sa.Text(), nullable=False),
        sa.Column("code_challenge", sa.String(length=128), nullable=False),
        sa.Column("resource", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("prism_oauth_codes_pkey")),
        sa.UniqueConstraint("code_hash", name="prism_oauth_codes_code_hash_key"),
    )
    op.create_table(
        "prism_oauth_grants",
        sa.Column("id", models.types.StringUUID(), nullable=False),
        *_timestamps(),
        sa.Column("account_id", models.types.StringUUID(), nullable=False),
        sa.Column("client_id", models.types.StringUUID(), nullable=False),
        sa.Column("resource", sa.Text(), nullable=False),
        sa.Column("access_token_hash", sa.String(length=64), nullable=False),
        sa.Column("access_expires_at", sa.DateTime(), nullable=False),
        sa.Column("refresh_token_hash", sa.String(length=64), nullable=False),
        sa.Column("refresh_expires_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("prism_oauth_grants_pkey")),
        sa.UniqueConstraint("access_token_hash", name="prism_oauth_grants_access_token_hash_key"),
        sa.UniqueConstraint("refresh_token_hash", name="prism_oauth_grants_refresh_token_hash_key"),
    )
    op.create_index("prism_oauth_grants_account_id_idx", "prism_oauth_grants", ["account_id"])


def downgrade():
    op.drop_index("prism_oauth_grants_account_id_idx", table_name="prism_oauth_grants")
    op.drop_table("prism_oauth_grants")
    op.drop_table("prism_oauth_codes")
    op.drop_table("prism_oauth_clients")
