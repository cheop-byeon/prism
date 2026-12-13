"""Email announcements from a Prism admin to registered users.

Two kinds, with different consent rules:

- maintenance: a service notice (downtime, breaking changes). Goes to every
  active account, because people need it to use the service.
- feature: product news. Counts as marketing, so it skips accounts that
  unsubscribed (IetfAnnouncementOptOut), and every copy carries a personal
  unsubscribe link.

Sending is queued: send() records the announcement and hands the recipient
list to tasks.prism_announcement_mail_task on Celery's `mail` queue, which
sends one email per recipient so no one sees anyone else's address.
"""

import hashlib
import hmac
import html
import re
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from typing import TypedDict
from urllib.parse import urlencode

from sqlalchemy import select

from configs import dify_config
from extensions.ext_database import db
from libs.datetime_utils import naive_utc_now
from models.account import Account, AccountStatus
from models.ietf_announcement import IetfAnnouncement, IetfAnnouncementOptOut

_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "agentic_rag" / "announcement_email_template.html"
_URL_PATTERN = re.compile(r"https?://[^\s<>\"']+")


class AnnouncementKind(StrEnum):
    MAINTENANCE = "maintenance"
    FEATURE = "feature"


_KIND_LABELS: dict[AnnouncementKind, str] = {
    AnnouncementKind.MAINTENANCE: "Service notice",
    AnnouncementKind.FEATURE: "What's new in Prism",
}


class AnnouncementError(Exception):
    """Base class for announcement errors a route can show to the admin."""


class AnnouncementValidationError(AnnouncementError):
    pass


class DuplicateAnnouncementError(AnnouncementError):
    pass


class AnnouncementRecipient(TypedDict):
    account_id: str
    email: str


class AnnouncementCounts(TypedDict):
    maintenance: int
    feature: int


class AnnouncementSummary(TypedDict):
    id: str
    kind: str
    subject: str
    body: str
    sent_by: str | None
    created_at: str
    recipient_count: int
    sent_count: int
    failed_count: int


class AnnouncementDraft(TypedDict):
    kind: AnnouncementKind
    subject: str
    body: str


