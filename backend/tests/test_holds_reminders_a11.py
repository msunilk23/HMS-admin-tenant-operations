"""
A-11 — Holds, confirmations and reminders.

Acceptance criteria:
  * held slot unavailable to others until expiry;
  * expired hold frees capacity;
  * reminders scheduled and skipped correctly;
  * (decided 2 Dec) notification variables cleared 30 days after sent/failed, not before;
  * (decided 2 Dec) the in-process booking lock is gone (the PostgreSQL row lock stays) — concurrency on PostgreSQL.
"""
import asyncio
import uuid
from datetime import datetime, time, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1 import appointments as appointments_api
from app.api.v1.appointments import (
    book_appointment, cancel_appointment, confirm_hold, hold_appointment, reschedule_appointment,
)
from app.core.config import settings
from app.schemas.appointment import AppointmentCreate, AppointmentReschedule
from app.services.appointment_holds import HoldExpiryJob
from app.services.appointment_reminders import AppointmentReminderJob
from app.services.doctor_availability_service import available_slots
from app.services.notification_delivery import NotificationDelivery
from app.services.walkin_booking import book_walkin
from app.models.tenant.patient import Patient
from app.worker.jobs import default_jobs
from tests.test_appointment_lifecycle_a10 import _events, _history, _notifications, _status
from tests.test_facilities_a06 import _IST, _alembic, _columns, _drop, _engine, _exec, _fetch, _register, _run
from tests.test_walkins_a09 import _at, _day, _doctor, _patient, _user, _with_session, tenant  # noqa: F401


def test_migration_adds_reminder_markers_and_is_reversible():
    schema = f"a11m_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        _alembic(schema, "upgrade", "head")
        assert {"reminder_day_before_at", "reminder_hours_before_at"} <= _run(_columns(schema, "appointments"))
        indexes = _run(_fetch(schema, "SELECT indexdef FROM pg_indexes WHERE schemaname = :s"
                                      " AND indexname = 'ix_appointments_held_expiry'", s=schema))
        assert len(indexes) == 1 and "WHERE" in indexes[0]["indexdef"] and "held" in indexes[0]["indexdef"]
        _alembic(schema, "downgrade", "0103")
        assert not ({"reminder_day_before_at", "reminder_hours_before_at"} & _run(_columns(schema, "appointments")))
        _alembic(schema, "upgrade", "head")
    finally:
        _run(_drop(schema))


def _call(schema, fn, *args, **kwargs):
    return _run(_with_session(schema, lambda s: fn(*args, session=s, **kwargs)))


def _payload(patient_id, doctor_id, slot_time):
    return AppointmentCreate(patient_id=patient_id, doctor_id=doctor_id, slot_time=slot_time, channel="web")


def _hold(schema, doctor_id, slot_time, patient_id=None):
    return _call(schema, hold_appointment, _payload(patient_id or _patient(schema), doctor_id, slot_time),
                 current_user=_user(schema))


def _book(schema, doctor_id, slot_time, patient_id=None):
    return _call(schema, book_appointment, _payload(patient_id or _patient(schema), doctor_id, slot_time),
                 current_user=_user(schema))


def _expire(schema, appt_id, minutes_ago=1):
    _run(_exec(schema, "UPDATE appointments SET hold_expires_at = now() - make_interval(mins => :m) WHERE id = :a",
               a=appt_id, m=minutes_ago))


def _slot(schema, doctor_id, day, slot_time):
    _, slots = _run(_with_session(schema, lambda s: available_slots(s, doctor_id, day, tenant_schema=schema)))
    return next(s for s in slots if s.slot_time == slot_time)


# ── holds ─────────────────────────────────────────────────────────────────────

