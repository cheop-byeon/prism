"""The Shared answers page: every Prism investigation its owner has shared,
browsable in one place like a Q&A site, rather than listed in everyone's
session sidebar.

Each entry shows the question, a short preview of the first answer, tags
made from what the answers cite (RFCs and drafts), the author's name (never
the email), and how many people found it helpful. Search covers titles,
questions and answers. Viewing a full answer still goes through
AgenticRagSessionService.get_session_for_view, read-only.

Sharing is decided per session by its owner (IetfAgenticSessionShare); this
service only reads what is shared, plus the "helpful" votes in
prism_answer_votes.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from operator import itemgetter

from sqlalchemy import func, or_, select

from extensions.ext_database import db
from models import Account
from models.enums import ConversationFromSource
from models.ietf_agentic_session_share import IetfAgenticSessionShare
from models.model import Conversation, Message
from models.prism_answer_vote import PrismAnswerVote
from services.agentic_rag_session_service import _PRISM_APP_ID

PAGE_SIZE = 20
# The page sorts and filters in Python over the most recent shared sessions.
# Plenty for a community of hundreds; past that, move tags into a table.
_MAX_CANDIDATES = 400
_TAGS_PER_ANSWER = 5
_PREVIEW_CHARS = 240
_RFC_RE = re.compile(r"\bRFC[\s-]?(\d{3,5})\b", re.IGNORECASE)
_DRAFT_RE = re.compile(r"\b(draft-[a-z0-9]+(?:-[a-z0-9]+)+)\b", re.IGNORECASE)
_DRAFT_VERSION_RE = re.compile(r"-\d{2}$")
_CITATION_RE = re.compile(r"\[\d+(?:\s*[,–-]\s*\d+)*\]")
_MARKDOWN_RE = re.compile(r"[#*_`>|]+")
_PROCESS_NOTE_RE = re.compile(
    r"^(I'll|I will|I've|I have|Let me|Now\b)|\b(tool|tools)\b.{0,60}\b(error|couldn't|could not|failed)\b",
    re.IGNORECASE,
)
SORTS = ("newest", "helpful")


class SharedAnswerError(ValueError):
    """A request the user can fix; the message is shown as-is."""


@dataclass
class _Entry:
    conversation: Conversation
    author_id: str
    author_name: str


def extract_tags(texts: list[str]) -> list[str]:
    """The RFCs and drafts a session cites most, most-cited first:
    "RFC 9293", "draft-ietf-quic-transport" (version suffix dropped, so
    every revision counts as one draft)."""
    counts: Counter[str] = Counter()
    for text in texts:
        if not text:
            continue
        for number in _RFC_RE.findall(text):
            counts[f"RFC {int(number)}"] += 1
        for draft in _DRAFT_RE.findall(text):
            counts[_DRAFT_VERSION_RE.sub("", draft.lower())] += 1
    return [tag for tag, _ in counts.most_common(_TAGS_PER_ANSWER)]


def _answer_start(answer: str) -> str:
    """The answer from its first real paragraph on. The research agent
    sometimes opens with a heading or a note about its own process ("The
    verify tool hit an error…", "I'll now compile my answer…"), which says
    nothing about the question."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", answer) if p.strip()]
    for i, paragraph in enumerate(paragraphs):
        if paragraph.startswith("#") or _PROCESS_NOTE_RE.search(paragraph[:200]):
            continue
        return "\n\n".join(paragraphs[i:])
    return answer


def preview(answer: str | None) -> str:
    """The first answer as plain text, shortened: no process notes, no
    citation numbers, no markdown symbols."""
    text = _CITATION_RE.sub("", _answer_start(answer or ""))
    text = _MARKDOWN_RE.sub("", text)
    text = " ".join(text.split())
    if len(text) <= _PREVIEW_CHARS:
        return text
    return text[:_PREVIEW_CHARS].rsplit(" ", 1)[0] + "…"


def _display_name(account_name: str | None) -> str:
    """The author's name as other users see it. Email sign-up stores the
    email address as the account name, so a name that looks like one is
    hidden too: the privacy notice promises emails are never shown."""
    name = (account_name or "").strip()
    if not name or "@" in name:
        return "A Prism user"
    return name


def _shared_conversations_query():
    return (
        select(Conversation, Account.id, Account.name)
        .join(IetfAgenticSessionShare, IetfAgenticSessionShare.conversation_id == Conversation.id)
        .join(Account, Account.id == Conversation.from_account_id)
        .where(
            IetfAgenticSessionShare.shared.is_(True),
            Conversation.app_id == _PRISM_APP_ID,
            Conversation.from_source == ConversationFromSource.CONSOLE,
            Conversation.is_deleted.is_(False),
        )
    )


