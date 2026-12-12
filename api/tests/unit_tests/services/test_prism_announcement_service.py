from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services import prism_announcement_service as svc_module
from services.prism_announcement_service import (
    AnnouncementDraft,
    AnnouncementKind,
    AnnouncementValidationError,
    DuplicateAnnouncementError,
    PrismAnnouncementService,
    render_announcement_email,
)


class TestValidate:
    def test_accepts_and_trims_a_valid_draft(self):
        draft = PrismAnnouncementService.validate("feature", "  New graph view  ", "\nTry it.\n")

        assert draft == {"kind": AnnouncementKind.FEATURE, "subject": "New graph view", "body": "Try it."}

    @pytest.mark.parametrize(
        ("kind", "subject", "body", "message"),
        [
            ("newsletter", "s", "b", "kind must be"),
            ("maintenance", "   ", "b", "Add a subject"),
            ("maintenance", "line one\nline two", "b", "single line"),
            ("maintenance", "x" * 201, "b", "under 200"),
            ("maintenance", "s", "  ", "Add a message"),
            ("maintenance", "s", "x" * 20001, "under 20000"),
        ],
    )
    def test_rejects_invalid_drafts(self, kind, subject, body, message):
        with pytest.raises(AnnouncementValidationError, match=message):
            PrismAnnouncementService.validate(kind, subject, body)


class TestRenderAnnouncementEmail:
    def _render(self, *, kind=AnnouncementKind.MAINTENANCE, subject="Downtime", body="Hello", unsubscribe_url=None):
        return render_announcement_email(
            kind=kind,
            subject=subject,
            body=body,
            logo_url="https://prism.example/prism/prism-logo-email.svg",
            unsubscribe_url=unsubscribe_url,
        )

    def test_escapes_markup_typed_by_the_admin(self):
        html = self._render(subject="<b>Hi</b>", body="<script>alert(1)</script> {{ config }}")

        assert "<script>" not in html
        assert "&lt;script&gt;" in html
        assert "&lt;b&gt;Hi&lt;/b&gt;" in html
        assert "{{ config }}" in html

    def test_turns_blank_lines_into_paragraphs_and_newlines_into_breaks(self):
        html = self._render(body="First line\nsecond line\n\nNext paragraph")

        assert "First line<br>second line</p>" in html
        assert html.count('<p style="margin:0 0 14px;">') == 2

    def test_links_bare_urls(self):
        html = self._render(body="Read https://prism.example/news?a=1&b=2 now")

        assert '<a href="https://prism.example/news?a=1&amp;b=2"' in html

    def test_service_notice_has_no_unsubscribe_link(self):
        html = self._render()

        assert "Unsubscribe" not in html
        assert "service notice" in html

    def test_product_update_carries_its_unsubscribe_link(self):
        html = self._render(kind=AnnouncementKind.FEATURE, unsubscribe_url="https://prism.example/unsubscribe?a=1&t=x")

        assert 'href="https://prism.example/unsubscribe?a=1&amp;t=x"' in html
        assert "What&#x27;s new in Prism" in html


class TestUnsubscribeToken:
    @pytest.fixture(autouse=True)
    def _secret(self, monkeypatch):
        monkeypatch.setattr(svc_module.dify_config, "SECRET_KEY", "test-secret")

    def test_round_trips_for_the_same_account(self):
        token = PrismAnnouncementService.unsubscribe_token("acct-1")

        assert PrismAnnouncementService.verify_unsubscribe_token("acct-1", token)

    def test_rejects_another_accounts_token_and_empty_values(self):
        token = PrismAnnouncementService.unsubscribe_token("acct-1")

        assert not PrismAnnouncementService.verify_unsubscribe_token("acct-2", token)
        assert not PrismAnnouncementService.verify_unsubscribe_token("acct-1", "")
        assert not PrismAnnouncementService.verify_unsubscribe_token("", token)

    def test_url_points_at_the_public_unsubscribe_route(self):
        url = PrismAnnouncementService.unsubscribe_url("https://prism.example/prism/", "acct-1")

        assert url.startswith("https://prism.example/prism/unsubscribe?a=acct-1&t=")


class TestSend:
    _DRAFT: AnnouncementDraft = {"kind": AnnouncementKind.MAINTENANCE, "subject": "Downtime", "body": "Saturday"}

    @pytest.fixture
    def fake_db(self, monkeypatch):
        session = MagicMock()
        session.add.side_effect = lambda obj: setattr(obj, "id", "ann-1")
        monkeypatch.setattr(svc_module, "db", SimpleNamespace(session=session))
        return session

    @pytest.fixture
    def fake_task(self, monkeypatch):
        task = MagicMock()
        import tasks.prism_announcement_mail_task as task_module

        monkeypatch.setattr(task_module, "send_prism_announcement_task", task)
        return task

    def test_records_the_announcement_and_queues_one_task_with_every_recipient(self, fake_db, fake_task, monkeypatch):
        fake_db.scalar.return_value = None
        monkeypatch.setattr(
            PrismAnnouncementService,
            "list_recipients",
            staticmethod(lambda _kind: [{"account_id": "a1", "email": "a@x"}, {"account_id": "a2", "email": "b@x"}]),
        )

        announcement = PrismAnnouncementService.send(self._DRAFT, SimpleNamespace(id="admin"), "https://p.example/")

        assert announcement.recipient_count == 2
        assert announcement.sent_by_account_id == "admin"
        fake_db.commit.assert_called_once()
        fake_task.delay.assert_called_once_with("ann-1", ["a1", "a2"], "https://p.example")

    def test_refuses_a_repeat_of_a_recent_announcement(self, fake_db, fake_task):
        fake_db.scalar.return_value = "earlier-id"

        with pytest.raises(DuplicateAnnouncementError):
            PrismAnnouncementService.send(self._DRAFT, SimpleNamespace(id="admin"), "https://p.example")

        fake_db.add.assert_not_called()
        fake_task.delay.assert_not_called()

    def test_refuses_when_no_one_would_receive_it(self, fake_db, fake_task, monkeypatch):
        fake_db.scalar.return_value = None
        monkeypatch.setattr(PrismAnnouncementService, "list_recipients", staticmethod(lambda _kind: []))

        with pytest.raises(AnnouncementValidationError, match="No one"):
            PrismAnnouncementService.send(self._DRAFT, SimpleNamespace(id="admin"), "https://p.example")

        fake_task.delay.assert_not_called()


class TestRenderFor:
    def test_only_product_updates_get_a_personal_unsubscribe_link(self, monkeypatch):
        monkeypatch.setattr(svc_module.dify_config, "SECRET_KEY", "test-secret")
        recipient = {"account_id": "acct-1", "email": "a@x"}
        feature: AnnouncementDraft = {"kind": AnnouncementKind.FEATURE, "subject": "s", "body": "b"}
        notice: AnnouncementDraft = {"kind": AnnouncementKind.MAINTENANCE, "subject": "s", "body": "b"}

        feature_html = PrismAnnouncementService.render_for(feature, recipient, "https://p.example/prism")
        notice_html = PrismAnnouncementService.render_for(notice, recipient, "https://p.example/prism")

        assert "https://p.example/prism/unsubscribe?a=acct-1&amp;t=" in feature_html
        assert "/unsubscribe" not in notice_html
        assert 'src="https://p.example/prism/prism-logo-email.svg"' in notice_html
