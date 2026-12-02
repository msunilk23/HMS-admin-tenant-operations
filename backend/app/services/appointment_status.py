"""A-07: appointment status changes with history; A-10: allowed transitions.

Every change of ``Appointment.status`` goes through :func:`set_status`, which also writes an
``appointment_status_history`` row (from, to, actor, reason, at) in the same transaction and
refuses transitions not in :data:`ALLOWED_TRANSITIONS` (:class:`AppointmentTransitionError`).
``completed``, ``cancelled`` and ``no_show`` are terminal.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import and_, or_

from app.models.tenant.appointment import Appointment, AppointmentStatusHistory

# A new appointment starts held (A-11), scheduled (booking) or checked_in (walk-in, A-09).
INITIAL_STATUSES = frozenset({"held", "scheduled", "checked_in"})
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "held": frozenset({"scheduled", "confirmed", "cancelled"}),
    "scheduled": frozenset({"confirmed", "checked_in", "cancelled", "no_show"}),
    "confirmed": frozenset({"scheduled", "checked_in", "cancelled", "no_show"}),   # → scheduled: reschedule
    "checked_in": frozenset({"completed", "cancelled"}),
    "completed": frozenset(),
    "cancelled": frozenset(),
    "no_show": frozenset(),
}
TERMINAL_STATUSES = frozenset(s for s, targets in ALLOWED_TRANSITIONS.items() if not targets)
# Admin corrections outside the normal rules (A-10a): undo a wrong no-show.
CORRECTIONS = frozenset({("no_show", "scheduled")})


def occupies_capacity(now: datetime):
    """SQL condition: the appointment uses its slot's capacity at ``now`` (A-11).

    Cancelled and no-show appointments never do; a hold does only until ``hold_expires_at``, so an
    expired hold frees its place at once, before the worker releases it.
    """
    return and_(
        Appointment.status.notin_(("cancelled", "no_show")),
        or_(Appointment.status != "held", Appointment.hold_expires_at > now),
    )


class AppointmentTransitionError(ValueError):
    """The appointment cannot move from its current status to the requested one."""


def can_transition(from_status: Optional[str], to_status: str) -> bool:
    return to_status in ALLOWED_TRANSITIONS.get(from_status or "", frozenset())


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
    correction: bool = False,
) -> Optional[AppointmentStatusHistory]:
    """Set ``appt.status`` and record the change. ``initial`` records a new booking (from = NULL).

    No row is written when the status does not change (e.g. rescheduling a scheduled appointment).
    Raises :class:`AppointmentTransitionError` for a transition that is not allowed. ``correction``
    allows only the admin corrections in :data:`CORRECTIONS` (e.g. undo a wrong no-show).
    """
    from_status: Any = None if initial else appt.status
    if not initial and from_status == to_status:
        return None
    if initial and to_status not in INITIAL_STATUSES:
        raise AppointmentTransitionError(f"A new appointment cannot start as '{to_status}'")
    if correction:
        if (from_status, to_status) not in CORRECTIONS:
            raise AppointmentTransitionError(f"'{from_status}' → '{to_status}' is not an allowed correction")
    elif not initial and not can_transition(from_status, to_status):
        raise AppointmentTransitionError(f"Appointment status '{from_status}' cannot change to '{to_status}'")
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