def test_hold_reserves_the_slot_until_it_expires(tenant):
    day = _day()
    doctor = _doctor(tenant, day)                                   # 09:00–10:00, 30 min, capacity 1
    before = datetime.now(timezone.utc)
    held = _hold(tenant, doctor, _at(day, 9, 0))
    assert held.status == "held" and held.slot_kind == "slot"
    expected = before + timedelta(minutes=settings.APPOINTMENT_HOLD_MINUTES)
    assert abs((held.hold_expires_at - expected).total_seconds()) < 30
    assert _history(tenant, held.id)[0]["to_status"] == "held"
    assert _events(tenant, held.id) == ["appointment.held"]
    assert _notifications(tenant, held.id) == []                    # nothing to the patient until confirmed

    slot = _slot(tenant, doctor, day, _at(day, 9, 0))
    assert not slot.is_available and slot.booked_count == 1
    for attempt in (_book, _hold):
        with pytest.raises(HTTPException) as exc:
            attempt(tenant, doctor, _at(day, 9, 0))
        assert exc.value.status_code == 409


def test_expired_hold_frees_capacity_before_the_worker_runs(tenant):
    day = _day()
    doctor = _doctor(tenant, day)
    held = _hold(tenant, doctor, _at(day, 9, 0))
    _expire(tenant, held.id)
    assert _status(tenant, held.id) == "held"                       # not released yet
    assert _slot(tenant, doctor, day, _at(day, 9, 0)).is_available
    booked = _book(tenant, doctor, _at(day, 9, 0))
    assert booked.status == "scheduled"


def test_walkin_ignores_an_expired_hold(tenant):
    day = _day()
    doctor = _doctor(tenant, day)
    held = _hold(tenant, doctor, _at(day, 9, 0))
    _expire(tenant, held.id)
    patient_id = _patient(tenant)

    async def go(s):
        patient = await s.get(Patient, patient_id)
        booking = await book_walkin(s, patient=patient, doctor_id=doctor, department_id=None,
                                    current_user=_user(tenant), now=_at(day, 9, 5))
        await s.commit()
        return booking
    assert _run(_with_session(tenant, go)).appointment.slot_time == _at(day, 9, 0)


def test_confirm_turns_a_hold_into_a_booking(tenant):
    day = _day()
    doctor = _doctor(tenant, day)
    held = _hold(tenant, doctor, _at(day, 9, 0))
    user = _user(tenant)
    confirmed = _call(tenant, confirm_hold, held.id, current_user=user)
    assert confirmed.status == "scheduled" and confirmed.hold_expires_at is None
    assert [(h["from_status"], h["to_status"]) for h in _history(tenant, held.id)] == [
        (None, "held"), ("held", "scheduled")]
    assert _events(tenant, held.id) == ["appointment.booked", "appointment.held"]
    assert _notifications(tenant, held.id) == ["appt_confirmed"]
    assert not _slot(tenant, doctor, day, _at(day, 9, 0)).is_available


def test_confirm_is_refused_for_an_expired_hold_or_another_status(tenant):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "10:00"),))
    held = _hold(tenant, doctor, _at(day, 9, 0))
    _expire(tenant, held.id)
    with pytest.raises(HTTPException) as exc:
        _call(tenant, confirm_hold, held.id, current_user=_user(tenant))
    assert exc.value.status_code == 409
    booked = _book(tenant, doctor, _at(day, 9, 30))
    with pytest.raises(HTTPException) as exc:
        _call(tenant, confirm_hold, booked.id, current_user=_user(tenant))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        _call(tenant, confirm_hold, uuid.uuid4(), current_user=_user(tenant))
    assert exc.value.status_code == 404


def test_cancelling_a_hold_sends_no_message(tenant):
    day = _day()
    doctor = _doctor(tenant, day)
    held = _hold(tenant, doctor, _at(day, 9, 0))
    _call(tenant, cancel_appointment, held.id, None, current_user=_user(tenant))
    assert _status(tenant, held.id) == "cancelled"
    assert _notifications(tenant, held.id) == []


