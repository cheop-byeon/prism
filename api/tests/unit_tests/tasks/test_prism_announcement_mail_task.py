from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import tasks.prism_announcement_mail_task as task_module


@pytest.fixture
def harness(monkeypatch):
    announcement = SimpleNamespace(kind="feature", subject="New view", body="Try it")
    session = MagicMock()
    session.get.return_value = announcement
    session.execute.return_value.all.return_value = [
        SimpleNamespace(id="a1", email="one@example.org"),
        SimpleNamespace(id="a2", email="two@example.org"),
    ]
    email_service = MagicMock()
    counts: list[tuple[int, int]] = []

    monkeypatch.setattr(task_module, "db", SimpleNamespace(session=session))
    monkeypatch.setattr(task_module, "mail", SimpleNamespace(is_inited=lambda: True))
    monkeypatch.setattr(task_module, "get_email_i18n_service", lambda: email_service)
    monkeypatch.setattr(task_module, "SEND_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(task_module, "_add_counts", lambda _id, *, sent, failed: counts.append((sent, failed)))
    render = staticmethod(lambda _draft, r, _base: f"<p>{r['email']}</p>")
    monkeypatch.setattr(task_module.PrismAnnouncementService, "render_for", render)
    monkeypatch.setattr(task_module.PrismAnnouncementService, "is_opted_out", staticmethod(lambda _account_id: False))
    return SimpleNamespace(session=session, email_service=email_service, counts=counts)


def test_sends_one_separate_email_per_recipient(harness):
    task_module.send_prism_announcement_task.run("ann-1", ["a1", "a2"], "https://p.example")

    sent_to = [c.kwargs["to"] for c in harness.email_service.send_raw_email.call_args_list]
    assert sent_to == ["one@example.org", "two@example.org"]
    assert harness.counts == [(1, 0), (1, 0)]


def test_skips_accounts_that_unsubscribed_after_queueing(harness, monkeypatch):
    monkeypatch.setattr(
        task_module.PrismAnnouncementService, "is_opted_out", staticmethod(lambda account_id: account_id == "a2")
    )

    task_module.send_prism_announcement_task.run("ann-1", ["a1", "a2"], "https://p.example")

    assert harness.email_service.send_raw_email.call_count == 1
    assert harness.counts == [(1, 0), (0, 1)]


def test_counts_accounts_gone_since_queueing_as_not_delivered(harness):
    task_module.send_prism_announcement_task.run("ann-1", ["a1", "a2", "deleted"], "https://p.example")

    assert harness.counts[0] == (0, 1)
    assert sum(sent for sent, _ in harness.counts) == 2


def test_one_failed_send_does_not_stop_the_rest(harness):
    harness.email_service.send_raw_email.side_effect = [RuntimeError("bounce"), None]

    task_module.send_prism_announcement_task.run("ann-1", ["a1", "a2"], "https://p.example")

    assert harness.counts == [(0, 1), (1, 0)]


def test_marks_everything_undelivered_when_mail_is_not_configured(harness, monkeypatch):
    monkeypatch.setattr(task_module, "mail", SimpleNamespace(is_inited=lambda: False))

    task_module.send_prism_announcement_task.run("ann-1", ["a1", "a2"], "https://p.example")

    harness.email_service.send_raw_email.assert_not_called()
    assert harness.counts == [(0, 2)]
