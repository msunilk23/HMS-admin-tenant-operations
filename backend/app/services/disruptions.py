"""Doctor disruption handling (A-12).

A disruption is a **delay**, a **blocked period** or **leave** for one doctor between ``start_at`` and ``end_at``.
Appointments with a slot in that window (scheduled, confirmed or checked in) are linked to it
(``appointments.disruption_id``).

* **Delay** — ``expected_time`` = slot + delay for every linked appointment. Patients who have not arrived get
  ``doctor_delayed`` (throttled: at most one per appointment per 30 min unless the time moves ≥ 15 min);
  checked-in patients are not messaged.
* **Block / leave** — also creates a schedule exception, so nothing new can be booked in the window. Patients who
  have not arrived get ``doctor_unavailable`` with the buttons reschedule / other doctor / cancel. They stay
  ``scheduled`` until they or staff act; they get no reminders and are never marked no-show while waiting.
* **Replies** (``notification.reply_received``): *reschedule* → the doctor's next free slot after the disruption
  within 7 days (``appt_rescheduled``), else flagged ``reschedule_no_slot``; *other doctor* → flagged for staff;
  *cancel* → cancelled (``appt_cancelled``). Only the first reply counts.
* **Staff** — bulk reschedule / cancel, alternatives in the same department and a move to another doctor.
* **Undo** — the exception is lifted, delays are cleared, and patients who were told and are still waiting get
  ``doctor_available``.

Booking moves take the schedule row lock and the A-11 capacity rule, like every booking.
"""
from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.tenant.appointment import Appointment
from app.models.tenant.doctor import Doctor
from app.models.tenant.doctor_schedule import DoctorSchedule
from app.models.tenant.doctor_schedule_exception import DoctorScheduleException
from app.models.tenant.patient import Patient
from app.models.tenant.schedule_disruption import ScheduleDisruption
from app.services.appointment_notifications import notify_appointment
from app.services.appointment_status import actor_id, occupies_capacity, set_status
from app.services.audit_service import record_audit
from app.services.disruption_rules import waiting_on_unavailable_doctor  # noqa: F401  (re-export)
from app.services.doctor_availability_service import available_slots, tenant_timezone, validate_slot
from app.services.facility_service import resolve_facility_id
from app.services.notifications import TemplateKey
from app.services.outbox import EventType, appointment_payload, emit_event
from app.worker.outbox_consumer import HandlerRegistry, OutboxMessage, quoted_schema

logger = logging.getLogger(__name__)

WAITING = ("scheduled", "confirmed")
LINKED = ("scheduled", "confirmed", "checked_in")
RESOLVED = ("reschedule", "moved", "cancel")
REPLY_CODES = ("reschedule", "other_doctor", "cancel")
DELAY_THROTTLE = timedelta(minutes=30)
DELAY_SIGNIFICANT_CHANGE = timedelta(minutes=15)
RESCHEDULE_SEARCH_DAYS = 7


class DisruptionError(ValueError):
    """The action is not possible (message is safe to show staff)."""


class SlotUnavailable(DisruptionError):
    """The target slot is not free."""


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


# ── reading ─────────────────────────────────────────────────────────────────

async def window_appointments(session: AsyncSession, doctor_id: uuid.UUID, start_at: datetime, end_at: datetime,
                              *, lock: bool = False) -> list[Appointment]:
    query = select(Appointment).where(
        Appointment.doctor_id == doctor_id,
        Appointment.slot_time >= _utc(start_at),
        Appointment.slot_time < _utc(end_at),
        Appointment.status.in_(LINKED),
    ).order_by(Appointment.slot_time)
    if lock:
        query = query.with_for_update()
    return list((await session.execute(query)).scalars().all())


async def describe(session: AsyncSession, appointments: list[Appointment]) -> list[dict]:
    patients = {}
    ids = {a.patient_id for a in appointments}
    if ids:
        rows = (await session.execute(select(Patient).where(Patient.id.in_(ids)))).scalars().all()
        patients = {p.id: p for p in rows}
    out = []
    for a in appointments:
        p = patients.get(a.patient_id)
        out.append({
            "appointment_id": a.id, "patient_id": a.patient_id,
            "patient_name": f"{p.first_name} {p.last_name}".strip() if p else "",
            "uhid": a.uhid, "slot_time": a.slot_time, "expected_time": a.expected_time, "status": a.status,
            "checked_in": a.status == "checked_in",
            "notified": a.disruption_notified_at is not None or a.delay_notified_at is not None,
            "reply": a.disruption_reply,
        })
    return out


# ── booking moves ───────────────────────────────────────────────────────────

