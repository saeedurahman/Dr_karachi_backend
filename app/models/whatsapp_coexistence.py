"""Latest WhatsApp Business App coexistence status, one row per WABA."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database_base import Base
from app.models.base import TimestampMixin


class WhatsAppCoexistenceStatus(TimestampMixin, Base):
    """Most recent coexistence-related account_update event."""

    __tablename__ = "whatsapp_coexistence_status"

    waba_id: Mapped[str] = mapped_column(String(64), primary_key=True)

    # Meta account_update event, e.g. PARTNER_ADDED, PARTNER_REMOVED
    event: Mapped[str] = mapped_column(String(64), nullable=False)

    # disconnection_info from PARTNER_REMOVED, e.g. PRIMARY_INACTIVITY / SYSTEM
    reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    initiated_by: Mapped[str | None] = mapped_column(String(32), nullable=True)

    event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    def __repr__(self) -> str:
        return f"<WhatsAppCoexistenceStatus waba_id={self.waba_id!r} event={self.event!r}>"
