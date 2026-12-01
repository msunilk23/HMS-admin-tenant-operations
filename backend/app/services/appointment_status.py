"""A-07: appointment status changes with history.

Every change of ``Appointment.status`` goes through :func:`set_status`, which also writes an
``appointment_status_history`` row (from, to, actor, reason, at) in the same transaction.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant.appointment import Appointment, AppointmentStatusHistory


def actor_id(current_user: dict | None) -> Optional[uuid.UUID]:
    """The user id from a verified token, or None when it is missing or not a UUID."""
    try:
        return uuid.UUID(str((current_user or {})["sub"]))
    except (KeyError, TypeError, ValueError):
        return None


def set_status(
    session: AsyncSession,
    appt: Appointment,
    to_status: str,
    actor: Optional[uuid.UUID],
    reason: Optional[str] = None,
    *,
    initial: bool = False,
) -> Optional[AppointmentStatusHistory]:
    """Set ``appt.status`` and record the change. ``initial`` records a new booking (from = NULL).

    No row is written when the status does not change (e.g. rescheduling a scheduled appointment).
    """
    from_status: Any = None if initial else appt.status
    if not initial and from_status == to_status:
        return None
    appt.status = to_status
    if to_status == "cancelled":
        appt.cancel_reason = reason
        appt.cancelled_by = actor
        appt.cancelled_at = datetime.now(timezone.utc)
    entry = AppointmentStatusHistory(
        id=uuid.uuid4(),
        appointment_id=appt.id,
        from_status=from_status,
        to_status=to_status,
        actor_user_id=actor,
        reason=reason,
        changed_at=datetime.now(timezone.utc),
    )
    session.add(entry)
    return entry
