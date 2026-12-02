"""
A-09 — Walk-ins through appointments with overflow.

Acceptance criteria:
  * a walk-in consumes a free slot;
  * with none left it uses overflow;
  * overflow full → refused;
  * override recorded;
  * concurrent walk-ins never exceed slot + overflow capacity.

Also: ``doctor_schedules.overflow_capacity`` (default 0); walk-in registration
(``POST /api/v1/queue`` with a doctor and no appointment) creates an appointment
``appt_type=walkin``/``channel=desk`` linked to the token and visit; the slot in progress
counts as free; with no session left today the walk-in is registered without a capacity
check (decision 2 Dec); a receptionist may override a full session with a reason (audited);
online availability counts walk-ins in slots and ignores overflow.
"""
import asyncio
import uuid
from datetime import date, datetime, time, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.appointments import book_appointment
from app.api.v1.queue import issue_token
from app.models.tenant.patient import Patient
from app.schemas.appointment import AppointmentCreate
from app.schemas.queue import QueueTokenCreate
from app.services import walkin_booking
from app.services.doctor_availability_service import available_slots
from app.services.tenant_provisioning import run_tenant_migrations_sync
from app.services.walkin_booking import WalkInRefused, book_walkin
from tests.test_facilities_a06 import _IST, _alembic, _columns, _drop, _engine, _exec, _fetch, _register, _run


# ── migration ─────────────────────────────────────────────────────────────────

def test_migration_adds_overflow_capacity_and_is_reversible():
    schema = f"a09m_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        _alembic(schema, "upgrade", "0102")
        doctor, schedule = uuid.uuid4(), uuid.uuid4()
        _run(_exec(schema, "INSERT INTO doctors (id, user_id, full_name, specialization)"
                           " VALUES (:d, :u, 'Dr M', 'GM')", d=doctor, u=uuid.uuid4()))
        _run(_exec(schema, "INSERT INTO doctor_schedules (id, doctor_id, weekday, start_time, end_time,"
                           " slot_duration_minutes, capacity, is_active, facility_id)"
                           " VALUES (:s, :d, 0, '09:00', '12:00', 15, 1, true, (SELECT id FROM facilities))",
                   s=schedule, d=doctor))
        _alembic(schema, "upgrade", "head")
        assert _run(_fetch(schema, "SELECT overflow_capacity FROM doctor_schedules")) == [{"overflow_capacity": 0}]
        with pytest.raises(IntegrityError):
            _run(_exec(schema, "UPDATE doctor_schedules SET overflow_capacity = -1"))
        _alembic(schema, "downgrade", "0102")
        assert "overflow_capacity" not in _run(_columns(schema, "doctor_schedules"))
        assert _run(_fetch(schema, "SELECT count(*) AS n FROM doctor_schedules"))[0]["n"] == 1
        _alembic(schema, "upgrade", "head")
    finally:
        _run(_drop(schema))


# ── fixtures and helpers ──────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def tenant():
    schema = f"a09_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        run_tenant_migrations_sync(schema)
        yield schema
    finally:
        _run(_drop(schema))


def _user(schema, role="receptionist"):
    return {"sub": str(uuid.uuid4()), "role": role, "tenant_schema": schema, "timezone": "Asia/Kolkata"}


def _day(offset_days: int = 14) -> date:
    return datetime.now(_IST).date() + timedelta(days=offset_days)


def _at(day: date, hh: int, mm: int = 0) -> datetime:
    """Tenant-local wall clock time on ``day`` as UTC."""
    return datetime.combine(day, time(hh, mm), tzinfo=_IST).astimezone(timezone.utc)


def _doctor(schema, day: date, sessions=(("09:00", "10:00"),), capacity=1, overflow=0, duration=30,
            fee=0) -> uuid.UUID:
    doctor_id = uuid.uuid4()
    _run(_exec(schema, "INSERT INTO doctors (id, user_id, full_name, specialization, consultation_fee)"
                       " VALUES (:d, :u, 'Dr A09', 'GM', :fee)", d=doctor_id, u=uuid.uuid4(), fee=fee))
    for start, end in sessions:
        _run(_exec(schema, "INSERT INTO doctor_schedules (id, doctor_id, weekday, start_time, end_time,"
                           " slot_duration_minutes, capacity, overflow_capacity, is_active, effective_from,"
                           " effective_to, facility_id) VALUES (:s, :d, :w, :st, :en, :dur, :c, :o, true, :day,"
                           " :day, (SELECT id FROM facilities WHERE is_default))",
                   s=uuid.uuid4(), d=doctor_id, w=day.weekday(), st=time.fromisoformat(start),
                   en=time.fromisoformat(end), dur=duration, c=capacity, o=overflow, day=day))
    return doctor_id


