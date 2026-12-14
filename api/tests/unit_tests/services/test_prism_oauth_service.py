"""OAuth for Prism's MCP endpoint: registration, PKCE codes, tokens."""

import base64
import hashlib
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from libs.datetime_utils import naive_utc_now
from models.account import AccountStatus
from models.prism_oauth import PrismOAuthClient, PrismOAuthCode, PrismOAuthGrant
from scripts.agentic_rag.serve_ui import _is_oauth_public_path, _oauth_urls, _token_route
from services import prism_oauth_service as svc
from services.prism_oauth_service import AuthorizeRequest, OAuthError, PrismOAuthService

RESOURCE = "https://prism.example/prism/mcp"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
ACTIVE = SimpleNamespace(id="account-1", status=AccountStatus.ACTIVE)


@pytest.fixture
def db():
    with patch.object(svc, "db") as mock_db:
        yield mock_db


def _client() -> PrismOAuthClient:
    return PrismOAuthClient(id="client-1", client_name="Claude", redirect_uris=json.dumps([REDIRECT]))


def _authorize_params(**overrides) -> dict:
    params = {
        "client_id": "client-1",
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "s1",
        "resource": RESOURCE,
    }
    params.update(overrides)
    return {k: v for k, v in params.items() if v is not None}


def _code_row(**overrides) -> PrismOAuthCode:
    fields = {
        "code_hash": "h",
        "client_id": "client-1",
        "account_id": "account-1",
        "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE,
        "resource": RESOURCE,
        "expires_at": naive_utc_now() + timedelta(minutes=5),
        "used_at": None,
    }
    fields.update(overrides)
    return PrismOAuthCode(**fields)


def _exchange_params(**overrides) -> dict:
    params = {
        "grant_type": "authorization_code",
        "code": "the-code",
        "client_id": "client-1",
        "redirect_uri": REDIRECT,
        "code_verifier": VERIFIER,
    }
    params.update(overrides)
    return params


def _grant(**overrides) -> PrismOAuthGrant:
    now = naive_utc_now()
    fields = {
        "id": "grant-1",
        "account_id": "account-1",
        "client_id": "client-1",
        "resource": RESOURCE,
        "access_token_hash": "a",
        "access_expires_at": now + timedelta(hours=1),
        "refresh_token_hash": "r",
        "refresh_expires_at": now + timedelta(days=90),
        "last_used_at": now,
        "revoked_at": None,
    }
    fields.update(overrides)
    return PrismOAuthGrant(**fields)


