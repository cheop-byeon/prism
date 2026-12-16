"""The Shared answers page: tags, previews and helpful votes."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from services import prism_shared_answers_service as svc
from services.prism_shared_answers_service import PrismSharedAnswersService, SharedAnswerError, extract_tags, preview

ME = SimpleNamespace(id="me")


@pytest.fixture
def db():
    with patch.object(svc, "db") as mock_db:
        yield mock_db


class TestTags:
    def test_rfcs_and_drafts_most_cited_first(self):
        tags = extract_tags(
            [
                "Why was INIT_CWND set to 4 in RFC 3390?",
                "RFC3390 raised it; RFC 5681 restates it. See draft-ietf-tcpm-initcwnd-02 and RFC-3390.",
                "draft-ietf-tcpm-initcwnd-05 was the proposal",
            ]
        )
        assert tags[0] == "RFC 3390"
        assert set(tags) == {"RFC 3390", "RFC 5681", "draft-ietf-tcpm-initcwnd"}

    def test_draft_revisions_count_as_one_draft(self):
        assert extract_tags(["draft-ietf-quic-transport-27 vs draft-ietf-quic-transport-29"]) == [
            "draft-ietf-quic-transport"
        ]

    def test_leading_zeros_and_case_are_normalised(self):
        assert extract_tags(["rfc 0793 and RFC793"]) == ["RFC 793"]

    def test_at_most_five_tags(self):
        assert len(extract_tags([" ".join(f"RFC {n}" for n in range(1000, 1010))])) == 5

    def test_nothing_cited(self):
        assert extract_tags(["", "no specs here"]) == []


class TestPreview:
    def test_citations_and_markdown_are_removed(self):
        assert preview("**Short answer:** the window was raised [1][2, 3] in `RFC 3390`.") == (
            "Short answer: the window was raised in RFC 3390."
        )

    def test_long_answers_are_cut_at_a_word(self):
        text = preview("word " * 200)
        assert text.endswith("…")
        assert len(text) <= svc._PREVIEW_CHARS + 1
        assert not text[:-1].endswith(" ")

    def test_empty(self):
        assert preview(None) == ""

    @pytest.mark.parametrize(
        "opening",
        [
            'The verify tool hit a transient infrastructure error ("Response ended prematurely").',
            "I'll now compile my answer based on the evidence I've gathered.",
            "# Audited Answer: Evolution of DNSSEC",
            "The `cite_iddiff_url` tool couldn't pinpoint the exact hunk.",
        ],
    )
    def test_process_notes_and_headings_are_skipped(self, opening):
        assert preview(f"{opening}\n\nNSEC3 was introduced to stop zone walking.") == (
            "NSEC3 was introduced to stop zone walking."
        )

    def test_an_answer_that_is_only_a_note_is_still_shown(self):
        assert preview("I'll answer from what I have.") == "I'll answer from what I have."


class TestHelpful:
    def test_unshared_session_cant_be_voted_on(self, db):
        db.session.execute.return_value.first.return_value = None
        with pytest.raises(SharedAnswerError, match="isn't shared"):
            PrismSharedAnswersService.set_helpful(account=ME, conversation_id="c1", helpful=True)
        db.session.add.assert_not_called()

    def test_owner_cant_vote_on_own_answer(self, db):
        db.session.execute.return_value.first.return_value = ("me",)
        with pytest.raises(SharedAnswerError, match="your own"):
            PrismSharedAnswersService.set_helpful(account=ME, conversation_id="c1", helpful=True)
        db.session.add.assert_not_called()

    def test_vote_is_added_once(self, db):
        db.session.execute.return_value.first.return_value = ("someone-else",)
        db.session.scalar.side_effect = [None, 1, "vote-id"]
        state = PrismSharedAnswersService.set_helpful(account=ME, conversation_id="c1", helpful=True)
        vote = db.session.add.call_args.args[0]
        assert (vote.conversation_id, vote.account_id) == ("c1", "me")
        assert state == {"helpful": 1, "voted": True}

    def test_existing_vote_isnt_duplicated(self, db):
        db.session.execute.return_value.first.return_value = ("someone-else",)
        db.session.scalar.side_effect = [MagicMock(), 1, "vote-id"]
        PrismSharedAnswersService.set_helpful(account=ME, conversation_id="c1", helpful=True)
        db.session.add.assert_not_called()

    def test_vote_can_be_taken_back(self, db):
        existing = MagicMock()
        db.session.execute.return_value.first.return_value = ("someone-else",)
        db.session.scalar.side_effect = [existing, 0, None]
        state = PrismSharedAnswersService.set_helpful(account=ME, conversation_id="c1", helpful=False)
        db.session.delete.assert_called_once_with(existing)
        assert state == {"helpful": 0, "voted": False}


class TestBrowse:
    def test_unknown_sort_is_refused(self, db):
        with pytest.raises(SharedAnswerError):
            PrismSharedAnswersService.browse(account=ME, sort="random")
        db.session.execute.assert_not_called()

    def test_author_is_a_name_never_an_email(self, db):
        db.session.scalar.return_value = None
        assert PrismSharedAnswersService.author_name(SimpleNamespace(from_account_id="x")) == "A Prism user"
        db.session.scalar.return_value = "Ada Lovelace"
        assert PrismSharedAnswersService.author_name(SimpleNamespace(from_account_id="x")) == "Ada Lovelace"

    def test_email_sign_up_name_is_not_shown(self, db):
        # Email sign-up stores the address as the account name.
        db.session.scalar.return_value = "ada@example.org"
        assert PrismSharedAnswersService.author_name(SimpleNamespace(from_account_id="x")) == "A Prism user"