class PrismAnnouncementService:
    MAX_SUBJECT_LENGTH = 200
    MAX_BODY_LENGTH = 20000
    DUPLICATE_WINDOW = timedelta(minutes=10)

    # -- Validation -------------------------------------------------------

    @classmethod
    def validate(cls, kind: str, subject: str, body: str) -> AnnouncementDraft:
        try:
            parsed_kind = AnnouncementKind(kind)
        except ValueError:
            raise AnnouncementValidationError("kind must be 'maintenance' or 'feature'.") from None
        subject = (subject or "").strip()
        body = (body or "").strip()
        if not subject:
            raise AnnouncementValidationError("Add a subject.")
        if "\n" in subject or "\r" in subject:
            raise AnnouncementValidationError("The subject must be a single line.")
        if len(subject) > cls.MAX_SUBJECT_LENGTH:
            raise AnnouncementValidationError(f"Keep the subject under {cls.MAX_SUBJECT_LENGTH} characters.")
        if not body:
            raise AnnouncementValidationError("Add a message.")
        if len(body) > cls.MAX_BODY_LENGTH:
            raise AnnouncementValidationError(f"Keep the message under {cls.MAX_BODY_LENGTH} characters.")
        return {"kind": parsed_kind, "subject": subject, "body": body}

    # -- Recipients -------------------------------------------------------

    @staticmethod
    def list_recipients(kind: AnnouncementKind) -> list[AnnouncementRecipient]:
        stmt = (
            select(Account.id, Account.email)
            .where(Account.status == AccountStatus.ACTIVE, Account.email.is_not(None), Account.email != "")
            .order_by(Account.created_at)
        )
        if kind is AnnouncementKind.FEATURE:
            opted_out = select(IetfAnnouncementOptOut.account_id)
            stmt = stmt.where(Account.id.not_in(opted_out))
        return [{"account_id": row.id, "email": row.email} for row in db.session.execute(stmt)]

    @classmethod
    def recipient_counts(cls) -> AnnouncementCounts:
        return {
            "maintenance": len(cls.list_recipients(AnnouncementKind.MAINTENANCE)),
            "feature": len(cls.list_recipients(AnnouncementKind.FEATURE)),
        }

    # -- Sending ----------------------------------------------------------

    @classmethod
    def send(cls, draft: AnnouncementDraft, sender: Account, public_base_url: str) -> IetfAnnouncement:
        """Record the announcement and queue its delivery. Refuses an
        identical announcement sent in the last DUPLICATE_WINDOW, which is
        what a double-click or a retried request would produce."""
        from tasks.prism_announcement_mail_task import send_prism_announcement_task

        since = naive_utc_now() - cls.DUPLICATE_WINDOW
        duplicate = db.session.scalar(
            select(IetfAnnouncement.id).where(
                IetfAnnouncement.kind == draft["kind"].value,
                IetfAnnouncement.subject == draft["subject"],
                IetfAnnouncement.body == draft["body"],
                IetfAnnouncement.created_at >= since,
            )
        )
        if duplicate:
            raise DuplicateAnnouncementError("This announcement was already sent in the last 10 minutes.")

        recipients = cls.list_recipients(draft["kind"])
        if not recipients:
            raise AnnouncementValidationError("No one would receive this announcement.")

        announcement = IetfAnnouncement(
            kind=draft["kind"].value,
            subject=draft["subject"],
            body=draft["body"],
            sent_by_account_id=sender.id,
            recipient_count=len(recipients),
            sent_count=0,
            failed_count=0,
        )
        db.session.add(announcement)
        db.session.commit()

        send_prism_announcement_task.delay(
            announcement.id, [r["account_id"] for r in recipients], public_base_url.rstrip("/")
        )
        return announcement

    @classmethod
    def render_for(cls, draft: AnnouncementDraft, recipient: AnnouncementRecipient, public_base_url: str) -> str:
        base = public_base_url.rstrip("/")
        unsubscribe_url = (
            cls.unsubscribe_url(base, recipient["account_id"]) if draft["kind"] is AnnouncementKind.FEATURE else None
        )
        return render_announcement_email(
            kind=draft["kind"],
            subject=draft["subject"],
            body=draft["body"],
            logo_url=f"{base}/prism-logo-email.svg",
            unsubscribe_url=unsubscribe_url,
        )

    # -- History ----------------------------------------------------------

    @staticmethod
    def list_history(limit: int = 20) -> list[AnnouncementSummary]:
        rows = db.session.execute(
            select(IetfAnnouncement, Account.email)
            .outerjoin(Account, Account.id == IetfAnnouncement.sent_by_account_id)
            .order_by(IetfAnnouncement.created_at.desc())
            .limit(limit)
        ).all()
        return [
            {
                "id": a.id,
                "kind": a.kind,
                "subject": a.subject,
                "body": a.body,
                "sent_by": email,
                "created_at": a.created_at.isoformat() + "Z",
                "recipient_count": a.recipient_count,
                "sent_count": a.sent_count,
                "failed_count": a.failed_count,
            }
            for a, email in rows
        ]

    # -- Unsubscribe ------------------------------------------------------

    @staticmethod
    def unsubscribe_token(account_id: str) -> str:
        message = f"prism-announcement-unsubscribe:{account_id}".encode()
        return hmac.new(dify_config.SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()

    @classmethod
    def verify_unsubscribe_token(cls, account_id: str, token: str) -> bool:
        if not account_id or not token:
            return False
        return hmac.compare_digest(cls.unsubscribe_token(account_id), token)

    @classmethod
    def unsubscribe_url(cls, public_base_url: str, account_id: str) -> str:
        query = urlencode({"a": account_id, "t": cls.unsubscribe_token(account_id)})
        return f"{public_base_url.rstrip('/')}/unsubscribe?{query}"

    @staticmethod
    def is_opted_out(account_id: str) -> bool:
        return (
            db.session.scalar(select(IetfAnnouncementOptOut.id).where(IetfAnnouncementOptOut.account_id == account_id))
            is not None
        )

    @staticmethod
    def set_opted_out(account_id: str, opted_out: bool) -> None:
        existing = db.session.scalar(
            select(IetfAnnouncementOptOut).where(IetfAnnouncementOptOut.account_id == account_id)
        )
        if opted_out and existing is None:
            db.session.add(IetfAnnouncementOptOut(account_id=account_id))
        elif not opted_out and existing is not None:
            db.session.delete(existing)
        db.session.commit()


def _body_to_html(body: str) -> str:
    """Plain text from the admin to email HTML: escaped first, so nothing
    they type is ever interpreted as markup, then blank lines become
    paragraphs, single newlines become <br>, and bare URLs become links."""

    def linkify(escaped: str) -> str:
        return _URL_PATTERN.sub(
            lambda m: f'<a href="{m.group(0)}" style="color:#6350ca;">{m.group(0)}</a>',
            escaped,
        )

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body.replace("\r\n", "\n")) if p.strip()]
    return "\n".join(
        f'<p style="margin:0 0 14px;">{linkify(html.escape(p)).replace(chr(10), "<br>")}</p>' for p in paragraphs
    )


def render_announcement_email(
    *,
    kind: AnnouncementKind,
    subject: str,
    body: str,
    logo_url: str,
    unsubscribe_url: str | None,
) -> str:
    if unsubscribe_url:
        footer = (
            "You're receiving this because you have a Prism account. "
            f'<a href="{html.escape(unsubscribe_url)}" style="color:#676f83;">Unsubscribe from product updates</a>.'
        )
    else:
        footer = "You're receiving this service notice because you have a Prism account."
    return (
        _TEMPLATE_PATH.read_text(encoding="utf-8")
        .replace("__LOGO_URL__", html.escape(logo_url))
        .replace("__KIND_LABEL__", html.escape(_KIND_LABELS[kind]))
        .replace("__SUBJECT__", html.escape(subject))
        .replace("__FOOTER_HTML__", footer)
        .replace("__BODY_HTML__", _body_to_html(body))
    )
