"""Delivers one Prism announcement (see services/prism_announcement_service.py)
in a Celery worker, one email per recipient.

Runs as a single sequential task rather than parallel batches so the send
rate stays under the mail provider's limit (Resend's default is 2 requests
a second) no matter how many workers are running. Progress goes into the
announcement's sent_count/failed_count with atomic UPDATEs, so the admin's
history shows how far delivery has got.

Registered with the worker via extensions/ext_celery.py's `imports` list.
"""

import logging
import time

from celery import shared_task
from sqlalchemy import select, update

from extensions.ext_database import db
from extensions.ext_mail import mail
from libs.email_i18n import get_email_i18n_service
from models.account import Account, AccountStatus
from models.ietf_announcement import IetfAnnouncement
from services.prism_announcement_service import (
    AnnouncementDraft,
    AnnouncementKind,
    PrismAnnouncementService,
)

logger = logging.getLogger(__name__)

SEND_INTERVAL_SECONDS = 0.6


@shared_task(queue="mail")
def send_prism_announcement_task(announcement_id: str, account_ids: list[str], public_base_url: str) -> None:
    announcement = db.session.get(IetfAnnouncement, announcement_id)
    if announcement is None:
        logger.warning("Announcement %s not found; nothing sent", announcement_id)
        return
    if not mail.is_inited():
        logger.error("Mail is not configured; announcement %s not sent", announcement_id)
        _add_counts(announcement_id, sent=0, failed=len(account_ids))
        return

    kind = AnnouncementKind(announcement.kind)
    draft: AnnouncementDraft = {"kind": kind, "subject": announcement.subject, "body": announcement.body}
    email_service = get_email_i18n_service()

    rows = db.session.execute(
        select(Account.id, Account.email).where(Account.id.in_(account_ids), Account.status == AccountStatus.ACTIVE)
    ).all()
    # An account banned, deleted or (for feature news) unsubscribed between
    # queueing and sending is skipped and counted in failed_count (shown as
    # "not delivered"), so sent + failed always reaches recipient_count.
    skipped = len(account_ids) - len(rows)
    if skipped:
        _add_counts(announcement_id, sent=0, failed=skipped)

    for index, row in enumerate(rows):
        if kind is AnnouncementKind.FEATURE and PrismAnnouncementService.is_opted_out(row.id):
            _add_counts(announcement_id, sent=0, failed=1)
            continue
        try:
            html_content = PrismAnnouncementService.render_for(
                draft,
                {"account_id": row.id, "email": row.email},
                public_base_url,
            )
            email_service.send_raw_email(to=row.email, subject=announcement.subject, html_content=html_content)
            _add_counts(announcement_id, sent=1, failed=0)
        except Exception:
            logger.exception("Announcement %s: sending to account %s failed", announcement_id, row.id)
            _add_counts(announcement_id, sent=0, failed=1)
        if index < len(rows) - 1:
            time.sleep(SEND_INTERVAL_SECONDS)

    logger.info("Announcement %s delivered to %d of %d accounts", announcement_id, len(rows), len(account_ids))


def _add_counts(announcement_id: str, *, sent: int, failed: int) -> None:
    db.session.execute(
        update(IetfAnnouncement)
        .where(IetfAnnouncement.id == announcement_id)
        .values(
            sent_count=IetfAnnouncement.sent_count + sent,
            failed_count=IetfAnnouncement.failed_count + failed,
        )
    )
    db.session.commit()