async def next_free_slot(session: AsyncSession, doctor_id: uuid.UUID, after: datetime, tenant_schema: Optional[str],
                         *, days: int = RESCHEDULE_SEARCH_DAYS, skip: tuple[datetime, ...] = ()) -> Optional[datetime]:
    _, local_tz = await tenant_timezone(session, tenant_schema)
    after = max(_utc(after), datetime.now(timezone.utc))
    start_day = after.astimezone(local_tz).date()
    for offset in range(days + 1):
        _, slots = await available_slots(session, doctor_id, start_day + timedelta(days=offset),
                                         tenant_schema=tenant_schema, include_unavailable=False)
        for slot in slots:
            if slot.slot_time >= after and slot.slot_time not in skip:
                return slot.slot_time
    return None


async def _book_slot(session: AsyncSession, appt: Appointment, doctor_id: uuid.UUID, slot_time: datetime,
                     tenant_schema: Optional[str]) -> DoctorSchedule:
    """Check and lock ``slot_time`` for ``doctor_id`` (schedule row lock + capacity), excluding ``appt`` itself."""
    try:
        matching_slot, schedule = await validate_slot(session, doctor_id, slot_time, tenant_schema=tenant_schema)
    except ValueError as exc:
        raise SlotUnavailable(str(exc)) from None
    if session.bind is not None and session.bind.dialect.name != "sqlite":
        await session.execute(select(DoctorSchedule.id).where(DoctorSchedule.id == schedule.id).with_for_update())
    taken = await session.scalar(select(func.count(Appointment.id)).where(
        Appointment.doctor_id == doctor_id,
        Appointment.slot_time == _utc(slot_time),
        Appointment.id != appt.id,
        occupies_capacity(datetime.now(timezone.utc)),
        Appointment.slot_kind == "slot",
    )) or 0
    if taken >= matching_slot.capacity:
        raise SlotUnavailable("That slot is already full")
    return schedule


async def move_appointment(session: AsyncSession, appt: Appointment, doctor_id: uuid.UUID, slot_time: datetime,
                           actor: Optional[uuid.UUID], tenant_schema: Optional[str], *, resolution: str,
                           reason: str) -> Appointment:
    """Move ``appt`` to ``doctor_id`` at ``slot_time`` (same or another doctor) and tell the patient."""
    if appt.status not in WAITING:
        raise DisruptionError(f"Appointment status '{appt.status}' cannot be moved")
    schedule = await _book_slot(session, appt, doctor_id, slot_time, tenant_schema)
    previous_slot, previous_doctor = appt.slot_time, appt.doctor_id
    if doctor_id != appt.doctor_id:
        doctor = await session.get(Doctor, doctor_id)
        appt.doctor_id = doctor_id
        appt.department_id = doctor.department_id if doctor else appt.department_id
    appt.slot_time = _utc(slot_time)
    appt.facility_id = schedule.facility_id
    appt.expected_time = None
    appt.reminder_day_before_at = appt.reminder_hours_before_at = None
    appt.disruption_reply = resolution
    if appt.original_slot_time is None:
        appt.original_slot_time = previous_slot
    set_status(session, appt, "scheduled", actor, reason)
    emit_event(session, EventType.APPOINTMENT_RESCHEDULED, ("appointment", appt.id), {
        **appointment_payload(appt), "previous_slot_time": previous_slot, "previous_doctor_id": previous_doctor,
        "disruption_id": appt.disruption_id,
    })
    await notify_appointment(session, appt, TemplateKey.APPT_RESCHEDULED, tenant_schema)
    return appt


async def cancel_for_disruption(session: AsyncSession, appt: Appointment, actor: Optional[uuid.UUID],
                                tenant_schema: Optional[str], reason: str) -> None:
    previous = appt.status
    set_status(session, appt, "cancelled", actor, reason)
    appt.disruption_reply = "cancel"
    emit_event(session, EventType.APPOINTMENT_CANCELLED, ("appointment", appt.id), {
        **appointment_payload(appt), "previous_status": previous, "disruption_id": appt.disruption_id,
    })
    await notify_appointment(session, appt, TemplateKey.APPT_CANCELLED, tenant_schema)


# ── create / undo ───────────────────────────────────────────────────────────

def _delay_message_due(appt: Appointment, expected: datetime, now: datetime) -> bool:
    if appt.delay_notified_at is None or appt.delay_notified_expected_time is None:
        return True
    if now - _utc(appt.delay_notified_at) >= DELAY_THROTTLE:
        return True
    return abs(expected - _utc(appt.delay_notified_expected_time)) >= DELAY_SIGNIFICANT_CHANGE


