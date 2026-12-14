"""OAuth 2.1 for Prism's MCP server, so an assistant can connect by the
user signing in to Prism in the browser (Claude's Connectors, for one)
instead of pasting a personal access token. See
services/prism_oauth_service.py. Every secret is stored only as a SHA-256."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, DefaultFieldsMixin
from .types import StringUUID


class PrismOAuthClient(DefaultFieldsMixin, Base):
    """An app that registered itself (RFC 7591 dynamic client registration).
    Public clients only: no client secret; PKCE protects the code."""

    __tablename__ = "prism_oauth_clients"

    client_name: Mapped[str] = mapped_column(sa.String(100), nullable=False)
    # JSON list of exact redirect URIs.
    redirect_uris: Mapped[str] = mapped_column(sa.Text, nullable=False)


class PrismOAuthCode(DefaultFieldsMixin, Base):
    """A one-time authorization code, valid for minutes."""

    __tablename__ = "prism_oauth_codes"
    __table_args__ = (sa.UniqueConstraint("code_hash", name="prism_oauth_codes_code_hash_key"),)

    code_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    client_id: Mapped[str] = mapped_column(StringUUID, nullable=False)
    account_id: Mapped[str] = mapped_column(StringUUID, nullable=False)
    redirect_uri: Mapped[str] = mapped_column(sa.Text, nullable=False)
    code_challenge: Mapped[str] = mapped_column(sa.String(128), nullable=False)
    resource: Mapped[str] = mapped_column(sa.Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(sa.DateTime, nullable=True)


class PrismOAuthGrant(DefaultFieldsMixin, Base):
    """One app's access to one account: a short-lived access token and a
    rotating refresh token. Revoking the grant ends both."""

    __tablename__ = "prism_oauth_grants"
    __table_args__ = (
        sa.UniqueConstraint("access_token_hash", name="prism_oauth_grants_access_token_hash_key"),
        sa.UniqueConstraint("refresh_token_hash", name="prism_oauth_grants_refresh_token_hash_key"),
        sa.Index("prism_oauth_grants_account_id_idx", "account_id"),
    )

    account_id: Mapped[str] = mapped_column(StringUUID, nullable=False)
    client_id: Mapped[str] = mapped_column(StringUUID, nullable=False)
    resource: Mapped[str] = mapped_column(sa.Text, nullable=False)
    access_token_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    access_expires_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False)
    refresh_token_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    refresh_expires_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(sa.DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime, nullable=True)