def _release(schema, now=None):
    async def go():
        engine = _engine(schema)
        try:
            return await HoldExpiryJob(session_factory=async_sessionmaker(engine, expire_on_commit=False)).run(
                schema, now=now)
        finally:
            await engine.dispose()
    return _run(go())


def test_worker_releases_expired_holds(tenant):
    day = _day()
    doctor = _doctor(tenant, day)
    expired = _hold(tenant, doctor, _at(day, 9, 0))
    live = _hold(tenant, doctor, _at(day, 9, 30))
    _expire(tenant, expired.id)
    assert _release(tenant) >= 1
    assert (_status(tenant, expired.id), _status(tenant, live.id)) == ("cancelled", "held")
    [_, released] = _history(tenant, expired.id)
    assert (released["from_status"], released["to_status"], released["actor_user_id"]) == ("held", "cancelled", None)
    assert released["reason"] == "hold expired"
    assert _events(tenant, expired.id) == ["appointment.held", "appointment.hold_expired"]
    assert _notifications(tenant, expired.id) == []
    assert _release(tenant) == 0


# ── concurrency (PostgreSQL row lock only) ────────────────────────────────────

def test_in_process_booking_lock_is_gone():
    assert not hasattr(appointments_api, "_booking_slot_lock")
    assert not hasattr(appointments_api, "_BOOKING_SLOT_LOCKS")


def test_concurrent_holds_and_bookings_never_exceed_capacity(tenant):
    day = _day()
    doctor = _doctor(tenant, day, capacity=2)
    slot = _at(day, 9, 0)
    patients = [_patient(tenant) for _ in range(8)]

    async def one(index, patient_id):
        engine = _engine(tenant)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)() as s:
                fn = hold_appointment if index % 2 else book_appointment
                try:
                    await fn(_payload(patient_id, doctor, slot), session=s, current_user=_user(tenant))
                    return "ok"
                except HTTPException as exc:
                    return exc.status_code
        finally:
            await engine.dispose()

    async def all_at_once():
        return await asyncio.gather(*(one(i, p) for i, p in enumerate(patients)))

    outcomes = _run(all_at_once())
    assert outcomes.count("ok") == 2 and outcomes.count(409) == 6
    rows = _run(_fetch(tenant, "SELECT count(*) AS n FROM appointments WHERE doctor_id = :d AND slot_time = :t"
                               " AND status IN ('held', 'scheduled')", d=doctor, t=slot))
    assert rows[0]["n"] == 2


def test_last_capacity_booking_is_concurrency_safe_on_postgres(tenant):
    """Moved from test_phase_a4_doctor_schedule (SQLite) in A-11: capacity 2, three concurrent bookings."""
    day = _day()
    doctor = _doctor(tenant, day, capacity=2)
    slot = _at(day, 9, 0)
    patients = [_patient(tenant) for _ in range(3)]

    async def one(patient_id):
        engine = _engine(tenant)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)() as s:
                try:
                    await book_appointment(_payload(patient_id, doctor, slot), session=s, current_user=_user(tenant))
                    return "ok"
                except HTTPException as exc:
                    return exc.status_code
        finally:
            await engine.dispose()

    async def all_at_once():
        return await asyncio.gather(*(one(p) for p in patients))

    assert sorted(_run(all_at_once()), key=str) == [409, "ok", "ok"]


# ── reminders ─────────────────────────────────────────────────────────────────

def _remind(schema, now):
    async def go():
        engine = _engine(schema)
        try:
            job = AppointmentReminderJob(session_factory=async_sessionmaker(engine, expire_on_commit=False))
            return await job.run(schema, now=now)
        finally:
            await engine.dispose()
    return _run(go())