async def create_disruption(session: AsyncSession, payload, current_user: dict) -> ScheduleDisruption:
    doctor = await session.get(Doctor, payload.doctor_id)
    if doctor is None:
        raise LookupError("Doctor not found")
    facility_id = await resolve_facility_id(session, payload.facility_id)
    actor = actor_id(current_user)
    tenant_schema = current_user.get("tenant_schema")
    now = datetime.now(timezone.utc)
    start_at, end_at = _utc(payload.start_at), _utc(payload.end_at)
    disruption = ScheduleDisruption(
        id=uuid.uuid4(), doctor_id=doctor.id, facility_id=facility_id, disruption_type=payload.disruption_type,
        start_at=start_at, end_at=end_at, delay_minutes=payload.delay_minutes,
        reason_internal=payload.reason_internal, created_by=actor,
    )
    session.add(disruption)
    if payload.disruption_type in ("block", "leave"):
        exception = DoctorScheduleException(
            id=uuid.uuid4(), doctor_id=doctor.id, exception_type=payload.disruption_type, start_datetime=start_at,
            end_datetime=end_at, reason=payload.reason_internal, created_by_user_id=actor, is_active=True,
        )
        session.add(exception)
        await session.flush()
        disruption.schedule_exception_id = exception.id
    await session.flush()

    _, local_tz = await tenant_timezone(session, tenant_schema)
    affected = await window_appointments(session, doctor.id, start_at, end_at, lock=True)
    for appt in affected:
        appt.disruption_id = disruption.id
        if payload.disruption_type == "delay":
            expected = _utc(appt.slot_time) + timedelta(minutes=payload.delay_minutes)
            appt.expected_time = expected
            if appt.status in WAITING and _delay_message_due(appt, expected, now):
                await notify_appointment(session, appt, TemplateKey.DOCTOR_DELAYED, tenant_schema, extra={
                    "expected_time": expected.astimezone(local_tz).strftime("%I:%M %p")})
                appt.delay_notified_at, appt.delay_notified_expected_time = now, expected
        else:
            appt.disruption_reply = None
            if appt.status in WAITING:
                await notify_appointment(session, appt, TemplateKey.DOCTOR_UNAVAILABLE, tenant_schema)
                appt.disruption_notified_at = now
    emit_event(session, EventType.DISRUPTION_CREATED, ("schedule_disruption", disruption.id), {
        "disruption_id": disruption.id, "doctor_id": doctor.id, "disruption_type": disruption.disruption_type,
        "start_at": start_at, "end_at": end_at, "delay_minutes": disruption.delay_minutes,
        "affected": len(affected),
    })
    record_audit(session, current_user=current_user, action="DISRUPTION_CREATED", resource_type="schedule_disruption",
                 resource_id=disruption.id, new_value={
                     "doctor_id": str(doctor.id), "type": disruption.disruption_type, "start_at": start_at.isoformat(),
                     "end_at": end_at.isoformat(), "delay_minutes": disruption.delay_minutes,
                     "affected": len(affected)})
    return disruption


async def undo_disruption(session: AsyncSession, disruption: ScheduleDisruption, current_user: dict) -> None:
    if disruption.cancelled_at is not None:
        raise DisruptionError("This disruption was already undone")
    actor = actor_id(current_user)
    tenant_schema = current_user.get("tenant_schema")
    now = datetime.now(timezone.utc)
    disruption.cancelled_at, disruption.cancelled_by = now, actor
    if disruption.schedule_exception_id:
        exception = await session.get(DoctorScheduleException, disruption.schedule_exception_id)
        if exception is not None:
            exception.is_active = False
    linked = (await session.execute(select(Appointment).where(
        Appointment.disruption_id == disruption.id).with_for_update())).scalars().all()
    told = 0
    for appt in linked:
        if appt.disruption_reply in RESOLVED:
            continue                                   # moved or cancelled: keep the link for the record
        was_told = appt.disruption_notified_at is not None or (
            disruption.disruption_type == "delay" and appt.delay_notified_at is not None)
        if appt.status in WAITING and was_told:
            await notify_appointment(session, appt, TemplateKey.DOCTOR_AVAILABLE, tenant_schema)
            told += 1
        if disruption.disruption_type == "delay":
            appt.expected_time = None
        appt.disruption_id = None
        appt.disruption_reply = None
        appt.disruption_notified_at = None
    emit_event(session, EventType.DISRUPTION_CANCELLED, ("schedule_disruption", disruption.id), {
        "disruption_id": disruption.id, "doctor_id": disruption.doctor_id, "told_available": told,
    })
    record_audit(session, current_user=current_user, action="DISRUPTION_CANCELLED",
                 resource_type="schedule_disruption", resource_id=disruption.id,
                 new_value={"told_available": told})


# ── replies ─────────────────────────────────────────────────────────────────

