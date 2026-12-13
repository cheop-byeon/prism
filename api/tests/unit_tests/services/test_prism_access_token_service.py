"""Prism access tokens: creation rules and what a token may authenticate."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from libs.datetime_utils import naive_utc_now
from models.account import AccountStatus
from models.prism_access_token import PrismAccessToken
from services import prism_access_token_service as svc
from services.prism_access_token_service import PrismAccessTokenService, TokenError, hash_token


@pytest.fixture
def db():
    with patch.object(svc, "db") as mock_db:
        yield mock_db


def _row(**kwargs) -> PrismAccessToken:
    now = naive_utc_now()
    defaults = {
        "id": "tok-1",
        "account_id": "account-1",
        "name": "laptop",
        "token_hash": "x",
        "last_four": "abcd",
        "expires_at": now + timedelta(days=30),
        "created_at": now,
        "last_used_at": None,
        "revoked_at": None,
    }
    defaults.update(kwargs)
    return PrismAccessToken(**defaults)


class TestCreate:
    def test_token_is_returned_once_and_only_its_hash_is_stored(self, db):
        db.session.scalar.return_value = 0
        created = PrismAccessTokenService.create("account-1", " laptop ", 90)

        assert created.token.startswith("prism_pat_")
        row = db.session.add.call_args.args[0]
        assert row.token_hash == hash_token(created.token)
        assert created.token not in (row.token_hash, row.name)
        assert row.last_four == created.token[-4:]
        assert row.name == "laptop"
        assert timedelta(days=89) < row.expires_at - naive_utc_now() <= timedelta(days=90)
        db.session.commit.assert_called_once()
        assert created.record["state"] == "active"

    def test_tokens_are_unique(self, db):
        db.session.scalar.return_value = 0
        tokens = {PrismAccessTokenService.create("a", "n", 30).token for _ in range(20)}
        assert len(tokens) == 20

    @pytest.mark.parametrize(
        ("name", "days"),
        [("", 90), ("   ", 90), ("x" * 101, 90), ("ok", 7), ("ok", 0), ("ok", 1000)],
    )
    def test_invalid_requests_are_refused(self, db, name, days):
        db.session.scalar.return_value = 0
        with pytest.raises(TokenError):
            PrismAccessTokenService.create("account-1", name, days)
        db.session.add.assert_not_called()

    def test_active_token_limit(self, db):
        db.session.scalar.return_value = svc.MAX_ACTIVE_TOKENS
        with pytest.raises(TokenError, match="Revoke one"):
            PrismAccessTokenService.create("account-1", "one more", 90)
        db.session.add.assert_not_called()


class TestAuthenticate:
    @pytest.mark.parametrize("token", [None, "", "abc", "Bearer prism_pat_x", "prism_pat_" + "x" * 200])
    def test_malformed_tokens_never_reach_the_database(self, db, token):
        assert PrismAccessTokenService.authenticate(token) is None
        db.session.scalar.assert_not_called()

    def test_unknown_token(self, db):
        db.session.scalar.return_value = None
        assert PrismAccessTokenService.authenticate("prism_pat_unknown") is None

    def test_lookup_is_by_hash(self, db):
        db.session.scalar.return_value = None
        PrismAccessTokenService.authenticate("prism_pat_abc")
        statement = db.session.scalar.call_args.args[0]
        assert hash_token("prism_pat_abc") in str(statement.compile(compile_kwargs={"literal_binds": True}))

    def test_revoked_token(self, db):
        db.session.scalar.return_value = _row(revoked_at=naive_utc_now())
        assert PrismAccessTokenService.authenticate("prism_pat_abc") is None
        db.session.get.assert_not_called()

    def test_expired_token(self, db):
        db.session.scalar.return_value = _row(expires_at=naive_utc_now() - timedelta(seconds=1))
        assert PrismAccessTokenService.authenticate("prism_pat_abc") is None
        db.session.get.assert_not_called()

    @pytest.mark.parametrize("status", [AccountStatus.BANNED, AccountStatus.CLOSED, AccountStatus.PENDING])
    def test_account_not_active(self, db, status):
        db.session.scalar.return_value = _row()
        db.session.get.return_value = SimpleNamespace(id="account-1", status=status)
        assert PrismAccessTokenService.authenticate("prism_pat_abc") is None

    def test_missing_account(self, db):
        db.session.scalar.return_value = _row()
        db.session.get.return_value = None
        assert PrismAccessTokenService.authenticate("prism_pat_abc") is None

    def test_valid_token_returns_its_account_and_marks_use(self, db):
        row = _row()
        account = SimpleNamespace(id="account-1", status=AccountStatus.ACTIVE)
        db.session.scalar.return_value = row
        db.session.get.return_value = account

        assert PrismAccessTokenService.authenticate("prism_pat_abc") is account
        assert row.last_used_at is not None
        db.session.commit.assert_called_once()

    def test_recent_use_is_not_rewritten_on_every_call(self, db):
        row = _row(last_used_at=naive_utc_now() - timedelta(minutes=1))
        db.session.scalar.return_value = row
        db.session.get.return_value = SimpleNamespace(id="account-1", status=AccountStatus.ACTIVE)

        PrismAccessTokenService.authenticate("prism_pat_abc")
        db.session.commit.assert_not_called()


class TestRevoke:
    def test_only_the_owner_can_revoke(self, db):
        db.session.scalar.return_value = None
        assert PrismAccessTokenService.revoke("someone-else", "tok-1") is False
        statement = str(db.session.scalar.call_args.args[0])
        assert "account_id" in statement

    def test_revoke_sets_revoked_at(self, db):
        row = _row()
        db.session.scalar.return_value = row
        assert PrismAccessTokenService.revoke("account-1", "tok-1") is True
        assert row.revoked_at is not None

    def test_revoke_all_for_banned_account(self, db):
        rows = [_row(id="a"), _row(id="b")]
        db.session.scalars.return_value.all.return_value = rows
        assert PrismAccessTokenService.revoke_all_for_account("account-1") == 2
        assert all(r.revoked_at is not None for r in rows)


class TestReminder:
    def test_reminder_mail_names_the_token_and_links_to_connect(self):
        from tasks.prism_token_expiry_task import render_reminder

        subject, body = render_reminder(name="<laptop>", expires_on="20 March 2027", url="https://prism.example/prism")
        assert subject == 'Your Prism access token "<laptop>" expires on 20 March 2027'
        assert "&lt;laptop&gt;" in body
        assert "<laptop>" not in body
        assert 'href="https://prism.example/prism/#connect"' in body
