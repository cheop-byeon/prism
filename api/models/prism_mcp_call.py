import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, DefaultFieldsMixin
from .types import StringUUID


class PrismMcpCall(DefaultFieldsMixin, Base):
    """One MCP tool call, for the Usage page. Records who called which tool,
    how long it took and whether it failed; never the arguments or the
    result, which can hold what someone was researching."""

    __tablename__ = "prism_mcp_calls"
    __table_args__ = (sa.Index("prism_mcp_calls_created_at_idx", "created_at"),)

    account_id: Mapped[str] = mapped_column(StringUUID, nullable=False)
    tool: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    duration_ms: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    is_error: Mapped[bool] = mapped_column(sa.Boolean, nullable=False, server_default=sa.text("false"))
