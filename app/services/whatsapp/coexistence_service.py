"""WhatsApp Business App coexistence webhook handling.

One phone number is used by both the WhatsApp Business app (staff) and the Cloud
API (this backend). Handles the webhook fields that only exist in that setup:

- smb_message_echoes: messages staff send from the Business app
- history: chat history sync chunks after onboarding
- smb_app_state_sync: Business app contacts
- account_update: connect / disconnect events

Guarantees:
- Never raises: each change runs in its own savepoint.
- Idempotent: messages are deduplicated by wamid, and stale contact/account
  events are ignored.
- Never sends anything, never emits notifications, never touches consent,
  last_inbound_at (24h window) or the auto-reply rate limit counters.
- Like the rest of the message log, stores metadata only (no message bodies).
"""
from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.whatsapp_coexistence import WhatsAppCoexistenceStatus
from app.models.whatsapp_conversation import ConversationMode, WhatsAppConversation
from app.models.whatsapp_message import (
    WhatsAppMessage,
    WhatsAppMessageDirection,
    WhatsAppMessageSource,
    WhatsAppMessageStatus,
    WhatsAppMessageType,
)
from app.services.whatsapp.auto_reply_service import HUMAN_HANDOFF_DURATION_HOURS
from app.services.whatsapp.message_log_service import (
    _clean_phone_lenient,
    _mask_phone,
    _parse_timestamp,
)

COEXISTENCE_FIELDS = frozenset(
    {"smb_message_echoes", "history", "smb_app_state_sync", "account_update"}
)

# account_update events that describe the coexistence link. Meta documents
# PRIMARY_INACTIVITY as a disconnection reason on PARTNER_REMOVED; it is also
# accepted as an event name.
ACCOUNT_EVENTS = frozenset(
    {
        "PARTNER_ADDED",
        "PARTNER_REMOVED",
        "PRIMARY_INACTIVITY",
        "ACCOUNT_RECONNECTED",
        "ACCOUNT_OFFBOARDED",
    }
)
DISCONNECT_EVENTS = frozenset({"PARTNER_REMOVED", "PRIMARY_INACTIVITY", "ACCOUNT_OFFBOARDED"})

HISTORY_STATUS_MAP = {
    "PENDING": WhatsAppMessageStatus.queued,
    "SENT": WhatsAppMessageStatus.sent,
    "DELIVERED": WhatsAppMessageStatus.delivered,
    "READ": WhatsAppMessageStatus.read,
    "PLAYED": WhatsAppMessageStatus.read,
    "ERROR": WhatsAppMessageStatus.failed,
}

INSERT_BATCH_SIZE = 500


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _dicts(value: Any) -> Iterator[dict[str, Any]]:
    """Yield only the dict items of a list; anything else is malformed and skipped."""
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _phone(raw: Any) -> str | None:
    if not isinstance(raw, (str, int)):
        return None
    cleaned = _clean_phone_lenient(str(raw))
    return cleaned if 5 <= len(cleaned) <= 20 else None


def _wamid(raw: Any) -> str | None:
    return raw if isinstance(raw, str) and 0 < len(raw) <= 255 else None


def _message_row(
    wamid: str,
    phone: str,
    direction: WhatsAppMessageDirection,
    raw_type: Any,
    status: WhatsAppMessageStatus,
    source: WhatsAppMessageSource,
    sent: datetime,
) -> dict[str, Any]:
    try:
        message_type = WhatsAppMessageType(str(raw_type).lower())
    except ValueError:
        message_type = WhatsAppMessageType.other

    delivered = status in (WhatsAppMessageStatus.delivered, WhatsAppMessageStatus.read)
    return {
        "id": uuid.uuid4(),
        "wamid": wamid,
        "recipient_phone": phone,
        "direction": direction,
        "message_type": message_type,
        "status": status,
        "source": source.value,
        "sent_at": sent,
        "delivered_at": sent if delivered else None,
        "read_at": sent if status == WhatsAppMessageStatus.read else None,
        # Message time, not sync time, so the log stays chronological
        "created_at": sent,
    }


async def _insert_new_messages(db: AsyncSession, rows: list[dict[str, Any]]) -> set[str]:
    """Insert rows whose wamid is not logged yet. Returns the wamids inserted."""
    unique_rows = list({row["wamid"]: row for row in rows}.values())
    inserted: set[str] = set()
    for start in range(0, len(unique_rows), INSERT_BATCH_SIZE):
        stmt = (
            pg_insert(WhatsAppMessage)
            .values(unique_rows[start : start + INSERT_BATCH_SIZE])
            .on_conflict_do_nothing(index_elements=["wamid"])
            .returning(WhatsAppMessage.wamid)
        )
        inserted.update((await db.execute(stmt)).scalars().all())
    return inserted