def _appt(schema, doctor_id, slot_time, *, status="scheduled", created_at, appt_type="opd"):
    appt_id = uuid.uuid4()
    patient_id = _patient(schema)
    _run(_exec(schema, "INSERT INTO appointments (id, patient_id, uhid, doctor_id, slot_time, status, type, channel,"
                       " appt_type, slot_kind, facility_id, created_at, updated_at) VALUES (:a, :p,"
                       " (SELECT uhid FROM patients WHERE id = :p), :d, :s, :st, 'phone', 'phone', :t, 'slot',"
                       " (SELECT id FROM facilities WHERE is_default), :c, :c)",
               a=appt_id, p=patient_id, d=doctor_id, s=slot_time, st=status, t=appt_type, c=created_at))
    return appt_id


def _local(day, hh, mm=0):
    return datetime.combine(day, time(hh, mm), tzinfo=_IST).astimezone(timezone.utc)


def _reminders(schema, appt_id):
    return [r["template_key"] for r in _run(_fetch(
        schema, "SELECT template_key FROM notifications WHERE appointment_id = :a", a=appt_id))]


def test_day_before_reminder_is_sent_once_after_the_configured_time(tenant, monkeypatch):
    monkeypatch.setattr(settings, "REMINDER_DAY_BEFORE_LOCAL_TIME", "18:00")
    today = _day(30)
    tomorrow = today + timedelta(days=1)
    doctor = _doctor(tenant, today)
    early = _local(today, 9)
    ids = {
        "scheduled": _appt(tenant, doctor, _local(tomorrow, 10), created_at=early),
        "confirmed": _appt(tenant, doctor, _local(tomorrow, 11), status="confirmed", created_at=early),
        "cancelled": _appt(tenant, doctor, _local(tomorrow, 10), status="cancelled", created_at=early),
        "held": _appt(tenant, doctor, _local(tomorrow, 10), status="held", created_at=early),
        "day_after": _appt(tenant, doctor, _local(tomorrow + timedelta(days=1), 10), created_at=early),
        "booked_late": _appt(tenant, doctor, _local(tomorrow, 10), created_at=_local(today, 18, 2)),
    }
    _remind(tenant, _local(today, 17, 55))
    assert all(_reminders(tenant, a) == [] for a in ids.values())          # before 18:00: nothing yet
    _remind(tenant, _local(today, 18, 5))
    sent = {k for k, a in ids.items() if _reminders(tenant, a) == ["appt_reminder"]}
    assert sent == {"scheduled", "confirmed"}
    _remind(tenant, _local(today, 18, 20))                                 # idempotent
    assert _reminders(tenant, ids["scheduled"]) == ["appt_reminder"]
    variables = _run(_fetch(tenant, "SELECT variables FROM notifications WHERE appointment_id = :a",
                            a=ids["scheduled"]))[0]["variables"]
    assert set(variables) == {"patient_name", "hospital_name", "appointment_date", "appointment_time", "doctor_name"}
    assert variables["appointment_time"] == "10:00 AM"


def test_day_before_reminder_is_not_sent_late_on_the_appointment_day(tenant, monkeypatch):
    monkeypatch.setattr(settings, "REMINDER_DAY_BEFORE_LOCAL_TIME", "18:00")
    today = _day(31)
    doctor = _doctor(tenant, today)
    appt = _appt(tenant, doctor, _local(today, 15), created_at=_local(today - timedelta(days=3), 9))
    _remind(tenant, _local(today, 8))                                       # worker was down last evening
    assert _reminders(tenant, appt) == []


