"""Merge the announcements and Prism access token migrations

Both revise 9c3a8a561fcc: add_ietf_announcements (b7e2d4a91c35, PR #111) and
add_prism_access_tokens (d4e8a17c3b52, PR #114). They touch different tables,
so the merge itself changes nothing.

Revision ID: e91c6b2f7a04
Revises: b7e2d4a91c35, d4e8a17c3b52
Create Date: 2026-12-13 18:00:00.000000

"""

# revision identifiers, used by Alembic.
revision = "e91c6b2f7a04"
down_revision = ("b7e2d4a91c35", "d4e8a17c3b52")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