class PrismSharedAnswersService:
    @staticmethod
    def browse(*, account: Account, query: str = "", tag: str = "", sort: str = "newest", page: int = 1) -> dict:
        if sort not in SORTS:
            raise SharedAnswerError(f"sort must be one of {', '.join(SORTS)}")
        page = max(1, page)
        stmt = _shared_conversations_query()
        term = query.strip()
        if term:
            like = f"%{term}%"
            matching = (
                select(Message.conversation_id)
                .where(or_(Message.query.ilike(like), Message.answer.ilike(like)))
                .scalar_subquery()
            )
            stmt = stmt.where(or_(Conversation.name.ilike(like), Conversation.id.in_(matching)))
        rows = db.session.execute(stmt.order_by(Conversation.updated_at.desc()).limit(_MAX_CANDIDATES)).all()
        entries = [_Entry(conversation, author_id, _display_name(name)) for conversation, author_id, name in rows]
        ids = [e.conversation.id for e in entries]

        messages: dict[str, list[Message]] = {}
        if ids:
            for message in db.session.scalars(
                select(Message).where(Message.conversation_id.in_(ids)).order_by(Message.created_at.asc())
            ):
                messages.setdefault(message.conversation_id, []).append(message)

        votes: dict[str, int] = {}
        mine: set[str] = set()
        if ids:
            votes = dict(
                db.session.execute(
                    select(PrismAnswerVote.conversation_id, func.count())
                    .where(PrismAnswerVote.conversation_id.in_(ids))
                    .group_by(PrismAnswerVote.conversation_id)
                ).all()
            )
            mine = set(
                db.session.scalars(
                    select(PrismAnswerVote.conversation_id).where(
                        PrismAnswerVote.conversation_id.in_(ids), PrismAnswerVote.account_id == account.id
                    )
                )
            )

        items = []
        tag_counts: Counter[str] = Counter()
        for entry in entries:
            turns = messages.get(entry.conversation.id, [])
            if not turns:
                continue
            tags = extract_tags(
                [entry.conversation.name or ""] + [t.query or "" for t in turns] + [t.answer or "" for t in turns]
            )
            tag_counts.update(tags)
            if tag and tag not in tags:
                continue
            items.append(
                {
                    "id": entry.conversation.id,
                    "title": entry.conversation.name or turns[0].query,
                    "question": turns[0].query,
                    "preview": preview(turns[0].answer),
                    "tags": tags,
                    "turns": len(turns),
                    "author": entry.author_name,
                    "is_mine": entry.author_id == account.id,
                    "helpful": votes.get(entry.conversation.id, 0),
                    "voted": entry.conversation.id in mine,
                    "updated_at": entry.conversation.updated_at.isoformat() + "Z",
                }
            )
        if sort == "helpful":
            items.sort(key=itemgetter("helpful", "updated_at"), reverse=True)

        start = (page - 1) * PAGE_SIZE
        return {
            "answers": items[start : start + PAGE_SIZE],
            "total": len(items),
            "page": page,
            "page_size": PAGE_SIZE,
            "popular_tags": [{"tag": t, "count": c} for t, c in tag_counts.most_common(12)],
        }

    @staticmethod
    def set_helpful(*, account: Account, conversation_id: str, helpful: bool) -> dict:
        row = db.session.execute(
            _shared_conversations_query()
            .with_only_columns(Conversation.from_account_id)
            .where(Conversation.id == conversation_id)
        ).first()
        if row is None:
            raise SharedAnswerError("This answer isn't shared.")
        if row[0] == account.id:
            raise SharedAnswerError("You can't vote on your own answer.")
        existing = db.session.scalar(
            select(PrismAnswerVote).where(
                PrismAnswerVote.conversation_id == conversation_id, PrismAnswerVote.account_id == account.id
            )
        )
        if helpful and existing is None:
            db.session.add(PrismAnswerVote(conversation_id=conversation_id, account_id=account.id))
        elif not helpful and existing is not None:
            db.session.delete(existing)
        db.session.commit()
        return PrismSharedAnswersService.helpful_state(account=account, conversation_id=conversation_id)

    @staticmethod
    def helpful_state(*, account: Account, conversation_id: str) -> dict:
        count = db.session.scalar(
            select(func.count()).select_from(PrismAnswerVote).where(PrismAnswerVote.conversation_id == conversation_id)
        )
        voted = db.session.scalar(
            select(PrismAnswerVote.id).where(
                PrismAnswerVote.conversation_id == conversation_id, PrismAnswerVote.account_id == account.id
            )
        )
        return {"helpful": count or 0, "voted": voted is not None}

    @staticmethod
    def author_name(conversation: Conversation) -> str:
        return _display_name(db.session.scalar(select(Account.name).where(Account.id == conversation.from_account_id)))
