"""Walk-ins through appointments (A-09).

A walk-in registered at reception for a doctor becomes an appointment (``appt_type=walkin``,
``channel=desk``, status ``checked_in``) in the doctor's session today:

1. The session is the one in progress, else the next one later today. A session whose
   remaining slots are all blocked by schedule exceptions is skipped.
2. It takes the earliest free slot that has not ended yet — the slot in progress counts —
   (``slot_kind=slot``), so online availability no longer offers it.
3. With no free slot it takes an overflow place (``slot_kind=overflow``) while the session's
   ``overflow_capacity`` allows. Overflow walk-ins never use a slot's capacity.
4. With overflow full it is refused (:class:`WalkInRefused`) unless the receptionist gives an
   override reason; the override is written to the status history and the audit log.
5. With no session left today (or none at all) the walk-in is registered without a capacity
   check, at the receptionist's and doctor's discretion (decision 2 Dec).

Concurrency: the session's ``doctor_schedules`` row is locked (``SELECT ... FOR UPDATE``)
before counting, in the caller's transaction — the same lock appointment booking takes — so
concurrent walk-ins and bookings never exceed slot + overflow capacity. The caller commits.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant.appointment import Appointment
from app.models.tenant.doctor_schedule import DoctorSchedule
from app.models.tenant.doctor_schedule_exception import DoctorScheduleException
from app.models.tenant.patient import Patient
from app.services.appointment_status import actor_id, set_status
from app.services.audit_service import record_audit
from app.services.doctor_availability_service import active_schedules, tenant_timezone
from app.services.facility_service import default_facility
from app.services.outbox import EventType, appointment_payload, emit_event

SLOT, OVERFLOW, OVERRIDE, UNSCHEDULED = "slot", "overflow", "override", "unscheduled"
INACTIVE_STATUSES = ("cancelled", "no_show")
OVERRIDE_REASON_MAX = 500


class WalkInRefused(Exception):
    """The session's slots and overflow places are all taken and no override reason was given."""

    def __init__(self, message: str, *, schedule: DoctorSchedule) -> None:
        super().__init__(message)
        self.message = message
        self.schedule_id = schedule.id
        self.capacity = schedule.capacity
        self.overflow_capacity = schedule.overflow_capacity


class WalkInError(Exception):
    """The walk-in cannot be booked for a configuration reason (e.g. no default facility)."""


@dataclass
class WalkInBooking:
    appointment: Appointment
    outcome: str            # slot | overflow | override | unscheduled


@dataclass
class _Session:
    schedule: DoctorSchedule
    start: datetime         # UTC
    end: datetime           # UTC
    slots: list[datetime]   # UTC starts of the slots that have not ended and are not blocked


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


async def _current_or_next_session(session: AsyncSession, doctor_id: uuid.UUID, now: datetime,
                                   local_tz: ZoneInfo) -> Optional[_Session]:
    local_now = now.astimezone(local_tz)
    day = local_now.date()
    schedules = await active_schedules(session, doctor_id, day)
    if not schedules:
        return None
    day_start = datetime.combine(day, datetime.min.time(), tzinfo=local_tz)
    exceptions = (await session.execute(select(DoctorScheduleException).where(
        DoctorScheduleException.doctor_id == doctor_id,
        DoctorScheduleException.is_active == True,  # noqa: E712
        DoctorScheduleException.start_datetime < (day_start + timedelta(days=1)).astimezone(timezone.utc),
        DoctorScheduleException.end_datetime > day_start.astimezone(timezone.utc),
    ))).scalars().all()
    blocks = [(_as_utc(ex.start_datetime), _as_utc(ex.end_datetime)) for ex in exceptions]

    for schedule in schedules:                       # ordered by start_time
        start = datetime.combine(day, schedule.start_time, tzinfo=local_tz)
        end = datetime.combine(day, schedule.end_time, tzinfo=local_tz)
        if end <= local_now:
            continue
        step = timedelta(minutes=schedule.slot_duration_minutes)
        slots: list[datetime] = []
        local_slot = start
        while local_slot < end:
            slot_start = local_slot.astimezone(timezone.utc)
            slot_end = (local_slot + step).astimezone(timezone.utc)
            if slot_end > now and not any(b_start < slot_end and b_end > slot_start for b_start, b_end in blocks):
                slots.append(slot_start)
            local_slot += step
        if slots:
            return _Session(schedule, start.astimezone(timezone.utc), end.astimezone(timezone.utc), slots)
    return None


async def _lock_schedule(session: AsyncSession, schedule_id: uuid.UUID) -> None:
    """Row lock on the session, held until the caller's commit (PostgreSQL)."""
    bind = session.bind
    if bind is not None and bind.dialect.name != "sqlite":
        await session.execute(select(DoctorSchedule.id).where(DoctorSchedule.id == schedule_id).with_for_update())