class TestRegistration:
    def test_public_client_is_registered(self, db):
        result = PrismOAuthService.register_client({"client_name": "Claude", "redirect_uris": [REDIRECT]})
        row = db.session.add.call_args.args[0]
        assert row.client_name == "Claude"
        assert json.loads(row.redirect_uris) == [REDIRECT]
        assert result["token_endpoint_auth_method"] == "none"
        assert "client_secret" not in result

    @pytest.mark.parametrize(
        "uris",
        [
            [],
            None,
            ["http://evil.example/cb"],  # plain http off loopback
            ["https://claude.ai/cb#frag"],
            ["javascript:alert(1)"],
            ["https://a/1"] * 6,
        ],
    )
    def test_unsafe_redirect_uris_are_refused(self, db, uris):
        with pytest.raises(OAuthError):
            PrismOAuthService.register_client({"redirect_uris": uris})
        db.session.add.assert_not_called()

    def test_loopback_http_is_allowed_for_native_apps(self, db):
        PrismOAuthService.register_client({"redirect_uris": ["http://127.0.0.1:33418/callback"]})
        db.session.add.assert_called_once()

    def test_confidential_clients_are_refused(self, db):
        with pytest.raises(OAuthError, match="public clients"):
            PrismOAuthService.register_client(
                {"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "client_secret_basic"}
            )
        db.session.add.assert_not_called()


class TestAuthorize:
    def test_valid_request(self, db):
        db.session.get.return_value = _client()
        req = PrismOAuthService.check_authorize_request(_authorize_params(), RESOURCE)
        assert (req.redirect_uri, req.state, req.resource) == (REDIRECT, "s1", RESOURCE)

    def test_resource_defaults_to_this_server(self, db):
        db.session.get.return_value = _client()
        assert (
            PrismOAuthService.check_authorize_request(_authorize_params(resource=None), RESOURCE).resource == RESOURCE
        )

    @pytest.mark.parametrize(
        ("overrides", "error"),
        [
            ({"redirect_uri": "https://attacker.example/cb"}, "invalid_request"),
            ({"client_id": "nope"}, "invalid_client"),
            ({"code_challenge_method": "plain"}, "invalid_request"),
            ({"code_challenge": None}, "invalid_request"),
            ({"response_type": "token"}, "unsupported_response_type"),
            ({"resource": "https://other.example/mcp"}, "invalid_target"),
        ],
    )
    def test_bad_requests_are_refused(self, db, overrides, error):
        db.session.get.return_value = None if overrides.get("client_id") == "nope" else _client()
        with pytest.raises(OAuthError) as exc:
            PrismOAuthService.check_authorize_request(_authorize_params(**overrides), RESOURCE)
        assert exc.value.error == error

    def test_consent_token_is_bound_to_account_and_request(self, db):
        db.session.get.return_value = _client()
        req = PrismOAuthService.check_authorize_request(_authorize_params(), RESOURCE)
        token = PrismOAuthService.consent_token("secret", "account-1", req)
        assert PrismOAuthService.check_consent_token("secret", "account-1", req, token)
        assert not PrismOAuthService.check_consent_token("secret", "account-2", req, token)
        assert not PrismOAuthService.check_consent_token("other-secret", "account-1", req, token)
        other = AuthorizeRequest(req.client, "https://claude.ai/other", req.code_challenge, req.state, req.resource)
        assert not PrismOAuthService.check_consent_token("secret", "account-1", other, token)
        assert not PrismOAuthService.check_consent_token("secret", "account-1", req, "")

    def test_consent_token_expires(self, db):
        db.session.get.return_value = _client()
        req = PrismOAuthService.check_authorize_request(_authorize_params(), RESOURCE)
        old = PrismOAuthService.consent_token("secret", "account-1", req, issued_at=1)
        assert not PrismOAuthService.check_consent_token("secret", "account-1", req, old)

    def test_code_is_stored_only_as_a_hash(self, db):
        db.session.get.return_value = _client()
        req = PrismOAuthService.check_authorize_request(_authorize_params(), RESOURCE)
        code = PrismOAuthService.issue_code("account-1", req)
        row = db.session.add.call_args.args[0]
        assert row.code_hash == hashlib.sha256(code.encode()).hexdigest()
        assert code not in (row.code_hash, row.code_challenge)


class TestCodeExchange:
    def test_valid_exchange_issues_tokens(self, db):
        code = _code_row()
        db.session.scalar.return_value = code
        db.session.get.return_value = ACTIVE
        body = PrismOAuthService.exchange_code(_exchange_params(), RESOURCE)
        assert body["access_token"].startswith("prism_oat_")
        assert body["refresh_token"].startswith("prism_ort_")
        assert code.used_at is not None
        grant = db.session.add.call_args.args[0]
        assert grant.access_token_hash == hashlib.sha256(body["access_token"].encode()).hexdigest()
        assert body["access_token"] not in (grant.access_token_hash, grant.refresh_token_hash)

    @pytest.mark.parametrize(
        ("row", "params", "error"),
        [
            (None, {}, "invalid_grant"),
            ({"used_at": naive_utc_now()}, {}, "invalid_grant"),
            ({"expires_at": naive_utc_now() - timedelta(seconds=1)}, {}, "invalid_grant"),
            ({}, {"code_verifier": "w" * 64}, "invalid_grant"),
            ({}, {"code_verifier": ""}, "invalid_grant"),
            ({}, {"client_id": "client-2"}, "invalid_grant"),
            ({}, {"redirect_uri": "https://claude.ai/other"}, "invalid_grant"),
            ({}, {"resource": "https://other.example/mcp"}, "invalid_target"),
        ],
    )
    def test_bad_exchanges_are_refused(self, db, row, params, error):
        db.session.scalar.return_value = None if row is None else _code_row(**row)
        db.session.get.return_value = ACTIVE
        with pytest.raises(OAuthError) as exc:
            PrismOAuthService.exchange_code(_exchange_params(**params), RESOURCE)
        assert exc.value.error == error
        db.session.add.assert_not_called()

    def test_a_failed_attempt_still_spends_the_code(self, db):
        code = _code_row()
        db.session.scalar.return_value = code
        with pytest.raises(OAuthError):
            PrismOAuthService.exchange_code(_exchange_params(code_verifier="w" * 64), RESOURCE)
        assert code.used_at is not None

    def test_banned_account_gets_no_tokens(self, db):
        db.session.scalar.return_value = _code_row()
        db.session.get.return_value = SimpleNamespace(id="account-1", status=AccountStatus.BANNED)
        with pytest.raises(OAuthError):
            PrismOAuthService.exchange_code(_exchange_params(), RESOURCE)


class TestRefresh:
    def test_refresh_rotates_both_tokens(self, db):
        grant = _grant()
        db.session.scalar.return_value = grant
        db.session.get.return_value = ACTIVE
        body = PrismOAuthService.refresh({"refresh_token": "prism_ort_x", "client_id": "client-1"})
        assert grant.refresh_token_hash == hashlib.sha256(body["refresh_token"].encode()).hexdigest()
        assert grant.access_token_hash == hashlib.sha256(body["access_token"].encode()).hexdigest()

    @pytest.mark.parametrize(
        ("grant", "params"),
        [
            ({"revoked_at": naive_utc_now()}, {}),
            ({"refresh_expires_at": naive_utc_now() - timedelta(seconds=1)}, {}),
            ({}, {"client_id": "client-2"}),
            ({}, {"refresh_token": "prism_oat_x"}),
        ],
    )
    def test_bad_refreshes_are_refused(self, db, grant, params):
        db.session.scalar.return_value = _grant(**grant)
        db.session.get.return_value = ACTIVE
        with pytest.raises(OAuthError):
            PrismOAuthService.refresh({"refresh_token": "prism_ort_x", "client_id": "client-1", **params})


class TestAuthenticate:
    @pytest.mark.parametrize("token", [None, "", "prism_pat_x", "prism_ort_x", "prism_oat_" + "x" * 200])
    def test_other_tokens_never_reach_the_database(self, db, token):
        assert PrismOAuthService.authenticate(token, RESOURCE) is None
        db.session.scalar.assert_not_called()

    def test_valid_token(self, db):
        db.session.scalar.return_value = _grant()
        db.session.get.return_value = ACTIVE
        assert PrismOAuthService.authenticate("prism_oat_x", RESOURCE) is ACTIVE

    @pytest.mark.parametrize(
        "grant",
        [
            {"revoked_at": naive_utc_now()},
            {"access_expires_at": naive_utc_now() - timedelta(seconds=1)},
            {"resource": "https://other.example/mcp"},
        ],
    )
    def test_revoked_expired_or_foreign_tokens_fail(self, db, grant):
        db.session.scalar.return_value = _grant(**grant)
        db.session.get.return_value = ACTIVE
        assert PrismOAuthService.authenticate("prism_oat_x", RESOURCE) is None

    def test_banned_account_fails(self, db):
        db.session.scalar.return_value = _grant()
        db.session.get.return_value = SimpleNamespace(id="account-1", status=AccountStatus.BANNED)
        assert PrismOAuthService.authenticate("prism_oat_x", RESOURCE) is None


class TestRevoke:
    def test_revoke_token_needs_the_owning_client(self, db):
        grant = _grant()
        db.session.scalar.return_value = grant
        PrismOAuthService.revoke_token("prism_ort_x", "client-2")
        assert grant.revoked_at is None
        PrismOAuthService.revoke_token("prism_ort_x", "client-1")
        assert grant.revoked_at is not None

    def test_revoke_grant_is_limited_to_the_account(self, db):
        db.session.scalar.return_value = None
        assert PrismOAuthService.revoke_grant("account-2", "grant-1") is False


class TestServeUiWiring:
    def test_oauth_tokens_open_nothing_but_mcp(self):
        for token in ("prism_oat_x", "prism_ort_x"):
            assert _token_route("/api/research", token) == "token-elsewhere"
            assert _token_route("/mcp", token) == "mcp"

    @pytest.mark.parametrize(
        ("path", "public"),
        [
            ("/oauth/token", True),
            ("/oauth/register", True),
            ("/oauth/revoke", True),
            ("/.well-known/oauth-protected-resource/prism/mcp", True),
            ("/oauth/authorize", False),  # needs the user's login
            ("/api/oauth/grants", False),
        ],
    )
    def test_only_app_facing_oauth_endpoints_skip_login(self, path, public):
        assert _is_oauth_public_path(path) is public

    def test_urls_follow_the_public_base(self):
        urls = _oauth_urls("https://prism.uiocloud.no/prism")
        assert urls["resource"] == "https://prism.uiocloud.no/prism/mcp"
        assert urls["resource_metadata"] == "https://prism.uiocloud.no/.well-known/oauth-protected-resource/prism/mcp"
        assert urls["authorization_endpoint"] == "https://prism.uiocloud.no/prism/oauth/authorize"
        local = _oauth_urls("http://localhost:8766")
        assert local["resource_metadata"] == "http://localhost:8766/.well-known/oauth-protected-resource/mcp"
