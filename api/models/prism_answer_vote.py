import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, DefaultFieldsMixin
from .types import StringUUID


class PrismAnswerVote(DefaultFieldsMixin, Base):
    """One account marking one shared Prism investigation as helpful, on
    the Shared answers page. One vote per account per session; owners
    can't vote on their own. See services/prism_shared_answers_service.py."""

    __tablename__ = "prism_answer_votes"
    __table_args__ = (
        sa.UniqueConstraint("conversation_id", "account_id", name="prism_answer_votes_conversation_account_key"),
        sa.Index("prism_answer_votes_conversation_id_idx", "conversation_id"),
    )

    conversation_id: Mapped[str] = mapped_column(StringUUID, nullable=False)
    account_id: Mapped[str] = mapped_column(StringUUID, nullable=False)