def _active(doctor_id: uuid.UUID):
    return (Appointment.doctor_id == doctor_id, Appointment.status.notin_(INACTIVE_STATUSES))


async def book_walkin(
    session: AsyncSession,
    *,
    patient: Patient,
    doctor_id: uuid.UUID,
    department_id: Optional[uuid.UUID],
    current_user: dict,
    override_reason: Optional[str] = None,
    now: Optional[datetime] = None,
) -> WalkInBooking:
    """Create the walk-in appointment (not committed). Raises :class:`WalkInRefused` / :class:`WalkInError`."""
    now = _as_utc(now or _utcnow())
    _, local_tz = await tenant_timezone(session, current_user.get("tenant_schema"))
    found = await _current_or_next_session(session, doctor_id, now, local_tz)

    if found is None:
        facility = await default_facility(session)
        if facility is None:
            raise WalkInError("No default facility is configured")
        return _create(session, patient, doctor_id, department_id, current_user, now, OVERFLOW, facility.id,
                       UNSCHEDULED, "walk-in: no session left today")

    schedule = found.schedule
    await _lock_schedule(session, schedule.id)
    booked = dict((await session.execute(
        select(Appointment.slot_time, func.count(Appointment.id)).where(
            *_active(doctor_id), Appointment.slot_kind == SLOT, Appointment.slot_time.in_(found.slots),
        ).group_by(Appointment.slot_time))).all())
    booked = {_as_utc(slot): count for slot, count in booked.items()}
    free = next((slot for slot in found.slots if booked.get(slot, 0) < schedule.capacity), None)
    if free is not None:
        return _create(session, patient, doctor_id, department_id, current_user, free, SLOT, schedule.facility_id,
                       SLOT, "walk-in")

    overflow_used = await session.scalar(select(func.count(Appointment.id)).where(
        *_active(doctor_id), Appointment.slot_kind == OVERFLOW,
        Appointment.slot_time >= found.start, Appointment.slot_time < found.end)) or 0
    overflow_time = max(now, found.start)
    if overflow_used < schedule.overflow_capacity:
        return _create(session, patient, doctor_id, department_id, current_user, overflow_time, OVERFLOW,
                       schedule.facility_id, OVERFLOW, "walk-in: overflow")

    reason = (override_reason or "").strip()[:OVERRIDE_REASON_MAX]
    if not reason:
        local = (found.start.astimezone(local_tz), found.end.astimezone(local_tz))
        raise WalkInRefused(
            f"The doctor's {local[0]:%H:%M}–{local[1]:%H:%M} session is full: all slots and "
            f"{schedule.overflow_capacity} overflow place(s) are taken. "
            "To register the walk-in anyway, give an override reason.",
            schedule=schedule,
        )
    booking = _create(session, patient, doctor_id, department_id, current_user, overflow_time, OVERFLOW,
                      schedule.facility_id, OVERRIDE, f"walk-in: capacity override — {reason}")
    record_audit(
        session, current_user=current_user, action="WALKIN_OVERRIDE", resource_type="appointment",
        resource_id=booking.appointment.id, patient_id=patient.id, reason=reason,
        new_value={"reason": reason, "schedule_id": str(schedule.id), "capacity": schedule.capacity,
                   "overflow_capacity": schedule.overflow_capacity, "overflow_used": overflow_used},
    )
    return booking


def _create(session: AsyncSession, patient: Patient, doctor_id: uuid.UUID, department_id: Optional[uuid.UUID],
            current_user: dict, slot_time: datetime, slot_kind: str, facility_id: uuid.UUID, outcome: str,
            history_reason: str) -> WalkInBooking:
    actor = actor_id(current_user)
    appt = Appointment(
        id=uuid.uuid4(),
        patient_id=patient.id,
        uhid=patient.uhid,
        doctor_id=doctor_id,
        department_id=department_id,
        slot_time=slot_time,
        original_slot_time=slot_time,
        type="walkin",
        channel="desk",
        appt_type="walkin",
        slot_kind=slot_kind,
        booked_by_user_id=actor,
        facility_id=facility_id,
    )
    session.add(appt)
    set_status(session, appt, "checked_in", actor, history_reason, initial=True)
    emit_event(session, EventType.APPOINTMENT_BOOKED, ("appointment", appt.id), {
        **appointment_payload(appt),
        "slot_kind": slot_kind,
        "walkin_outcome": outcome,
        "booked_by_user_id": actor,
    })
    return WalkInBooking(appointment=appt, outcome=outcome)
