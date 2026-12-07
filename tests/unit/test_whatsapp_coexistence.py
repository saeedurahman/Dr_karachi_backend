"""WhatsApp Business App coexistence webhook and sync tests (mock payloads)."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from loguru import logger
from sqlalchemy import func, select

from app.config import settings
from app.models.whatsapp_coexistence import WhatsAppCoexistenceStatus
from app.models.whatsapp_consent import WhatsAppConsent
from app.models.whatsapp_conversation import ConversationMode, WhatsAppConversation
from app.models.whatsapp_message import WhatsAppMessage, WhatsAppMessageDirection
from app.services.whatsapp.auto_reply_service import AutoReplyService
from app.services.whatsapp.client import WhatsAppClient
from app.services.whatsapp.message_log_service import MessageLogService

URL = "/api/v1/webhooks/whatsapp"
SECRET = "test-app-secret"
BUSINESS = "923000000000"
REAL_HANDLE_INBOUND = AutoReplyService.handle_inbound


@pytest.fixture(autouse=True)
def _wa_settings(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", SECRET)


@pytest.fixture(autouse=True)
def auto_reply(monkeypatch):
    mock = AsyncMock(return_value=False)
    monkeypatch.setattr(AutoReplyService, "handle_inbound", mock)
    return mock


@pytest.fixture
def error_logs():
    records: list[str] = []
    sink = logger.add(records.append, level="ERROR", format="{message}")
    yield records
    logger.remove(sink)


def _phone() -> str:
    return "92301" + f"{uuid.uuid4().int % 10**7:07d}"


def _wamid() -> str:
    return f"wamid.{uuid.uuid4().hex}"


async def _post_raw(client, body: bytes):
    signature = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    return await client.post(
        URL,
        content=body,
        headers={"X-Hub-Signature-256": signature, "Content-Type": "application/json"},
    )


async def _post(client, field, value, waba_id="waba-1", at=None):
    payload = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": waba_id,
                "time": at or int(time.time()),
                "changes": [{"field": field, "value": value}],
            }
        ],
    }
    return await _post_raw(client, json.dumps(payload).encode())


def _meta():
    return {"display_phone_number": BUSINESS, "phone_number_id": "pn-1"}


def _echo(phone, wamid, ts=None, **extra):
    echo = {
        "from": BUSINESS,
        "to": phone,
        "id": wamid,
        "timestamp": str(ts or int(time.time())),
        "type": "text",
        "text": {"body": "Your report is ready"},
    }
    echo.update(extra)
    return {"messaging_product": "whatsapp", "metadata": _meta(), "message_echoes": [echo]}


async def _messages(db, phone):
    stmt = (
        select(WhatsAppMessage)
        .where(WhatsAppMessage.recipient_phone == phone)
        .order_by(WhatsAppMessage.created_at)
    )
    return (await db.execute(stmt)).scalars().all()


async def _count(db, model):
    return (await db.execute(select(func.count()).select_from(model))).scalar_one()


# ── smb_message_echoes ─────────────────────────────────────────────────────────


async def test_echo_logged_and_pauses_bot(async_client, db_session, auto_reply):
    phone, wamid = _phone(), _wamid()
    consents_before = await _count(db_session, WhatsAppConsent)

    r = await _post(async_client, "smb_message_echoes", _echo(phone, wamid))

    assert r.status_code == 200
    [msg] = await _messages(db_session, phone)
    assert msg.wamid == wamid
    assert msg.direction == WhatsAppMessageDirection.outbound
    assert msg.source == "business_app"

    conv = await db_session.get(WhatsAppConversation, phone)
    assert conv.mode == ConversationMode.human_agent
    assert conv.handoff_expires_at > datetime.now(UTC) + timedelta(hours=11)
    assert conv.last_inbound_at is None  # 24h window untouched
    assert conv.auto_reply_count == 0
    assert await _count(db_session, WhatsAppConsent) == consents_before
    auto_reply.assert_not_awaited()


async def test_echo_text_stop_does_not_change_consent(async_client, db_session):
    consents_before = await _count(db_session, WhatsAppConsent)

    await _post(
        async_client, "smb_message_echoes", _echo(_phone(), _wamid(), text={"body": "STOP"})
    )

    assert await _count(db_session, WhatsAppConsent) == consents_before


async def test_echo_duplicate_delivery(async_client, db_session):
    phone = _phone()
    value = _echo(phone, _wamid())

    await _post(async_client, "smb_message_echoes", value)
    conv = await db_session.get(WhatsAppConversation, phone)
    conv.mode = ConversationMode.bot  # e.g. customer typed "menu"
    await db_session.commit()

    r = await _post(async_client, "smb_message_echoes", value)

    assert r.status_code == 200
    assert len(await _messages(db_session, phone)) == 1
    await db_session.refresh(conv)
    assert conv.mode == ConversationMode.bot


async def test_old_echo_does_not_pause_bot(async_client, db_session):
    phone = _phone()
    old = int(time.time()) - 13 * 3600

    await _post(async_client, "smb_message_echoes", _echo(phone, _wamid(), ts=old))

    assert len(await _messages(db_session, phone)) == 1
    assert await db_session.get(WhatsAppConversation, phone) is None


@pytest.mark.parametrize("kind", ["revoke", "edit"])
async def test_echo_revoke_and_edit_ignored(async_client, db_session, kind):
    phone = _phone()

    r = await _post(async_client, "smb_message_echoes", _echo(phone, _wamid(), type=kind))

    assert r.status_code == 200
    assert await _messages(db_session, phone) == []
    assert await db_session.get(WhatsAppConversation, phone) is None


async def test_bot_stays_silent_after_echo(async_client, db_session):
    phone = _phone()
    sender = AsyncMock()

    await _post(async_client, "smb_message_echoes", _echo(phone, _wamid()))
    replied = await REAL_HANDLE_INBOUND(
        db_session, phone, _wamid(), text_body="hello", sender=sender
    )

    assert replied is False
    sender.send_interactive.assert_not_awaited()
    sender.send_text.assert_not_awaited()


# ── history ────────────────────────────────────────────────────────────────────


def _history(phone, messages, chunk_order=1, progress=50):
    return {
        "messaging_product": "whatsapp",
        "metadata": _meta(),
        "history": [
            {
                "metadata": {"phase": 0, "chunk_order": chunk_order, "progress": progress},
                "threads": [{"id": phone, "messages": messages}],
            }
        ],
    }


def _history_msg(sender, wamid, status="READ", ts=1_700_000_000, kind="text"):
    return {
        "from": sender,
        "id": wamid,
        "timestamp": str(ts),
        "type": kind,
        "history_context": {"status": status},
    }


async def test_history_chunks_merged_and_deduped(async_client, db_session, auto_reply):
    phone, first, second, third = _phone(), _wamid(), _wamid(), _wamid()
    chunk_one = _history(
        phone,
        [
            _history_msg(phone, first, ts=1_700_000_000),
            _history_msg(BUSINESS, second, "DELIVERED", ts=1_700_000_100),
        ],
    )
    chunk_two = _history(
        phone,
        [
            _history_msg(BUSINESS, second, "DELIVERED", ts=1_700_000_100),
            _history_msg(BUSINESS, third, "ERROR", ts=1_700_000_200, kind="media_placeholder"),
        ],
        chunk_order=2,
        progress=100,
    )

    for value in (chunk_one, chunk_two, chunk_one):
        assert (await _post(async_client, "history", value)).status_code == 200

    msgs = await _messages(db_session, phone)
    assert [m.wamid for m in msgs] == [first, second, third]
    assert [m.direction.value for m in msgs] == ["inbound", "outbound", "outbound"]
    assert [m.status.value for m in msgs] == ["read", "delivered", "failed"]
    assert msgs[2].message_type.value == "other"
    assert {m.source for m in msgs} == {"history"}
    assert msgs[0].created_at == datetime.fromtimestamp(1_700_000_000, tz=UTC)
    assert await db_session.get(WhatsAppConversation, phone) is None
    auto_reply.assert_not_awaited()


async def test_history_does_not_overwrite_logged_message(async_client, db_session):
    phone, wamid = _phone(), _wamid()
    await MessageLogService.log_inbound(db_session, wamid=wamid, phone=phone)
    await db_session.commit()

    await _post(async_client, "history", _history(phone, [_history_msg(phone, wamid)]))

    [msg] = await _messages(db_session, phone)
    assert msg.source is None


async def test_history_larger_than_one_insert_batch(async_client, db_session):
    phone = _phone()
    messages = [_history_msg(phone, _wamid(), ts=1_700_000_000 + n) for n in range(1200)]

    await _post(async_client, "history", _history(phone, messages))

    assert len(await _messages(db_session, phone)) == 1200


async def test_history_declined(async_client, db_session):
    before = await _count(db_session, WhatsAppMessage)
    value = {
        "messaging_product": "whatsapp",
        "metadata": _meta(),
        "history": [{"errors": [{"code": 2593109, "title": "History sync is turned off"}]}],
    }

    r = await _post(async_client, "history", value)

    assert r.status_code == 200
    assert await _count(db_session, WhatsAppMessage) == before


async def test_media_follow_up_from_business_number_is_not_inbound(
    async_client, db_session, auto_reply
):
    wamid = _wamid()
    value = {
        "metadata": _meta(),
        "messages": [{"from": BUSINESS, "id": wamid, "type": "image", "image": {"id": "1"}}],
    }

    await _post(async_client, "messages", value)

    stmt = select(WhatsAppMessage).where(WhatsAppMessage.wamid == wamid)
    assert (await db_session.execute(stmt)).scalar_one_or_none() is None
    auto_reply.assert_not_awaited()


async def test_customer_message_still_reaches_auto_reply(async_client, auto_reply):
    value = {
        "metadata": _meta(),
        "messages": [{"from": _phone(), "id": _wamid(), "type": "text", "text": {"body": "hi"}}],
    }

    await _post(async_client, "messages", value)

    auto_reply.assert_awaited_once()


# ── smb_app_state_sync ─────────────────────────────────────────────────────────


def _contact(phone, action, ts, name=None):
    contact = {"phone_number": phone}
    if name:
        contact["full_name"] = name
    return {
        "metadata": _meta(),
        "state_sync": [
            {"type": "contact", "contact": contact, "action": action, "metadata": {"timestamp": ts}}
        ],
    }


async def test_contact_add_update_remove(async_client, db_session):
    phone = _phone()
    consents_before = await _count(db_session, WhatsAppConsent)

    await _post(async_client, "smb_app_state_sync", _contact(phone, "add", 100, "Ali"))
    await _post(async_client, "smb_app_state_sync", _contact(phone, "add", 200, "Ali Khan"))
    await _post(async_client, "smb_app_state_sync", _contact(phone, "add", 100, "Ali"))  # stale

    conv = await db_session.get(WhatsAppConversation, phone)
    assert conv.contact_name == "Ali Khan"
    assert conv.mode == ConversationMode.bot
    assert conv.last_inbound_at is None

    await _post(async_client, "smb_app_state_sync", _contact(phone, "remove", 300))
    await db_session.refresh(conv)
    assert conv.contact_name is None
    assert await _count(db_session, WhatsAppConsent) == consents_before


async def test_contact_sync_keeps_handoff_state(async_client, db_session):
    phone = _phone()
    await _post(async_client, "smb_message_echoes", _echo(phone, _wamid()))

    await _post(async_client, "smb_app_state_sync", _contact(phone, "add", 100, "Sara"))

    conv = await db_session.get(WhatsAppConversation, phone)
    await db_session.refresh(conv)
    assert conv.contact_name == "Sara"
    assert conv.mode == ConversationMode.human_agent


# ── account_update ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("event", "reason", "alerts"),
    [
        ("PARTNER_ADDED", None, False),
        ("PARTNER_REMOVED", None, True),
        ("PARTNER_REMOVED", "PRIMARY_INACTIVITY", True),
        ("PRIMARY_INACTIVITY", None, True),
        ("ACCOUNT_OFFBOARDED", None, True),
        ("ACCOUNT_RECONNECTED", None, False),
    ],
)
async def test_account_update_variants(async_client, db_session, error_logs, event, reason, alerts):
    waba_id = uuid.uuid4().hex
    value = {"event": event}
    if reason:
        value["disconnection_info"] = {"reason": reason, "initiated_by": "SYSTEM"}
    at = int(time.time())

    for _ in range(2):  # duplicate delivery alerts once
        r = await _post(async_client, "account_update", value, waba_id=waba_id, at=at)
        assert r.status_code == 200

    status = await db_session.get(WhatsAppCoexistenceStatus, waba_id)
    assert (status.event, status.reason) == (event, reason)
    assert len(error_logs) == (1 if alerts else 0)


async def test_account_update_stale_and_unrelated_ignored(async_client, db_session):
    waba_id = uuid.uuid4().hex
    waba = {"waba_info": {"waba_id": waba_id}}
    await _post(async_client, "account_update", {"event": "PARTNER_ADDED", **waba}, at=2_000)

    await _post(async_client, "account_update", {"event": "PARTNER_REMOVED", **waba}, at=1_000)
    await _post(async_client, "account_update", {"event": "ACCOUNT_VIOLATION", **waba}, at=3_000)

    status = await db_session.get(WhatsAppCoexistenceStatus, waba_id)
    assert status.event == "PARTNER_ADDED"


# ── malformed payloads ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "field", ["smb_message_echoes", "history", "smb_app_state_sync", "account_update"]
)
@pytest.mark.parametrize(
    "value",
    [
        None,
        "junk",
        [],
        {},
        {
            "message_echoes": "x",
            "history": [None, {"threads": [{"messages": [1, {}]}], "errors": "x"}],
            "state_sync": [{"type": "contact", "contact": []}, 5],
            "event": ["PARTNER_REMOVED"],
        },
        {"message_echoes": [{"id": 1, "to": {}}], "history": 7, "state_sync": None},
    ],
)
async def test_malformed_payloads_return_200(async_client, auto_reply, field, value):
    r = await _post(async_client, field, value)

    assert r.status_code == 200
    auto_reply.assert_not_awaited()


async def test_unparseable_body_returns_200(async_client):
    assert (await _post_raw(async_client, b"{not json")).status_code == 200


async def test_db_failure_in_one_change_keeps_the_others(async_client, db_session, error_logs):
    phone = _phone()
    bad = _echo(_phone(), "wamid.nul\x00byte")  # PostgreSQL rejects NUL bytes
    payload = {
        "entry": [
            {
                "changes": [
                    {"field": "smb_message_echoes", "value": bad},
                    {"field": "smb_message_echoes", "value": _echo(phone, _wamid())},
                ]
            }
        ]
    }

    r = await _post_raw(async_client, json.dumps(payload).encode())

    assert r.status_code == 200
    assert len(error_logs) == 1
    assert len(await _messages(db_session, phone)) == 1


# ── sync request ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("sync_type", ["smb_app_state_sync", "history"])
async def test_request_smb_sync(sync_type):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"messaging_product": "whatsapp", "request_id": "req-1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = WhatsAppClient(phone_number_id="pn-1", access_token="tok", http_client=http)
        assert await client.request_smb_sync(sync_type) == "req-1"

    assert seen[0].url.path.endswith("/pn-1/smb_app_data")
    assert json.loads(seen[0].content) == {"messaging_product": "whatsapp", "sync_type": sync_type}