def _patient(schema) -> uuid.UUID:
    patient_id = uuid.uuid4()
    _run(_exec(schema, "INSERT INTO patients (id, uhid, first_name, last_name, gender, phone)"
                       " VALUES (:p, :u, 'Test', 'Walkin', 'female', '9000000009')",
               p=patient_id, u=f"A9-{uuid.uuid4().hex[:8]}"))
    return patient_id


async def _with_session(schema, fn):
    engine = _engine(schema)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)() as s:
            return await fn(s)
    finally:
        await engine.dispose()


def _walkin(schema, doctor_id, now, override_reason=None, user=None):
    """Run the walk-in booking service and commit; returns (outcome, appointment row)."""
    patient_id = _patient(schema)

    async def go(s):
        patient = await s.get(Patient, patient_id)
        booking = await book_walkin(s, patient=patient, doctor_id=doctor_id, department_id=None,
                                    current_user=user or _user(schema), override_reason=override_reason, now=now)
        await s.commit()
        return booking.outcome, booking.appointment
    return _run(_with_session(schema, go))


def _register_walkin(schema, doctor_id, now, monkeypatch, override_reason=None, user=None):
    """Full reception flow: POST /api/v1/queue as a walk-in."""
    monkeypatch.setattr(walkin_booking, "_utcnow", lambda: now)
    patient_id = _patient(schema)
    payload = QueueTokenCreate(patient_id=patient_id, doctor_id=doctor_id, queue_type="consultation",
                               walkin_override_reason=override_reason)
    return _run(_with_session(schema, lambda s: issue_token(payload, session=s,
                                                             current_user=user or _user(schema))))


def _appointments(schema, doctor_id):
    return _run(_fetch(schema, "SELECT id, slot_time, slot_kind, appt_type, channel, type, status, facility_id,"
                               " booked_by_user_id FROM appointments WHERE doctor_id = :d ORDER BY created_at",
                       d=doctor_id))


# ── a walk-in consumes a free slot ────────────────────────────────────────────

def test_walkin_takes_the_slot_in_progress_then_the_next_free_slot(tenant):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "11:00"),))
    now = _at(day, 9, 40)                                   # 09:30 slot is in progress and free
    assert _walkin(tenant, doctor, now)[0] == "slot"
    outcome, appt = _walkin(tenant, doctor, now)
    assert outcome == "slot"
    assert [a["slot_time"] for a in _appointments(tenant, doctor)] == [_at(day, 9, 30), _at(day, 10, 0)]
    assert appt.slot_kind == "slot" and appt.appt_type == "walkin" and appt.channel == "desk"


def test_walkin_skips_booked_and_finished_slots(tenant):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "11:00"),))
    _walkin(tenant, doctor, _at(day, 8, 0))                 # before the session: first slot 09:00
    _walkin(tenant, doctor, _at(day, 8, 0))                 # 09:30
    _walkin(tenant, doctor, _at(day, 10, 5))                # 10:00 is in progress → taken
    assert [a["slot_time"] for a in _appointments(tenant, doctor)] == [
        _at(day, 9, 0), _at(day, 9, 30), _at(day, 10, 0)]
    assert _walkin(tenant, doctor, _at(day, 10, 5))[1].slot_time == _at(day, 10, 30)


def test_walkin_between_sessions_goes_to_the_next_session(tenant):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "10:00"), ("16:00", "17:00")))
    assert _walkin(tenant, doctor, _at(day, 12, 0))[1].slot_time == _at(day, 16, 0)


def test_reception_walkin_creates_a_linked_appointment(tenant, monkeypatch):
    day = _day()
    doctor = _doctor(tenant, day)
    user = _user(tenant)
    token = _register_walkin(tenant, doctor, _at(day, 9, 10), monkeypatch, user=user)
    [appt] = _appointments(tenant, doctor)
    assert token.appointment_id == appt["id"]
    assert (appt["appt_type"], appt["channel"], appt["type"], appt["slot_kind"], appt["status"]) == (
        "walkin", "desk", "walkin", "slot", "checked_in")
    assert appt["slot_time"] == _at(day, 9, 0)
    assert str(appt["booked_by_user_id"]) == user["sub"]
    visit = _run(_fetch(tenant, "SELECT appointment_id, status FROM visits WHERE id = :v", v=token.visit_id))[0]
    assert visit == {"appointment_id": appt["id"], "status": "WAITING_FOR_NURSE"}
    history = _run(_fetch(tenant, "SELECT from_status, to_status, actor_user_id FROM appointment_status_history"
                                  " WHERE appointment_id = :a", a=appt["id"]))
    assert history == [{"from_status": None, "to_status": "checked_in", "actor_user_id": uuid.UUID(user["sub"])}]
    events = _run(_fetch(tenant, "SELECT event_type, payload FROM outbox_events WHERE aggregate_id = :a",
                         a=appt["id"]))
    assert sorted(e["event_type"] for e in events) == ["appointment.booked", "appointment.checked_in"]
    booked = next(e["payload"] for e in events if e["event_type"] == "appointment.booked")
    assert (booked["walkin_outcome"], booked["slot_kind"]) == ("slot", "slot")


