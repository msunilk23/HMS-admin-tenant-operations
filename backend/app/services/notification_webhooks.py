"""Apply MSG91 delivery reports and inbound replies to ``notifications`` (A-05).

Called by the MSG91 webhook endpoint after the tenant has been resolved from the
route and the shared secret checked. MSG91 report formats differ between SMS and
WhatsApp; this reads the common fields leniently:

* Delivery report: a message ID (``requestId`` / ``request_id`` / ``uuid`` /
  ``messageId`` ...) and a status (``status`` / ``eventName`` / ``event`` ...).
  Status only moves forward (sent → delivered → read); ``failed`` applies only
  while the message is ``sent``. A failed WhatsApp message with SMS requested
  is made due for SMS fallback straight away.
* Quick-reply tap: a button payload ``hms:<notification_id>:<code>`` that HMS
  set when sending. It records the reply and emits ``notification.reply_received``
  (IDs and the button code only).

Report bodies contain phone numbers; they are never logged or stored.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant.notification import Notification, NotificationStatus
from app.services.outbox import EventType, emit_event

logger = logging.getLogger(__name__)

_ID_KEYS = ("requestId", "request_id", "requestid", "uuid", "messageId", "message_id", "msgId")
_STATUS_KEYS = ("status", "eventName", "event", "report_status", "deliveryStatus")
_STATUS_MAP = {
    "sent": "sent", "submitted": "sent", "accepted": "sent",
    "delivered": "delivered", "delivrd": "delivered", "1": "delivered",
    "read": "read", "seen": "read",
    "failed": "failed", "undelivered": "failed", "rejected": "failed", "expired": "failed",
    "ndnc": "failed", "blocked": "failed", "2": "failed",
}
_RANK = {"queued": 0, "sent": 1, "delivered": 2, "read": 3}
_REPLY = re.compile(r"^hms:([0-9a-fA-F-]{36}):([a-z0-9_]{1,64})$")


def _first_str(item: dict, keys: Iterable[str]) -> Optional[str]:
    for key in keys:
        value = item.get(key)
        if isinstance(value, (str, int)) and str(value).strip():
            return str(value).strip()
    return None


def _reply_payload(item: dict) -> Optional[str]:
    button = item.get("button")
    candidates = [button.get("payload") if isinstance(button, dict) else None,
                  item.get("buttonPayload"), item.get("payload")]
    return next((c for c in candidates if isinstance(c, str) and c.startswith("hms:")), None)


async def _apply_reply(session: AsyncSession, payload: str, now: datetime) -> bool:
    match = _REPLY.match(payload)
    if not match:
        return False
    n = await session.get(Notification, uuid.UUID(match.group(1)), with_for_update=True)
    if n is None:
        return False
    return _record_reply(session, n, match.group(2), now)


_REPLY_CODE = re.compile(r"^[a-z0-9_]{1,64}$")


async def apply_twilio_reply(session: AsyncSession, original_message_id: str, code: str) -> bool:
    """A-12: a Twilio WhatsApp button tap. Twilio cannot carry a per-message payload, so the notification is found
    by the message the patient replied to (``OriginalRepliedMessageSid``); ``code`` is the button id."""
    if not _REPLY_CODE.match(code or "") or not original_message_id:
        return False
    n = await session.scalar(select(Notification).where(
        Notification.provider_message_id == original_message_id).with_for_update())
    if n is None:
        return False
    return _record_reply(session, n, code, datetime.now(timezone.utc))


def _record_reply(session: AsyncSession, n: Notification, code: str, now: datetime) -> bool:
    n.reply, n.replied_at = code, now
    emit_event(session, EventType.NOTIFICATION_REPLY_RECEIVED, ("notification", n.id), {
        "notification_id": n.id,
        "template_key": n.template_key,
        "appointment_id": n.appointment_id,
        "patient_id": n.patient_id,
        "reply": n.reply,
    })
    return True


async def _apply_status(session: AsyncSession, message_id: str, raw_status: str, now: datetime) -> bool:
    status = _STATUS_MAP.get(raw_status.lower())
    if status is None:
        return False
    n = await session.scalar(
        select(Notification).where(Notification.provider_message_id == message_id).with_for_update()
    )
    if n is None:
        return False
    if status == NotificationStatus.FAILED.value:
        if n.status != NotificationStatus.SENT.value:
            return False
        n.status, n.failed_at = status, now
        if n.channel == "whatsapp" and "sms" in n.channels and n.sms_attempted_at is None:
            n.fallback_due_at = now
        return True
    # Forward only (sent → delivered → read); nothing reopens a failed message.
    if n.status == NotificationStatus.FAILED.value or _RANK[status] <= _RANK.get(n.status, 0):
        return False
    n.status = status
    if status == NotificationStatus.DELIVERED.value:
        n.delivered_at = n.delivered_at or now
        n.fallback_due_at = None
    elif status == NotificationStatus.READ.value:
        n.read_at = n.read_at or now
        n.delivered_at = n.delivered_at or now
        n.fallback_due_at = None
    return True


async def apply_status_report(session: AsyncSession, message_id: str, raw_status: str) -> bool:
    """A-05b: apply one vendor delivery status (e.g. Twilio's ``MessageStatus``) to the notification whose
    ``provider_message_id`` is ``message_id``. Same forward-only rules as the MSG91 reports."""
    return await _apply_status(session, message_id, raw_status, datetime.now(timezone.utc))


async def apply_msg91_reports(session: AsyncSession, items: list[Any]) -> int:
    """Apply each report in ``items`` within ``session`` (caller commits). Returns how many changed something."""
    now = datetime.now(timezone.utc)
    applied = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        reply = _reply_payload(item)
        if reply is not None:
            applied += await _apply_reply(session, reply, now)
            continue
        message_id, raw_status = _first_str(item, _ID_KEYS), _first_str(item, _STATUS_KEYS)
        if message_id and raw_status:
            applied += await _apply_status(session, message_id, raw_status, now)
    logger.info("MSG91 webhook: %d of %d report(s) applied", applied, len(items))
    return applied
