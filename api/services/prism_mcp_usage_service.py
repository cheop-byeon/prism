"""MCP tool calls for the Usage page: who uses Prism from their own AI
assistant, with which tools, how fast, how often it fails.

Calls cost nothing in model credits (Prism makes no model call over MCP),
so this counts calls rather than tokens or cost. Arguments and results are
never stored: they can hold what someone is researching."""

from datetime import timedelta

from sqlalchemy import case, func, select

from extensions.ext_database import db
from libs.datetime_utils import naive_utc_now
from models.account import Account
from models.prism_mcp_call import PrismMcpCall


class PrismMcpUsageService:
    @staticmethod
    def record(account_id: str, tool: str, duration_ms: int, is_error: bool) -> None:
        db.session.add(
            PrismMcpCall(account_id=account_id, tool=tool[:64], duration_ms=max(0, duration_ms), is_error=is_error)
        )
        db.session.commit()

    @staticmethod
    def stats(*, days: int = 30) -> dict:
        since = naive_utc_now() - timedelta(days=days)
        recent = PrismMcpCall.created_at >= since
        errors = func.sum(case((PrismMcpCall.is_error, 1), else_=0))

        totals = db.session.execute(
            select(func.count(), func.count(func.distinct(PrismMcpCall.account_id)), errors).where(recent)
        ).one()
        by_tool = db.session.execute(
            select(
                PrismMcpCall.tool,
                func.count(),
                errors,
                func.percentile_cont(0.5).within_group(PrismMcpCall.duration_ms),
            )
            .where(recent)
            .group_by(PrismMcpCall.tool)
            .order_by(func.count().desc())
        ).all()
        by_account = db.session.execute(
            select(Account.email, func.count(), func.max(PrismMcpCall.created_at))
            .join(Account, Account.id == PrismMcpCall.account_id)
            .where(recent)
            .group_by(Account.email)
            .order_by(func.count().desc())
            .limit(50)
        ).all()
        return {
            "calls": totals[0],
            "accounts": totals[1],
            "errors": int(totals[2] or 0),
            "by_tool": [
                {"tool": tool, "calls": calls, "errors": int(errs or 0), "median_ms": int(median or 0)}
                for tool, calls, errs, median in by_tool
            ],
            "by_account": [
                {"email": email, "calls": calls, "last_call": last.isoformat() if last else None}
                for email, calls, last in by_account
            ],
        }