async def apply_reply(session: AsyncSession, appointment_id: uuid.UUID, code: str,
                      tenant_schema: Optional[str]) -> Optional[str]:
    """Act on a patient's button reply to ``doctor_unavailable``; the resolution, or None when ignored."""
    if code not in REPLY_CODES:
        return None
    appt = (await session.execute(select(Appointment).where(
        Appointment.id == appointment_id).with_for_update())).scalar_one_or_none()
    if appt is None or appt.status not in WAITING or appt.disruption_id is None or appt.disruption_reply is not None:
        return None
    disruption = await session.get(ScheduleDisruption, appt.disruption_id)
    if disruption is None or disruption.cancelled_at is not None or disruption.disruption_type == "delay":
        return None
    if code == "other_doctor":
        appt.disruption_reply = "other_doctor"
    elif code == "cancel":
        await cancel_for_disruption(session, appt, None, tenant_schema, "patient cancelled: doctor unavailable")
    else:
        slot = await next_free_slot(session, appt.doctor_id, disruption.end_at, tenant_schema)
        moved = False
        while slot is not None and not moved:
            try:
                async with session.begin_nested():
                    await move_appointment(session, appt, appt.doctor_id, slot, None, tenant_schema,
                                           resolution="reschedule", reason="patient asked to reschedule")
                moved = True
            except SlotUnavailable:
                slot = await next_free_slot(session, appt.doctor_id, slot + timedelta(minutes=1), tenant_schema)
        if not moved:
            appt.disruption_reply = "reschedule_no_slot"
    return appt.disruption_reply


class DisruptionReplyHandler:
    """Outbox handler for ``notification.reply_received`` (A-12)."""

    def __init__(self, session_factory: Optional[async_sessionmaker] = None) -> None:
        if session_factory is None:
            from app.db.engine import AsyncSessionLocal
            session_factory = AsyncSessionLocal
        self.session_factory = session_factory

    def register(self, registry: HandlerRegistry) -> None:
        registry.register(EventType.NOTIFICATION_REPLY_RECEIVED)(self.handle)

    @asynccontextmanager
    async def _session(self, schema: str):
        async with self.session_factory() as session:
            await session.execute(text(f"SET search_path TO {quoted_schema(schema)}, public"))
            yield session

    async def handle(self, message: OutboxMessage) -> None:
        payload = message.payload
        if payload.get("template_key") != TemplateKey.DOCTOR_UNAVAILABLE or not payload.get("appointment_id"):
            return
        async with self._session(message.tenant_schema) as s:
            result = await apply_reply(s, uuid.UUID(str(payload["appointment_id"])), str(payload.get("reply", "")),
                                       message.tenant_schema)
            await s.commit()
        if result:
            logger.info("appointment %s: reply to doctor_unavailable → %s", payload["appointment_id"], result)


# ── staff actions ───────────────────────────────────────────────────────────

async def bulk_action(session: AsyncSession, disruption: ScheduleDisruption, action: str,
                      appointment_ids: list[uuid.UUID], current_user: dict) -> tuple[list, list]:
    actor = actor_id(current_user)
    tenant_schema = current_user.get("tenant_schema")
    done, failed = [], []
    for appointment_id in appointment_ids:
        appt = (await session.execute(select(Appointment).where(
            Appointment.id == appointment_id).with_for_update())).scalar_one_or_none()
        if appt is None or appt.disruption_id != disruption.id or appt.status not in WAITING \
                or appt.disruption_reply in RESOLVED:
            failed.append((appointment_id, "not waiting on this disruption"))
            continue
        if action == "cancel":
            await cancel_for_disruption(session, appt, actor, tenant_schema, "doctor unavailable")
            done.append(appointment_id)
            continue
        after = disruption.end_at
        slot = await next_free_slot(session, appt.doctor_id, after, tenant_schema)
        try:
            if slot is None:
                raise SlotUnavailable(f"no free slot within {RESCHEDULE_SEARCH_DAYS} days")
            async with session.begin_nested():
                await move_appointment(session, appt, appt.doctor_id, slot, actor, tenant_schema,
                                       resolution="reschedule", reason="rescheduled: doctor unavailable")
            done.append(appointment_id)
        except DisruptionError as exc:
            failed.append((appointment_id, str(exc)))
    return done, failed


async def alternatives(session: AsyncSession, appt: Appointment, tenant_schema: Optional[str]) -> list[dict]:
    """Doctors of the same department with their first free slot from the appointment's time (7 days)."""
    doctor = await session.get(Doctor, appt.doctor_id)
    if doctor is None or doctor.department_id is None:
        return []
    others = (await session.execute(select(Doctor).where(
        Doctor.department_id == doctor.department_id, Doctor.id != doctor.id,
        Doctor.is_active.is_(True)))).scalars().all()
    options = []
    for other in others:
        slot = await next_free_slot(session, other.id, appt.slot_time, tenant_schema)
        if slot is not None:
            options.append({"doctor_id": other.id, "doctor_name": other.full_name, "slot_time": slot})
    return sorted(options, key=lambda o: o["slot_time"])
