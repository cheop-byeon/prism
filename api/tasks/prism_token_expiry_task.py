"""Daily reminder to owners of Prism access tokens that expire within a week.

Scheduled by Celery beat (see extensions/ext_celery.py). Each token gets at
most one reminder: expiry_reminder_sent_at is set once the mail is sent,
so a failed send is retried on the next run.
"""

import html
import logging
import os

from celery import shared_task

from configs import dify_config
from extensions.ext_database import db
from extensions.ext_mail import mail
from libs.datetime_utils import naive_utc_now
from models import Account
from services.prism_access_token_service import PrismAccessTokenService

logger = logging.getLogger(__name__)

_BODY_STYLE = (
    "font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#1d1d1f;line-height:1.5;"
    "max-width:560px;margin:0 auto;padding:24px"
)
_BUTTON_STYLE = (
    "display:inline-block;background:#5b4fd6;color:#fff;text-decoration:none;padding:10px 16px;border-radius:8px"
)


def _prism_url() -> str:
    """Where a user manages their tokens: PRISM_PUBLIC_URL if set, else the
    console origin plus Prism's URL prefix."""
    explicit = os.environ.get("PRISM_PUBLIC_URL", "").rstrip("/")
    if explicit:
        return explicit
    base = (dify_config.CONSOLE_WEB_URL or "http://localhost:3000").rstrip("/")
    return base + os.environ.get("PRISM_URL_PREFIX", "/prism").rstrip("/")


def render_reminder(*, name: str, expires_on: str, url: str) -> tuple[str, str]:
    """(subject, html) for one expiring token."""
    subject = f'Your Prism access token "{name}" expires on {expires_on}'
    safe_name = html.escape(name)
    safe_url = html.escape(url, quote=True)
    body = (
        '<!DOCTYPE html>\n<html><body style="' + _BODY_STYLE + '">'
        f"<p>Your Prism access token <strong>{safe_name}</strong> expires on "
        f"<strong>{html.escape(expires_on)}</strong>.</p>"
        "<p>After that, the AI assistant you connected with it (Claude Code, VS Code, Cursor or another) "
        "can no longer reach Prism.</p>"
        "<p>To keep it working, create a new token and paste it into your assistant's settings in place "
        "of the old one. It takes about a minute.</p>"
        f'<p><a href="{safe_url}/#connect" style="{_BUTTON_STYLE}">Create a new token</a></p>'
        '<p style="color:#6e6e73;font-size:13px">If you no longer use this token, you can ignore this email; '
        "it stops working on its own.</p>"
        "</body></html>"
    )
    return subject, body


@shared_task(queue="mail")
def send_prism_token_expiry_reminders() -> int:
    if not mail.is_inited():
        return 0
    url = _prism_url()
    sent = 0
    for token in PrismAccessTokenService.due_for_reminder():
        account = db.session.get(Account, token.account_id)
        if account is None or not account.email:
            continue
        subject, body = render_reminder(name=token.name, expires_on=token.expires_at.strftime("%d %B %Y"), url=url)
        try:
            mail.send(to=account.email, subject=subject, html=body)
        except Exception:
            logger.exception("Prism token expiry reminder failed for token %s", token.id)
            continue
        token.expiry_reminder_sent_at = naive_utc_now()
        db.session.commit()
        sent += 1
    return sent