def test_token_with_an_appointment_or_without_a_doctor_creates_no_walkin(tenant, monkeypatch):
    day = _day()
    doctor = _doctor(tenant, day)
    monkeypatch.setattr(walkin_booking, "_utcnow", lambda: _at(day, 9, 10))
    payload = QueueTokenCreate(patient_id=_patient(tenant), queue_type="registration")
    token = _run(_with_session(tenant, lambda s: issue_token(payload, session=s, current_user=_user(tenant))))
    assert token.appointment_id is None
    assert _appointments(tenant, doctor) == []


def test_unknown_doctor_is_404(tenant, monkeypatch):
    with pytest.raises(HTTPException) as exc:
        _register_walkin(tenant, uuid.uuid4(), _at(_day(), 9, 10), monkeypatch)
    assert exc.value.status_code == 404


# ── overflow, refusal and override ────────────────────────────────────────────

def test_full_slots_use_overflow_then_refuse(tenant, monkeypatch):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "10:00"),), overflow=1)
    now = _at(day, 9, 10)
    assert [_walkin(tenant, doctor, now)[0] for _ in range(3)] == ["slot", "slot", "overflow"]
    overflow = _appointments(tenant, doctor)[-1]
    assert overflow["slot_kind"] == "overflow" and overflow["slot_time"] == now

    with pytest.raises(HTTPException) as exc:
        _register_walkin(tenant, doctor, now, monkeypatch)
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "walkin_session_full"
    assert "override" in exc.value.detail["message"].lower()
    assert len(_appointments(tenant, doctor)) == 3          # nothing written for the refused walk-in

    with pytest.raises(HTTPException):                      # a blank reason is not an override
        _register_walkin(tenant, doctor, now, monkeypatch, override_reason="   ")


def test_overflow_before_the_session_starts_is_placed_at_the_session_start(tenant):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "09:30"),), overflow=1)
    _walkin(tenant, doctor, _at(day, 8, 0))
    outcome, appt = _walkin(tenant, doctor, _at(day, 8, 0))
    assert outcome == "overflow" and appt.slot_time == _at(day, 9, 0)


def test_zero_overflow_refuses_once_slots_are_full(tenant):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "09:30"),))       # overflow_capacity defaults to 0
    _walkin(tenant, doctor, _at(day, 9, 5))
    with pytest.raises(WalkInRefused):
        _walkin(tenant, doctor, _at(day, 9, 5))


def test_receptionist_override_with_reason_is_recorded(tenant, monkeypatch):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "09:30"),))
    _walkin(tenant, doctor, _at(day, 9, 5))
    user = _user(tenant, "receptionist")
    token = _register_walkin(tenant, doctor, _at(day, 9, 5), monkeypatch,
                             override_reason="Doctor agreed to see the patient", user=user)
    appt = _appointments(tenant, doctor)[-1]
    assert token.appointment_id == appt["id"] and appt["slot_kind"] == "overflow"
    history = _run(_fetch(tenant, "SELECT reason FROM appointment_status_history WHERE appointment_id = :a",
                          a=appt["id"]))
    assert "Doctor agreed to see the patient" in history[0]["reason"]
    audit = _run(_fetch(tenant, "SELECT action, user_id, new_value FROM audit_logs WHERE resource_id = :a",
                        a=str(appt["id"])))
    assert len(audit) == 1 and audit[0]["action"] == "WALKIN_OVERRIDE"
    assert str(audit[0]["user_id"]) == user["sub"]
    assert audit[0]["new_value"]["reason"] == "Doctor agreed to see the patient"


def test_cancelled_walkins_free_their_place(tenant):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "09:30"),), overflow=1)
    _, slot_appt = _walkin(tenant, doctor, _at(day, 9, 5))
    _, overflow_appt = _walkin(tenant, doctor, _at(day, 9, 5))
    _run(_exec(tenant, "UPDATE appointments SET status = 'cancelled' WHERE id IN (:a, :b)",
               a=slot_appt.id, b=overflow_appt.id))
    assert [_walkin(tenant, doctor, _at(day, 9, 5))[0] for _ in range(2)] == ["slot", "overflow"]


# ── no session left today ─────────────────────────────────────────────────────

