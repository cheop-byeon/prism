from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, DefaultFieldsMixin
from .types import StringUUID


class PrismAccessToken(DefaultFieldsMixin, Base):
    """A personal access token that lets one account's AI assistant (Claude
    Code, VS Code, Cursor...) call Prism's MCP endpoint as that account.

    Only a SHA-256 of the token is stored; the token itself is shown once,
    at creation. Tokens are read-only by construction: the login gate only
    accepts them on the MCP route, never on the web page or admin routes.
    See services/prism_access_token_service.py.
    """

    __tablename__ = "prism_access_tokens"
    __table_args__ = (
        sa.UniqueConstraint("token_hash", name="prism_access_tokens_token_hash_key"),
        sa.Index("prism_access_tokens_account_id_idx", "account_id"),
    )

    account_id: Mapped[str] = mapped_column(StringUUID, nullable=False)
    name: Mapped[str] = mapped_column(sa.String(100), nullable=False)
    token_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    last_four: Mapped[str] = mapped_column(sa.String(4), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(sa.DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime, nullable=True)
    expiry_reminder_sent_at: Mapped[datetime | None] = mapped_column(sa.DateTime, nullable=True)