async def _pause_bot(db: AsyncSession, phone: str, replied_at: datetime) -> None:
    """Staff replied from the Business app: keep the bot quiet for the handoff period."""
    now = datetime.now(UTC)
    replied_at = min(replied_at, now)
    expires_at = replied_at + timedelta(hours=HUMAN_HANDOFF_DURATION_HOURS)
    if expires_at <= now:
        return  # Late delivery of an old reply

    await db.execute(
        pg_insert(WhatsAppConversation)
        .values(phone=phone, mode=ConversationMode.bot, auto_reply_count=0)
        .on_conflict_do_nothing(index_elements=["phone"])
    )
    conv = await db.get(WhatsAppConversation, phone)

    if conv.mode != ConversationMode.human_agent:
        conv.mode = ConversationMode.human_agent
        conv.handoff_requested_at = replied_at
        conv.handoff_expires_at = expires_at
    elif conv.handoff_expires_at is None or conv.handoff_expires_at < expires_at:
        conv.handoff_expires_at = expires_at
    await db.flush()


async def _handle_message_echoes(
    db: AsyncSession, value: dict[str, Any], entry: dict[str, Any]
) -> None:
    contacts = list(_dicts(value.get("contacts")))
    # "to" may be omitted; a single contact then identifies the customer
    fallback_to = contacts[0].get("wa_id") if len(contacts) == 1 else None

    rows: list[dict[str, Any]] = []
    for echo in _dicts(value.get("message_echoes")):
        # Edits and deletions of an earlier message are not new replies
        if echo.get("type") in ("edit", "revoke"):
            logger.info("WhatsApp Business app {} event ignored", echo.get("type"))
            continue

        wamid = _wamid(echo.get("id"))
        phone = _phone(echo.get("to") or fallback_to)
        if not wamid or not phone:
            logger.warning("Skipping Business app echo without message id or recipient phone")
            continue

        rows.append(
            _message_row(
                wamid=wamid,
                phone=phone,
                direction=WhatsAppMessageDirection.outbound,
                raw_type=echo.get("type"),
                status=WhatsAppMessageStatus.sent,
                source=WhatsAppMessageSource.business_app,
                sent=_parse_timestamp(echo.get("timestamp")),
            )
        )

    inserted = await _insert_new_messages(db, rows)

    # Only newly logged replies pause the bot, so redeliveries change nothing
    for row in rows:
        if row["wamid"] in inserted:
            await _pause_bot(db, row["recipient_phone"], row["sent_at"])
            logger.info(
                "Business app reply logged | wamid={} to={}",
                row["wamid"],
                _mask_phone(row["recipient_phone"]),
            )


async def _handle_history(db: AsyncSession, value: dict[str, Any], entry: dict[str, Any]) -> None:
    for chunk in _dicts(value.get("history")):
        # Business declined to share history (code 2593109) or Meta reported a failure
        for error in _dicts(chunk.get("errors")):
            logger.warning(
                "WhatsApp history sync not delivered | code={} title={}",
                error.get("code"),
                error.get("title"),
            )

        rows: list[dict[str, Any]] = []
        skipped = 0
        for thread in _dicts(chunk.get("threads")):
            phone = _phone(thread.get("id")) or _phone(_dict(thread.get("context")).get("wa_id"))
            for msg in _dicts(thread.get("messages")):
                wamid = _wamid(msg.get("id"))
                sender = _phone(msg.get("from"))
                if not phone or not wamid or not (sender or msg.get("from_user_id")):
                    skipped += 1
                    continue

                from_customer = sender == phone or bool(msg.get("from_user_id"))
                raw_status = str(_dict(msg.get("history_context")).get("status", "")).upper()
                rows.append(
                    _message_row(
                        wamid=wamid,
                        phone=phone,
                        direction=WhatsAppMessageDirection.inbound
                        if from_customer
                        else WhatsAppMessageDirection.outbound,
                        raw_type=msg.get("type"),
                        status=HISTORY_STATUS_MAP.get(raw_status, WhatsAppMessageStatus.delivered),
                        source=WhatsAppMessageSource.history,
                        sent=_parse_timestamp(msg.get("timestamp")),
                    )
                )

        if rows or skipped:
            inserted = await _insert_new_messages(db, rows)
            meta = _dict(chunk.get("metadata"))
            logger.info(
                "WhatsApp history chunk | phase={} chunk_order={} progress={} "
                "received={} new={} skipped={}",
                meta.get("phase"),
                meta.get("chunk_order"),
                meta.get("progress"),
                len(rows),
                len(inserted),
                skipped,
            )


