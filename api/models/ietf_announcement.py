import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, DefaultFieldsMixin
from .types import StringUUID


class IetfAnnouncement(DefaultFieldsMixin, Base):
    """One email announcement a Prism admin sent to registered users -- the
    send log behind the Users page's announcement history, and the record
    the duplicate-send guard checks against.

    kind is "maintenance" (a service notice every active account receives)
    or "feature" (product news, which skips accounts listed in
    IetfAnnouncementOptOut). sent_count/failed_count are advanced by the
    Celery task as it delivers, so the history shows real progress rather
    than only "queued".
    """

    __tablename__ = "ietf_announcements"
    __table_args__ = (sa.Index("ietf_announcements_created_at_idx", "created_at"),)

    kind: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    subject: Mapped[str] = mapped_column(sa.String(255), nullable=False)
    body: Mapped[str] = mapped_column(sa.Text, nullable=False)
    sent_by_account_id: Mapped[str] = mapped_column(StringUUID, nullable=False)
    recipient_count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    sent_count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)
    failed_count: Mapped[int] = mapped_column(sa.Integer, nullable=False, default=0)

    def __repr__(self) -> str:
        return f"<IetfAnnouncement id={self.id} kind={self.kind} subject={self.subject!r}>"


class IetfAnnouncementOptOut(DefaultFieldsMixin, Base):
    """An account that unsubscribed from feature announcements. A row's
    presence means opted out; there is no row for anyone still subscribed,
    so every existing account starts subscribed with no backfill.
    Maintenance notices ignore this table.
    """

    __tablename__ = "ietf_announcement_optouts"
    __table_args__ = (sa.UniqueConstraint("account_id", name="ietf_announcement_optouts_account_id_key"),)

    account_id: Mapped[str] = mapped_column(StringUUID, nullable=False)

    def __repr__(self) -> str:
        return f"<IetfAnnouncementOptOut account_id={self.account_id}>"
