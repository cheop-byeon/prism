"""OAuth 2.1 authorization server for Prism's MCP endpoint.

Lets an assistant connect by the user signing in to Prism in the browser,
as Claude's Connectors do, instead of pasting a personal access token. It
follows the MCP authorization spec:
- RFC 7591 dynamic client registration: public clients, no secret.
- Authorization code with PKCE (S256 only).
- RFC 8707 resource indicators: tokens are bound to Prism's MCP URL.
- Refresh tokens rotate on every use.

Access is the same as a personal access token's: read-only MCP tools, as
the signed-in account, nothing else. Access tokens are `prism_oat_`, refresh
tokens `prism_ort_`; only SHA-256 hashes are stored. Account checks match
PrismAccessTokenService.authenticate: a banned or closed account's tokens
stop working, and banning revokes them.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

from sqlalchemy import delete, select

from extensions.ext_database import db
from libs.datetime_utils import naive_utc_now
from models import Account
from models.account import AccountStatus
from models.prism_oauth import PrismOAuthClient, PrismOAuthCode, PrismOAuthGrant

ACCESS_PREFIX = "prism_oat_"
REFRESH_PREFIX = "prism_ort_"
ACCESS_LIFETIME = timedelta(hours=1)
REFRESH_LIFETIME = timedelta(days=90)
CODE_LIFETIME = timedelta(minutes=5)
CONSENT_LIFETIME_SECONDS = 600
SCOPE = "prism"
_MAX_REDIRECT_URIS = 5
_LAST_USED_RESOLUTION = timedelta(minutes=5)
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "[::1]", "::1"}


class OAuthError(ValueError):
    """An OAuth error response: `error` is the RFC 6749 code, the message its
    error_description."""

    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error = error
        self.status = status

    def as_dict(self) -> dict:
        return {"error": self.error, "error_description": str(self)}


@dataclass
class AuthorizeRequest:
    """A validated /authorize request, ready for the consent page."""

    client: PrismOAuthClient
    redirect_uri: str
    code_challenge: str
    state: str
    resource: str


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _valid_redirect_uri(uri: str) -> bool:
    parts = urlsplit(uri)
    if parts.fragment or not parts.netloc:
        return False
    if parts.scheme == "https":
        return True
    # Native apps listen on a loopback port (RFC 8252); plain http anywhere
    # else would send the code over the network unencrypted.
    return parts.scheme == "http" and (parts.hostname or "") in _LOOPBACK_HOSTS


def _redirect_uris(client: PrismOAuthClient) -> list[str]:
    return json.loads(client.redirect_uris)


class PrismOAuthService:
    # -- registration -------------------------------------------------------

    @staticmethod
    def register_client(metadata: dict) -> dict:
        uris = metadata.get("redirect_uris")
        if not isinstance(uris, list) or not uris or len(uris) > _MAX_REDIRECT_URIS:
            raise OAuthError("invalid_redirect_uri", f"Give 1 to {_MAX_REDIRECT_URIS} redirect_uris.")
        if not all(isinstance(u, str) and _valid_redirect_uri(u) for u in uris):
            raise OAuthError(
                "invalid_redirect_uri", "Redirect URIs must be https, or http on localhost for a native app."
            )
        method = metadata.get("token_endpoint_auth_method", "none")
        if method != "none":
            raise OAuthError("invalid_client_metadata", "Only public clients are supported: use 'none'.")
        for field, allowed in (("grant_types", {"authorization_code", "refresh_token"}), ("response_types", {"code"})):
            requested = metadata.get(field)
            if requested is not None and (not isinstance(requested, list) or not set(requested) <= allowed):
                raise OAuthError("invalid_client_metadata", f"Unsupported {field}: {requested}.")
        name = str(metadata.get("client_name") or "").strip()[:100] or urlsplit(uris[0]).hostname or "An app"

        client = PrismOAuthClient(client_name=name, redirect_uris=json.dumps(uris))
        db.session.add(client)
        db.session.commit()
        return {
            "client_id": client.id,
            "client_id_issued_at": int(time.time()),
            "client_name": name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }

    # -- authorization ------------------------------------------------------

    @staticmethod
    def check_client_redirect(client_id: str, redirect_uri: str) -> PrismOAuthClient:
        """Errors here are shown to the user, never redirected: until the
        redirect URI is known to be the client's own, sending the browser
        there could hand an error (or worse) to someone else's site."""
        client = db.session.get(PrismOAuthClient, client_id) if client_id else None
        if client is None:
            raise OAuthError("invalid_client", "This app isn't registered with Prism. Try connecting again.")
        if redirect_uri not in _redirect_uris(client):
            raise OAuthError("invalid_request", "The app gave a return address it didn't register.")
        return client

    @staticmethod
    def check_authorize_request(params: dict, expected_resource: str) -> AuthorizeRequest:
        """Validates the rest of an /authorize request. Call after
        check_client_redirect; these errors may be redirected to the app."""
        client = PrismOAuthService.check_client_redirect(params.get("client_id", ""), params.get("redirect_uri", ""))
        if params.get("response_type") != "code":
            raise OAuthError("unsupported_response_type", "Only response_type=code is supported.")
        challenge = params.get("code_challenge", "")
        if params.get("code_challenge_method") != "S256" or not 43 <= len(challenge) <= 128:
            raise OAuthError("invalid_request", "PKCE with code_challenge_method=S256 is required.")
        resource = params.get("resource") or expected_resource
        if resource.rstrip("/") != expected_resource:
            raise OAuthError("invalid_target", f"This server only issues tokens for {expected_resource}.")
        return AuthorizeRequest(
            client=client,
            redirect_uri=params["redirect_uri"],
            code_challenge=challenge,
            state=params.get("state", ""),
            resource=expected_resource,
        )

    @staticmethod
    def consent_token(secret_key: str, account_id: str, req: AuthorizeRequest, issued_at: int | None = None) -> str:
        """A signed value for the consent form, so a page on another site
        can't submit "Allow" with the user's cookie: it binds the account,
        the app, where the code goes, and the time."""
        issued_at = int(time.time()) if issued_at is None else issued_at
        message = "|".join(
            [account_id, req.client.id, req.redirect_uri, req.code_challenge, req.state, req.resource, str(issued_at)]
        )
        signature = hmac.new(secret_key.encode(), message.encode(), hashlib.sha256).hexdigest()
        return f"{issued_at}.{signature}"

    @staticmethod
    def check_consent_token(secret_key: str, account_id: str, req: AuthorizeRequest, token: str) -> bool:
        issued, _, _signature = (token or "").partition(".")
        if not issued.isdigit() or time.time() - int(issued) > CONSENT_LIFETIME_SECONDS:
            return False
        expected = PrismOAuthService.consent_token(secret_key, account_id, req, int(issued))
        return hmac.compare_digest(expected, token)

    @staticmethod
    def issue_code(account_id: str, req: AuthorizeRequest) -> str:
        now = naive_utc_now()
        db.session.execute(delete(PrismOAuthCode).where(PrismOAuthCode.expires_at < now - timedelta(days=1)))
        code = secrets.token_urlsafe(32)
        db.session.add(
            PrismOAuthCode(
                code_hash=_hash(code),
                client_id=req.client.id,
                account_id=account_id,
                redirect_uri=req.redirect_uri,
                code_challenge=req.code_challenge,
                resource=req.resource,
                expires_at=now + CODE_LIFETIME,
            )
        )
        db.session.commit()
        return code

    # -- tokens -------------------------------------------------------------

    @staticmethod
    def _active_account(account_id: str) -> Account | None:
        account = db.session.get(Account, account_id)
        return account if account is not None and account.status == AccountStatus.ACTIVE else None

    @staticmethod
    def _token_response(grant: PrismOAuthGrant) -> dict:
        now = naive_utc_now()
        access, refresh = ACCESS_PREFIX + secrets.token_urlsafe(32), REFRESH_PREFIX + secrets.token_urlsafe(32)
        grant.access_token_hash, grant.access_expires_at = _hash(access), now + ACCESS_LIFETIME
        grant.refresh_token_hash, grant.refresh_expires_at = _hash(refresh), now + REFRESH_LIFETIME
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": int(ACCESS_LIFETIME.total_seconds()),
            "refresh_token": refresh,
            "scope": SCOPE,
        }

    @staticmethod
    def exchange_code(params: dict, expected_resource: str) -> dict:
        code = params.get("code") or ""
        row = db.session.scalar(select(PrismOAuthCode).where(PrismOAuthCode.code_hash == _hash(code))) if code else None
        now = naive_utc_now()
        if row is None or row.used_at is not None or row.expires_at <= now:
            raise OAuthError("invalid_grant", "The authorization code is invalid, expired or already used.")
        row.used_at = now
        db.session.commit()  # spent even if a check below fails

        if params.get("client_id") != row.client_id or params.get("redirect_uri") != row.redirect_uri:
            raise OAuthError("invalid_grant", "The code was issued to a different app or return address.")
        verifier = params.get("code_verifier") or ""
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if not verifier or not hmac.compare_digest(challenge, row.code_challenge):
            raise OAuthError("invalid_grant", "The PKCE code_verifier doesn't match.")
        resource = (params.get("resource") or row.resource).rstrip("/")
        if resource != row.resource or resource != expected_resource:
            raise OAuthError("invalid_target", f"This server only issues tokens for {expected_resource}.")
        if PrismOAuthService._active_account(row.account_id) is None:
            raise OAuthError("invalid_grant", "This Prism account can't be used.")

        grant = PrismOAuthGrant(account_id=row.account_id, client_id=row.client_id, resource=row.resource)
        body = PrismOAuthService._token_response(grant)
        db.session.add(grant)
        db.session.commit()
        return body

    @staticmethod
    def refresh(params: dict) -> dict:
        token = params.get("refresh_token") or ""
        grant = (
            db.session.scalar(select(PrismOAuthGrant).where(PrismOAuthGrant.refresh_token_hash == _hash(token)))
            if token.startswith(REFRESH_PREFIX)
            else None
        )
        if (
            grant is None
            or grant.revoked_at is not None
            or grant.refresh_expires_at <= naive_utc_now()
            or params.get("client_id") != grant.client_id
            or PrismOAuthService._active_account(grant.account_id) is None
        ):
            raise OAuthError("invalid_grant", "The refresh token is invalid, expired or revoked.")
        body = PrismOAuthService._token_response(grant)
        db.session.commit()
        return body

    @staticmethod
    def authenticate(token: str | None, expected_resource: str) -> Account | None:
        """The account an access token acts as, or None."""
        if not token or not token.startswith(ACCESS_PREFIX) or len(token) > 100:
            return None
        grant = db.session.scalar(select(PrismOAuthGrant).where(PrismOAuthGrant.access_token_hash == _hash(token)))
        now = naive_utc_now()
        if grant is None or grant.revoked_at is not None or grant.access_expires_at <= now:
            return None
        if grant.resource != expected_resource:
            return None
        account = PrismOAuthService._active_account(grant.account_id)
        if account is None:
            return None
        if grant.last_used_at is None or now - grant.last_used_at > _LAST_USED_RESOLUTION:
            grant.last_used_at = now
            db.session.commit()
        return account

    @staticmethod
    def revoke_token(token: str, client_id: str | None) -> None:
        """RFC 7009: revoke the grant a token belongs to. Unknown tokens are
        not an error, so the response never says whether a token existed."""
        column = (
            PrismOAuthGrant.refresh_token_hash
            if token.startswith(REFRESH_PREFIX)
            else PrismOAuthGrant.access_token_hash
        )
        grant = db.session.scalar(select(PrismOAuthGrant).where(column == _hash(token)))
        if grant is not None and grant.revoked_at is None and (client_id is None or client_id == grant.client_id):
            grant.revoked_at = naive_utc_now()
            db.session.commit()

    # -- the account's own view ---------------------------------------------

    @staticmethod
    def list_grants(account_id: str) -> list[dict]:
        now = naive_utc_now()
        rows = db.session.execute(
            select(PrismOAuthGrant, PrismOAuthClient.client_name)
            .join(PrismOAuthClient, PrismOAuthClient.id == PrismOAuthGrant.client_id)
            .where(
                PrismOAuthGrant.account_id == account_id,
                PrismOAuthGrant.revoked_at.is_(None),
                PrismOAuthGrant.refresh_expires_at > now,
            )
            .order_by(PrismOAuthGrant.created_at.desc())
        ).all()
        return [
            {
                "id": grant.id,
                "app": name,
                "connected_at": grant.created_at.isoformat(),
                "last_used_at": grant.last_used_at.isoformat() if grant.last_used_at else None,
            }
            for grant, name in rows
        ]

    @staticmethod
    def revoke_grant(account_id: str, grant_id: str) -> bool:
        grant = db.session.scalar(
            select(PrismOAuthGrant).where(PrismOAuthGrant.id == grant_id, PrismOAuthGrant.account_id == account_id)
        )
        if grant is None or grant.revoked_at is not None:
            return False
        grant.revoked_at = naive_utc_now()
        db.session.commit()
        return True

    @staticmethod
    def revoke_all_for_account(account_id: str) -> int:
        grants = db.session.scalars(
            select(PrismOAuthGrant).where(
                PrismOAuthGrant.account_id == account_id, PrismOAuthGrant.revoked_at.is_(None)
            )
        ).all()
        now = naive_utc_now()
        for grant in grants:
            grant.revoked_at = now
        db.session.commit()
        return len(grants)
