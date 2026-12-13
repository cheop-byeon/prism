"""Personal access tokens for Prism's MCP endpoint.

A token lets one account's AI assistant call /prism/mcp as that account.
The token is `prism_pat_` + 32 random bytes (base64url); only its SHA-256 is
stored, and the token itself is returned once, from create(). The prefix
lets secret scanners (GitHub's included) recognise a leaked one.

Tokens are separate from Dify's own PersonalAccessToken on purpose: those
open Dify's OpenAPI (apps, workspaces, model providers), while a Prism
token opens nothing but Prism's read-only MCP tools.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select

from extensions.ext_database import db
from libs.datetime_utils import naive_utc_now
from models import Account
from models.account import AccountStatus
from models.prism_access_token import PrismAccessToken

TOKEN_PREFIX = "prism_pat_"
LIFETIME_DAYS = (30, 90, 365)
DEFAULT_LIFETIME_DAYS = 90
MAX_ACTIVE_TOKENS = 10
NAME_MAX_LENGTH = 100
REMINDER_DAYS_BEFORE = 7
# last_used_at is a "roughly when" for the Settings list, not an audit log:
# writing it on every MCP call would add a write to every read.
_LAST_USED_RESOLUTION = timedelta(minutes=5)


class TokenError(ValueError):
    """A token request the user can fix; the message is shown as-is."""


@dataclass(frozen=True)
class CreatedToken:
    token: str
    record: dict


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def looks_like_token(value: str | None) -> bool:
    return bool(value) and value.startswith(TOKEN_PREFIX)


def _summary(row: PrismAccessToken, now: datetime) -> dict:
    if row.revoked_at is not None:
        state = "revoked"
    elif row.expires_at <= now:
        state = "expired"
    else:
        state = "active"
    return {
        "id": row.id,
        "name": row.name,
        "last_four": row.last_four,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "expires_at": row.expires_at.isoformat(),
        "last_used_at": row.last_used_at.isoformat() if row.last_used_at else None,
        "state": state,
    }


class PrismAccessTokenService:
    @staticmethod
    def create(account_id: str, name: str, lifetime_days: int = DEFAULT_LIFETIME_DAYS) -> CreatedToken:
        name = (name or "").strip()
        if not name:
            raise TokenError("Give the token a name, such as the computer or editor it's for.")
        if len(name) > NAME_MAX_LENGTH:
            raise TokenError(f"Keep the name under {NAME_MAX_LENGTH} characters.")
        if lifetime_days not in LIFETIME_DAYS:
            raise TokenError(f"A token can last {', '.join(map(str, LIFETIME_DAYS))} days.")

        now = naive_utc_now()
        active = db.session.scalar(
            select(func.count(PrismAccessToken.id)).where(
                PrismAccessToken.account_id == account_id,
                PrismAccessToken.revoked_at.is_(None),
                PrismAccessToken.expires_at > now,
            )
        )
        if (active or 0) >= MAX_ACTIVE_TOKENS:
            raise TokenError(f"You already have {MAX_ACTIVE_TOKENS} active tokens. Revoke one you no longer use first.")

        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        row = PrismAccessToken(
            account_id=account_id,
            name=name,
            token_hash=hash_token(token),
            last_four=token[-4:],
            expires_at=now + timedelta(days=lifetime_days),
        )
        db.session.add(row)
        db.session.commit()
        return CreatedToken(token=token, record=_summary(row, now))

    @staticmethod
    def list_for_account(account_id: str) -> list[dict]:
        now = naive_utc_now()
        rows = db.session.scalars(
            select(PrismAccessToken)
            .where(PrismAccessToken.account_id == account_id)
            .order_by(PrismAccessToken.created_at.desc())
        ).all()
        return [_summary(r, now) for r in rows]

    @staticmethod
    def revoke(account_id: str, token_id: str) -> bool:
        """Revoke one of the account's own tokens. False if it isn't theirs."""
        row = db.session.scalar(
            select(PrismAccessToken).where(PrismAccessToken.id == token_id, PrismAccessToken.account_id == account_id)
        )
        if row is None:
            return False
        if row.revoked_at is None:
            row.revoked_at = naive_utc_now()
            db.session.commit()
        return True

    @staticmethod
    def revoke_all_for_account(account_id: str) -> int:
        """Revoke every live token of an account (used when it is banned)."""
        now = naive_utc_now()
        rows = db.session.scalars(
            select(PrismAccessToken).where(
                PrismAccessToken.account_id == account_id, PrismAccessToken.revoked_at.is_(None)
            )
        ).all()
        for row in rows:
            row.revoked_at = now
        db.session.commit()
        return len(rows)

    @staticmethod
    def authenticate(token: str | None) -> Account | None:
        """The account a token acts as, or None.

        None when the token is malformed, unknown, revoked or expired, or
        its account is missing or not active (banned, closed, pending).
        """
        if not looks_like_token(token) or len(token) > 128:
            return None
        row = db.session.scalar(select(PrismAccessToken).where(PrismAccessToken.token_hash == hash_token(token)))
        now = naive_utc_now()
        if row is None or row.revoked_at is not None or row.expires_at <= now:
            return None
        account = db.session.get(Account, row.account_id)
        if account is None or account.status != AccountStatus.ACTIVE:
            return None
        if row.last_used_at is None or now - row.last_used_at > _LAST_USED_RESOLUTION:
            row.last_used_at = now
            db.session.commit()
        return account

    @staticmethod
    def due_for_reminder(now: datetime | None = None) -> list[PrismAccessToken]:
        """Live tokens expiring within REMINDER_DAYS_BEFORE days whose owner
        hasn't been reminded yet."""
        now = now or naive_utc_now()
        return list(
            db.session.scalars(
                select(PrismAccessToken).where(
                    PrismAccessToken.revoked_at.is_(None),
                    PrismAccessToken.expiry_reminder_sent_at.is_(None),
                    PrismAccessToken.expires_at > now,
                    PrismAccessToken.expires_at <= now + timedelta(days=REMINDER_DAYS_BEFORE),
                )
            ).all()
        )