def test_hours_before_reminder(tenant, monkeypatch):
    monkeypatch.setattr(settings, "REMINDER_HOURS_BEFORE", 2)
    day = _day(32)
    doctor = _doctor(tenant, day)
    now = _local(day, 10)
    long_ago = _local(day - timedelta(days=5), 9)
    ids = {
        "in_90_min": _appt(tenant, doctor, now + timedelta(minutes=90), created_at=long_ago),
        "in_3_h": _appt(tenant, doctor, now + timedelta(hours=3), created_at=long_ago),
        "past": _appt(tenant, doctor, now - timedelta(minutes=10), created_at=long_ago),
        "checked_in": _appt(tenant, doctor, now + timedelta(minutes=60), status="checked_in", created_at=long_ago),
        "walkin": _appt(tenant, doctor, now + timedelta(minutes=30), status="checked_in", appt_type="walkin",
                        created_at=long_ago),
        "booked_inside_window": _appt(tenant, doctor, now + timedelta(minutes=100), created_at=now - timedelta(minutes=5)),
    }
    _remind(tenant, now)
    sent = {k for k, a in ids.items() if _reminders(tenant, a)}
    assert sent == {"in_90_min"}
    _remind(tenant, now + timedelta(minutes=5))
    assert _reminders(tenant, ids["in_90_min"]) == ["appt_reminder"]


def test_reschedule_resets_reminders(tenant):
    day = _day()
    doctor = _doctor(tenant, day)
    booked = _book(tenant, doctor, _at(day, 9, 0))
    _run(_exec(tenant, "UPDATE appointments SET reminder_day_before_at = now(), reminder_hours_before_at = now()"
                       " WHERE id = :a", a=booked.id))
    _call(tenant, reschedule_appointment, booked.id, AppointmentReschedule(slot_time=_at(day, 9, 30)),
          current_user=_user(tenant))
    row = _run(_fetch(tenant, "SELECT reminder_day_before_at, reminder_hours_before_at FROM appointments"
                              " WHERE id = :a", a=booked.id))[0]
    assert row == {"reminder_day_before_at": None, "reminder_hours_before_at": None}


def test_reminder_and_hold_jobs_are_registered_per_tenant():
    jobs = {j.name: j for j in default_jobs()}
    for name in ("appointment_reminders", "appointment_hold_expiry", "notification_variables_retention"):
        assert jobs[name].per_tenant and jobs[name].interval_seconds > 0


# ── notification variables retention (30 days) ───────────────────────────────

def _notification(schema, *, status, sent_days_ago=None, failed_days_ago=None):
    nid, patient_id = uuid.uuid4(), _patient(schema)
    _run(_exec(schema, "INSERT INTO notifications (id, patient_id, template_key, language, channels, status,"
                       " variables, sent_at, failed_at) VALUES (:n, :p, 'appt_confirmed', 'en', '[\"sms\"]', :st,"
                       " '{\"patient_name\": \"Test\"}',"
                       " CASE WHEN CAST(:sd AS int) IS NULL THEN NULL ELSE now() - make_interval(days => :sd) END,"
                       " CASE WHEN CAST(:fd AS int) IS NULL THEN NULL ELSE now() - make_interval(days => :fd) END)",
               n=nid, p=patient_id, st=status, sd=sent_days_ago, fd=failed_days_ago))
    return nid


def _variables(schema, nid):
    return _run(_fetch(schema, "SELECT variables FROM notifications WHERE id = :n", n=nid))[0]["variables"]


def test_notification_variables_are_cleared_after_30_days(tenant):
    old_sent = _notification(tenant, status="delivered", sent_days_ago=31)
    old_failed = _notification(tenant, status="failed", failed_days_ago=31)
    recent = _notification(tenant, status="sent", sent_days_ago=29)
    queued = _notification(tenant, status="queued")

    async def go():
        engine = _engine(tenant)
        try:
            delivery = NotificationDelivery(session_factory=async_sessionmaker(engine, expire_on_commit=False))
            return await delivery.clear_old_variables(tenant)
        finally:
            await engine.dispose()

    assert _run(go()) >= 2
    assert _variables(tenant, old_sent) == {} and _variables(tenant, old_failed) == {}
    assert _variables(tenant, recent) == {"patient_name": "Test"}
    assert _variables(tenant, queued) == {"patient_name": "Test"}
    status = _run(_fetch(tenant, "SELECT status, template_key FROM notifications WHERE id = :n", n=old_sent))[0]
    assert status == {"status": "delivered", "template_key": "appt_confirmed"}