async def _handle_state_sync(
    db: AsyncSession, value: dict[str, Any], entry: dict[str, Any]
) -> None:
    applied = 0
    for item in _dicts(value.get("state_sync")):
        if item.get("type") != "contact":
            continue

        contact = _dict(item.get("contact"))
        phone = _phone(contact.get("phone_number"))
        action = item.get("action")
        if not phone or action not in ("add", "remove"):
            continue

        name: str | None = None
        if action == "add":
            raw_name = contact.get("full_name") or contact.get("first_name")
            name = str(raw_name or "").strip()[:255]
            if not name:
                continue

        stmt = pg_insert(WhatsAppConversation).values(
            phone=phone,
            mode=ConversationMode.bot,
            auto_reply_count=0,
            contact_name=name,
            contact_synced_at=_parse_timestamp(_dict(item.get("metadata")).get("timestamp")),
        )
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=["phone"],
                set_={
                    "contact_name": stmt.excluded.contact_name,
                    "contact_synced_at": stmt.excluded.contact_synced_at,
                },
                where=or_(
                    WhatsAppConversation.contact_synced_at.is_(None),
                    WhatsAppConversation.contact_synced_at <= stmt.excluded.contact_synced_at,
                ),
            )
        )
        applied += 1

    logger.info("WhatsApp contact sync processed | contacts={}", applied)


def _alert_owner(waba_id: str, event: str, reason: str | None) -> None:
    """Hook point for an owner alert. Only logs for now."""
    logger.error(
        "WhatsApp coexistence DISCONNECTED | waba_id={} event={} reason={}",
        waba_id,
        event,
        reason,
    )


async def _handle_account_update(
    db: AsyncSession, value: dict[str, Any], entry: dict[str, Any]
) -> None:
    event = value.get("event")
    if not isinstance(event, str) or event not in ACCOUNT_EVENTS:
        logger.info("WhatsApp account_update ignored | event={}", str(event)[:64])
        return

    info = _dict(value.get("disconnection_info"))
    reason = str(info["reason"])[:64] if info.get("reason") else None
    initiated_by = str(info["initiated_by"])[:32] if info.get("initiated_by") else None
    waba_id = str(
        _dict(value.get("waba_info")).get("waba_id")
        or entry.get("id")
        or settings.WHATSAPP_WABA_ID
        or "unknown"
    )[:64]
    has_time = entry.get("time") is not None
    event_at = _parse_timestamp(entry.get("time"))

    current = await db.get(WhatsAppCoexistenceStatus, waba_id)
    if current:
        if event_at < current.event_at:
            logger.info("Stale WhatsApp account_update ignored | event={}", event)
            return
        same = (current.event, current.reason) == (event, reason)
        if same and (not has_time or event_at == current.event_at):
            logger.info("Duplicate WhatsApp account_update ignored | event={}", event)
            return
    else:
        current = WhatsAppCoexistenceStatus(waba_id=waba_id)
        db.add(current)

    current.event = event
    current.reason = reason
    current.initiated_by = initiated_by
    current.event_at = event_at
    await db.flush()

    logger.info(
        "WhatsApp account_update | waba_id={} event={} reason={} initiated_by={}",
        waba_id,
        event,
        reason,
        initiated_by,
    )
    if event in DISCONNECT_EVENTS or reason == "PRIMARY_INACTIVITY":
        _alert_owner(waba_id, event, reason)


_HANDLERS = {
    "smb_message_echoes": _handle_message_echoes,
    "history": _handle_history,
    "smb_app_state_sync": _handle_state_sync,
    "account_update": _handle_account_update,
}


class CoexistenceService:
    """Entry point for the coexistence webhook fields."""

    @staticmethod
    async def handle_change(db: AsyncSession, field: str, value: Any, entry: Any) -> None:
        """Process one webhook change. Never raises."""
        try:
            async with db.begin_nested():
                await _HANDLERS[field](db, _dict(value), _dict(entry))
        except Exception as exc:
            # Type only: DB error text and tracebacks can contain names and numbers
            logger.error(
                "Failed to process WhatsApp {} webhook | error={}", field, type(exc).__name__
            )