def test_after_the_last_session_the_walkin_is_registered_unscheduled(tenant, monkeypatch):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "10:00"),))
    now = _at(day, 13, 0)
    token = _register_walkin(tenant, doctor, now, monkeypatch)
    [appt] = _appointments(tenant, doctor)
    assert token.appointment_id == appt["id"]
    assert (appt["slot_kind"], appt["slot_time"], appt["status"]) == ("overflow", now, "checked_in")
    default = _run(_fetch(tenant, "SELECT id FROM facilities WHERE is_default"))[0]["id"]
    assert appt["facility_id"] == default
    assert _walkin(tenant, doctor, now)[0] == "unscheduled"                # no capacity limit


def test_doctor_without_any_schedule_today_is_registered_unscheduled(tenant):
    day = _day()
    doctor = _doctor(tenant, day + timedelta(days=1))                    # schedule on another weekday
    assert _walkin(tenant, doctor, _at(day, 9, 10))[0] == "unscheduled"


def test_session_blocked_by_an_exception_is_skipped(tenant):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "10:00"), ("16:00", "17:00")))
    _run(_exec(tenant, "INSERT INTO doctor_schedule_exceptions (id, doctor_id, exception_type, start_datetime,"
                       " end_datetime, is_active) VALUES (:i, :d, 'block', :s, :e, true)",
               i=uuid.uuid4(), d=doctor, s=_at(day, 9, 0), e=_at(day, 10, 0)))
    assert _walkin(tenant, doctor, _at(day, 9, 10))[1].slot_time == _at(day, 16, 0)


# ── online availability ───────────────────────────────────────────────────────

def test_online_availability_excludes_walkin_slots_and_ignores_overflow(tenant):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "10:00"),), overflow=1)
    _walkin(tenant, doctor, _at(day, 9, 0))                 # takes 09:00
    # An overflow walk-in placed exactly on a slot boundary must not use that slot.
    _walkin(tenant, doctor, _at(day, 9, 0))                 # takes 09:30
    _run(_exec(tenant, "UPDATE appointments SET status = 'cancelled' WHERE doctor_id = :d AND slot_time = :t",
               d=doctor, t=_at(day, 9, 30)))
    _walkin(tenant, doctor, _at(day, 9, 0))                 # takes 09:30 again
    _, overflow = _walkin(tenant, doctor, _at(day, 9, 30))
    assert overflow.slot_kind == "overflow" and overflow.slot_time == _at(day, 9, 30)
    _run(_exec(tenant, "UPDATE appointments SET status = 'cancelled' WHERE doctor_id = :d AND slot_kind = 'slot'"
                       " AND slot_time = :t", d=doctor, t=_at(day, 9, 30)))

    _, slots = _run(_with_session(tenant, lambda s: available_slots(s, doctor, day, tenant_schema=tenant)))
    by_time = {slot.slot_time: slot for slot in slots}
    assert not by_time[_at(day, 9, 0)].is_available and by_time[_at(day, 9, 0)].booked_count == 1
    assert by_time[_at(day, 9, 30)].is_available and by_time[_at(day, 9, 30)].booked_count == 0

    patient_id = _patient(tenant)
    booked = _run(_with_session(tenant, lambda s: book_appointment(
        AppointmentCreate(patient_id=patient_id, doctor_id=doctor, slot_time=_at(day, 9, 30), type="phone"),
        session=s, current_user=_user(tenant))))
    assert booked.slot_time == _at(day, 9, 30)


# ── concurrency (PostgreSQL) ──────────────────────────────────────────────────

def test_concurrent_walkins_never_exceed_slot_plus_overflow_capacity(tenant):
    day = _day()
    doctor = _doctor(tenant, day, sessions=(("09:00", "10:00"),), overflow=2)   # 2 slots + 2 overflow
    now = _at(day, 9, 10)
    patients = [_patient(tenant) for _ in range(10)]

    async def one(patient_id):
        engine = _engine(tenant)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)() as s:
                patient = await s.get(Patient, patient_id)
                try:
                    booking = await book_walkin(s, patient=patient, doctor_id=doctor, department_id=None,
                                                current_user=_user(tenant), now=now)
                except WalkInRefused:
                    return "refused"
                await asyncio.sleep(0.05)                   # widen the race window
                await s.commit()
                return booking.outcome
        finally:
            await engine.dispose()

    async def all_at_once():
        return await asyncio.gather(*(one(p) for p in patients))

    outcomes = _run(all_at_once())
    assert sorted(outcomes) == sorted(["slot", "slot", "overflow", "overflow"] + ["refused"] * 6)
    rows = _appointments(tenant, doctor)
    assert sorted((r["slot_kind"], r["slot_time"]) for r in rows) == sorted([
        ("slot", _at(day, 9, 0)), ("slot", _at(day, 9, 30)), ("overflow", now), ("overflow", now)])
