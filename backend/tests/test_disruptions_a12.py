"""
A-12 — Doctor disruption handling.

Acceptance criteria: tests for each type, throttle, reply handling, undo; checked-in patients not messaged.

Decisions (2 Dec): "other doctor" reply → flagged for staff (one-click alternatives + move); "reschedule" reply →
same doctor's next free slot after the disruption within 7 days, else flagged; block/leave without a reply → stays
scheduled and flagged, never auto no-show (and no reminders); delay → checked-in patients get the new expected time
but no message; undo → `doctor_available` to patients who were told and not since moved/cancelled; Twilio replies
matched on the replied-to message id; receptionists and hospital admins manage disruptions, a doctor sees their own.
"""
import uuid
from datetime import datetime, time, timedelta, timezone

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1 import disruptions as api
from app.schemas.disruption import BulkAction, DisruptionCreate, MoveAppointment
from app.services.appointment_lifecycle import AppointmentNoShowJob
from app.services.appointment_reminders import AppointmentReminderJob
from app.services.disruptions import DisruptionReplyHandler
from app.services.doctor_availability_service import available_slots
from app.services.notification_webhooks import apply_msg91_reports, apply_twilio_reply
from app.worker.outbox_consumer import OutboxMessage
from tests.test_appointment_lifecycle_a10 import _appointment, _history, _status
from tests.test_facilities_a06 import _IST, _alembic, _columns, _drop, _engine, _exec, _fetch, _register, _run
from tests.test_walkins_a09 import _at, _day, _doctor, _user, _with_session, tenant  # noqa: F401


def _call(schema, fn, *args, **kwargs):
    return _run(_with_session(schema, lambda s: fn(*args, session=s, **kwargs)))


def _staff(schema, role="receptionist"):
    return _user(schema, role)


def _create(schema, user=None, **fields):
    return _call(schema, api.create_disruption, DisruptionCreate(**fields), current_user=user or _staff(schema))


def _notes(schema, appt_id, key=None):
    rows = _run(_fetch(schema, "SELECT template_key, variables FROM notifications WHERE appointment_id = :a"
                               " ORDER BY created_at", a=appt_id))
    return [r for r in rows if key is None or r["template_key"] == key]


def _appt_row(schema, appt_id):
    return _run(_fetch(schema, "SELECT status, slot_time, expected_time, disruption_id, disruption_reply, doctor_id"
                               " FROM appointments WHERE id = :a", a=appt_id))[0]


def _setup(schema, day, *, sessions=(("09:00", "12:00"),), capacity=1):
    doctor = _doctor(schema, day, sessions=sessions, capacity=capacity)
    return doctor


# ── migration ─────────────────────────────────────────────────────────────────

def test_migration_adds_disruptions_and_is_reversible():
    schema = f"a12m_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        _alembic(schema, "upgrade", "head")
        assert {"id", "doctor_id", "facility_id", "disruption_type", "start_at", "end_at", "delay_minutes",
                "reason_internal", "created_by", "cancelled_at", "schedule_exception_id"} <= _run(
            _columns(schema, "schedule_disruptions"))
        assert {"disruption_reply", "disruption_notified_at", "delay_notified_at", "delay_notified_expected_time"} <= \
            _run(_columns(schema, "appointments"))
        fks = _run(_fetch(schema, "SELECT conname FROM pg_constraint WHERE conrelid = 'appointments'::regclass"
                                  " AND contype = 'f' AND conname = 'fk_appointments_disruption'"))
        assert len(fks) == 1
        _alembic(schema, "downgrade", "0105")
        assert not _run(_columns(schema, "schedule_disruptions"))
        assert "disruption_reply" not in _run(_columns(schema, "appointments"))
        _alembic(schema, "upgrade", "head")
    finally:
        _run(_drop(schema))


# ── validation and roles ──────────────────────────────────────────────────────

def test_disruption_validation():
    doctor = uuid.uuid4()
    start = datetime(2027, 1, 4, 4, 0, tzinfo=timezone.utc)
    ok = DisruptionCreate(doctor_id=doctor, disruption_type="delay", start_at=start, end_at=start + timedelta(hours=2),
                          delay_minutes=30)
    assert ok.delay_minutes == 30
    for bad in (
        dict(disruption_type="delay", start_at=start, end_at=start + timedelta(hours=1)),                 # no minutes
        dict(disruption_type="delay", start_at=start, end_at=start + timedelta(hours=1), delay_minutes=0),
        dict(disruption_type="block", start_at=start, end_at=start, delay_minutes=None),                  # empty
        dict(disruption_type="block", start_at=start, end_at=start + timedelta(hours=1), delay_minutes=10),
        dict(disruption_type="holiday", start_at=start, end_at=start + timedelta(hours=1)),
    ):
        with pytest.raises(ValidationError):
            DisruptionCreate(doctor_id=doctor, **bad)


def test_only_front_desk_and_admins_manage_disruptions():
    route = next(r for r in api.router.routes if getattr(r, "path", "") == "" and "POST" in r.methods)
    [check] = [d.call for d in route.dependant.dependencies if d.name == "current_user"]
    for role in ("receptionist", "hospital_admin"):
        assert _run(check(current_user={"role": role}))["role"] == role
    for role in ("doctor", "nurse", "pharmacist"):
        with pytest.raises(HTTPException):
            _run(check(current_user={"role": role}))


def test_a_doctor_sees_only_their_own_disruptions(tenant):
    day = _day()
    own, other = _setup(tenant, day), _setup(tenant, day)
    doctor_user = uuid.uuid4()
    _run(_exec(tenant, "UPDATE doctors SET user_id = :u WHERE id = :d", u=doctor_user, d=own))
    for doctor in (own, other):
        _create(tenant, doctor_id=doctor, disruption_type="block", start_at=_at(day, 11), end_at=_at(day, 12))
    me = {"sub": str(doctor_user), "role": "doctor", "tenant_schema": tenant}
    listed = _call(tenant, api.list_disruptions, doctor_id=None, active_only=True, current_user=me)
    assert {d.doctor_id for d in listed} == {own}
    with pytest.raises(HTTPException) as exc:
        _call(tenant, api.list_disruptions, doctor_id=other, active_only=True, current_user=me)
    assert exc.value.status_code == 403


# ── preview ───────────────────────────────────────────────────────────────────

def test_preview_splits_checked_in_and_not_arrived(tenant):
    day = _day()
    doctor = _setup(tenant, day)
    waiting = _appointment(tenant, doctor, _at(day, 9, 30))
    arrived = _appointment(tenant, doctor, _at(day, 10), status="checked_in")
    _appointment(tenant, doctor, _at(day, 10, 30), status="cancelled")
    _appointment(tenant, doctor, _at(day, 11, 30))                              # outside the window
    preview = _call(tenant, api.preview_disruption, DisruptionCreate(
        doctor_id=doctor, disruption_type="leave", start_at=_at(day, 9), end_at=_at(day, 11)),
        current_user=_staff(tenant))
    assert [a.appointment_id for a in preview.not_arrived] == [waiting]
    assert [a.appointment_id for a in preview.checked_in] == [arrived]
    assert preview.not_arrived[0].patient_name


# ── delay ─────────────────────────────────────────────────────────────────────

def test_delay_moves_expected_time_and_messages_only_patients_not_arrived(tenant):
    day = _day()
    doctor = _setup(tenant, day)
    waiting = _appointment(tenant, doctor, _at(day, 10))
    arrived = _appointment(tenant, doctor, _at(day, 10, 30), status="checked_in")
    later = _appointment(tenant, doctor, _at(day, 11, 30))                      # after the delay window
    d = _create(tenant, doctor_id=doctor, disruption_type="delay", start_at=_at(day, 9), end_at=_at(day, 11),
                delay_minutes=40, reason_internal="surgery overran")
    assert d.disruption_type == "delay" and d.schedule_exception_id is None
    for appt, slot in ((waiting, _at(day, 10)), (arrived, _at(day, 10, 30))):
        row = _appt_row(tenant, appt)
        assert row["expected_time"] == slot + timedelta(minutes=40) and row["disruption_id"] == d.id
    assert _appt_row(tenant, later)["expected_time"] is None
    [message] = _notes(tenant, waiting, "doctor_delayed")
    assert message["variables"]["expected_time"] == (_at(day, 10, 40)).astimezone(_IST).strftime("%I:%M %p")
    assert "surgery" not in str(message["variables"])                          # the internal reason stays internal
    assert _notes(tenant, arrived) == []                                        # checked in: no message
    audit = _run(_fetch(tenant, "SELECT action FROM audit_logs WHERE resource_id = :r", r=str(d.id)))
    assert [a["action"] for a in audit] == ["DISRUPTION_CREATED"]


def test_delay_messages_are_throttled(tenant):
    day = _day()
    doctor = _setup(tenant, day)
    appt = _appointment(tenant, doctor, _at(day, 10))

    def delay(minutes):
        return _create(tenant, doctor_id=doctor, disruption_type="delay", start_at=_at(day, 9), end_at=_at(day, 12),
                       delay_minutes=minutes)

    delay(20)
    delay(30)                                                  # +10 min within 30 min → no new message
    assert len(_notes(tenant, appt, "doctor_delayed")) == 1
    assert _appt_row(tenant, appt)["expected_time"] == _at(day, 10, 30)       # but the time is updated
    delay(45)                                                  # moved ≥ 15 min since the last message → message
    assert len(_notes(tenant, appt, "doctor_delayed")) == 2
    delay(50)                                                  # +5 min → throttled
    assert len(_notes(tenant, appt, "doctor_delayed")) == 2
    _run(_exec(tenant, "UPDATE appointments SET delay_notified_at = now() - interval '31 minutes' WHERE id = :a",
               a=appt))
    delay(55)                                                  # 30 min passed → message
    assert len(_notes(tenant, appt, "doctor_delayed")) == 3


# ── block / leave ─────────────────────────────────────────────────────────────

def test_block_and_leave_block_the_schedule_and_offer_choices(tenant):
    for kind in ("block", "leave"):
        day = _day(20 if kind == "block" else 21)
        doctor = _setup(tenant, day)
        waiting = _appointment(tenant, doctor, _at(day, 10))
        arrived = _appointment(tenant, doctor, _at(day, 10, 30), status="checked_in")
        d = _create(tenant, doctor_id=doctor, disruption_type=kind, start_at=_at(day, 9, 30), end_at=_at(day, 11))
        exception = _run(_fetch(tenant, "SELECT exception_type, is_active, start_datetime, end_datetime"
                                        " FROM doctor_schedule_exceptions WHERE id = :e", e=d.schedule_exception_id))[0]
        assert exception == {"exception_type": kind, "is_active": True, "start_datetime": _at(day, 9, 30),
                             "end_datetime": _at(day, 11)}
        _, slots = _run(_with_session(tenant, lambda s: available_slots(s, doctor, day, tenant_schema=tenant)))
        assert not next(s for s in slots if s.slot_time == _at(day, 10, 30)).is_available
        assert _appt_row(tenant, waiting)["status"] == "scheduled"
        assert _appt_row(tenant, waiting)["disruption_id"] == d.id
        assert [n["template_key"] for n in _notes(tenant, waiting)] == ["doctor_unavailable"]
        assert _notes(tenant, arrived) == []                                    # checked in: staff handle it


def test_affected_appointments_are_not_reminded_or_marked_no_show(tenant):
    yesterday = datetime.now(_IST).date() - timedelta(days=1)
    doctor = _setup(tenant, _day())
    past = _appointment(tenant, doctor, datetime.combine(yesterday, time(10), tzinfo=_IST).astimezone(timezone.utc))
    _create(tenant, doctor_id=doctor, disruption_type="leave",
            start_at=datetime.combine(yesterday, time(9), tzinfo=_IST).astimezone(timezone.utc),
            end_at=datetime.combine(yesterday, time(12), tzinfo=_IST).astimezone(timezone.utc))

    async def no_show():
        engine = _engine(tenant)
        try:
            return await AppointmentNoShowJob(session_factory=async_sessionmaker(engine, expire_on_commit=False)).run(tenant)
        finally:
            await engine.dispose()
    _run(no_show())
    assert _status(tenant, past) == "scheduled"

    day = _day(25)
    doctor2 = _setup(tenant, day)
    tomorrow_appt = _appointment(tenant, doctor2, _at(day, 10))
    _run(_exec(tenant, "UPDATE appointments SET created_at = now() - interval '30 days' WHERE id = :a", a=tomorrow_appt))
    _create(tenant, doctor_id=doctor2, disruption_type="block", start_at=_at(day, 9), end_at=_at(day, 12))

    async def remind():
        engine = _engine(tenant)
        try:
            job = AppointmentReminderJob(session_factory=async_sessionmaker(engine, expire_on_commit=False))
            return await job.run(tenant, now=_at(day, 9) - timedelta(hours=14))     # 19:00 the day before
        finally:
            await engine.dispose()
    _run(remind())
    assert _notes(tenant, tomorrow_appt, "appt_reminder") == []


# ── replies ───────────────────────────────────────────────────────────────────

def _handle_reply(schema, appt_id, code, template_key="doctor_unavailable"):
    nid = _run(_fetch(schema, "SELECT id FROM notifications WHERE appointment_id = :a AND template_key = :k",
                      a=appt_id, k=template_key))[0]["id"]

    async def go():
        engine = _engine(schema)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as s:
                await apply_msg91_reports(s, [{"button": {"payload": f"hms:{nid}:{code}"}}])
                await s.commit()
            handler = DisruptionReplyHandler(session_factory=factory)
            await handler.handle(OutboxMessage(
                id=uuid.uuid4(), tenant_schema=schema, event_type="notification.reply_received",
                aggregate_type="notification", aggregate_id=nid, created_at=datetime.now(timezone.utc), attempts=1,
                payload={"notification_id": str(nid), "template_key": template_key, "appointment_id": str(appt_id),
                         "reply": code}))
        finally:
            await engine.dispose()
    _run(go())


def test_reschedule_reply_moves_to_the_next_free_slot_after_the_disruption(tenant):
    day = _day(26)
    doctor = _setup(tenant, day)                                            # 09:00–12:00, 30 min slots
    appt = _appointment(tenant, doctor, _at(day, 9, 30))
    _appointment(tenant, doctor, _at(day, 10, 30))                         # 10:30 already taken
    _create(tenant, doctor_id=doctor, disruption_type="block", start_at=_at(day, 9), end_at=_at(day, 10, 30))
    _run(_exec(tenant, "UPDATE appointments SET reminder_day_before_at = now() WHERE id = :a", a=appt))
    _handle_reply(tenant, appt, "reschedule")
    row = _appt_row(tenant, appt)
    assert (row["status"], row["slot_time"], row["disruption_reply"]) == ("scheduled", _at(day, 11), "reschedule")
    assert [n["template_key"] for n in _notes(tenant, appt)] == ["doctor_unavailable", "appt_rescheduled"]
    assert _run(_fetch(tenant, "SELECT reminder_day_before_at FROM appointments WHERE id = :a",
                       a=appt))[0]["reminder_day_before_at"] is None
    _handle_reply(tenant, appt, "cancel")                                   # second reply is ignored
    assert _appt_row(tenant, appt)["status"] == "scheduled"


def test_reschedule_reply_without_a_free_slot_is_flagged(tenant):
    day = _day(27)
    doctor = _doctor(tenant, day, sessions=(("09:00", "10:00"),))           # one session, only on this day
    appt = _appointment(tenant, doctor, _at(day, 9))
    _create(tenant, doctor_id=doctor, disruption_type="leave", start_at=_at(day, 9), end_at=_at(day, 10))
    _handle_reply(tenant, appt, "reschedule")
    row = _appt_row(tenant, appt)
    assert (row["slot_time"], row["disruption_reply"]) == (_at(day, 9), "reschedule_no_slot")


def test_other_doctor_and_cancel_replies(tenant):
    day = _day(28)
    doctor = _setup(tenant, day)
    wants_other = _appointment(tenant, doctor, _at(day, 9, 30))
    cancels = _appointment(tenant, doctor, _at(day, 10))
    _create(tenant, doctor_id=doctor, disruption_type="leave", start_at=_at(day, 9), end_at=_at(day, 12))
    _handle_reply(tenant, wants_other, "other_doctor")
    _handle_reply(tenant, cancels, "cancel")
    assert (_appt_row(tenant, wants_other)["status"], _appt_row(tenant, wants_other)["disruption_reply"]) == (
        "scheduled", "other_doctor")
    assert (_appt_row(tenant, cancels)["status"], _appt_row(tenant, cancels)["disruption_reply"]) == ("cancelled", "cancel")
    assert [n["template_key"] for n in _notes(tenant, cancels)] == ["doctor_unavailable", "appt_cancelled"]
    assert _history(tenant, cancels)[-1]["actor_user_id"] is None


def test_twilio_button_reply_is_matched_on_the_replied_to_message(tenant):
    day = _day(29)
    doctor = _setup(tenant, day)
    appt = _appointment(tenant, doctor, _at(day, 10))
    _create(tenant, doctor_id=doctor, disruption_type="block", start_at=_at(day, 9), end_at=_at(day, 11))
    nid = _notes(tenant, appt)[0] and _run(_fetch(tenant, "SELECT id FROM notifications WHERE appointment_id = :a",
                                                   a=appt))[0]["id"]
    _run(_exec(tenant, "UPDATE notifications SET provider_message_id = 'SMorig1' WHERE id = :n", n=nid))

    async def go(s):
        first = await apply_twilio_reply(s, "SMorig1", "other_doctor")
        bad_code = await apply_twilio_reply(s, "SMorig1", "Other Doctor!")
        unknown = await apply_twilio_reply(s, "SMnope", "cancel")
        await s.commit()
        return first, bad_code, unknown
    assert _run(_with_session(tenant, go)) == (True, False, False)
    row = _run(_fetch(tenant, "SELECT reply FROM notifications WHERE id = :n", n=nid))[0]
    assert row["reply"] == "other_doctor"
    events = _run(_fetch(tenant, "SELECT payload FROM outbox_events WHERE aggregate_id = :n"
                                 " AND event_type = 'notification.reply_received'", n=nid))
    assert events[0]["payload"]["reply"] == "other_doctor"


# ── staff actions ─────────────────────────────────────────────────────────────

def test_affected_list_bulk_actions_and_move_to_another_doctor(tenant):
    day = _day(30)
    dept = uuid.uuid4()
    _run(_exec(tenant, "INSERT INTO departments (id, name, is_active) VALUES (:i, :n, true)",
               i=dept, n=f"Dept {dept.hex[:6]}"))
    doctor = _setup(tenant, day)
    colleague = _setup(tenant, day)
    for d in (doctor, colleague):
        _run(_exec(tenant, "UPDATE doctors SET department_id = :p WHERE id = :d", p=dept, d=d))
    a1 = _appointment(tenant, doctor, _at(day, 9))
    a2 = _appointment(tenant, doctor, _at(day, 9, 30))
    a3 = _appointment(tenant, doctor, _at(day, 10))
    done = _appointment(tenant, doctor, _at(day, 10, 30), status="checked_in")
    d = _create(tenant, doctor_id=doctor, disruption_type="leave", start_at=_at(day, 9), end_at=_at(day, 11))

    affected = _call(tenant, api.disruption_appointments, d.id, current_user=_staff(tenant))
    assert {a.appointment_id for a in affected} == {a1, a2, a3, done}
    assert {a.appointment_id: a.checked_in for a in affected}[done] is True

    result = _call(tenant, api.bulk_action, d.id, BulkAction(action="cancel", appointment_ids=[a1, done]),
                   current_user=_staff(tenant))
    assert result.done == [a1] and [f.appointment_id for f in result.failed] == [done]
    assert _status(tenant, a1) == "cancelled" and _status(tenant, done) == "checked_in"
    result = _call(tenant, api.bulk_action, d.id, BulkAction(action="reschedule", appointment_ids=[a2]),
                   current_user=_staff(tenant))
    assert result.done == [a2] and _appt_row(tenant, a2)["slot_time"] == _at(day, 11)

    options = _call(tenant, api.alternatives, a3, current_user=_staff(tenant))
    assert [o.doctor_id for o in options] == [colleague]
    moved = _call(tenant, api.move_appointment, a3, MoveAppointment(doctor_id=colleague, slot_time=options[0].slot_time),
                  current_user=_staff(tenant))
    assert moved.doctor_id == colleague and moved.slot_time == options[0].slot_time
    assert _notes(tenant, a3, "appt_rescheduled")
    with pytest.raises(HTTPException) as exc:                      # that slot is now full (capacity 1)
        _call(tenant, api.move_appointment, a2, MoveAppointment(doctor_id=colleague, slot_time=options[0].slot_time),
              current_user=_staff(tenant))
    assert exc.value.status_code == 409


# ── undo ──────────────────────────────────────────────────────────────────────

def test_undo_block_tells_only_patients_still_waiting(tenant):
    day = _day(31)
    doctor = _setup(tenant, day)
    waiting = _appointment(tenant, doctor, _at(day, 9))
    rescheduled = _appointment(tenant, doctor, _at(day, 9, 30))
    cancelled = _appointment(tenant, doctor, _at(day, 10))
    d = _create(tenant, doctor_id=doctor, disruption_type="block", start_at=_at(day, 9), end_at=_at(day, 10, 30))
    _handle_reply(tenant, rescheduled, "reschedule")
    _handle_reply(tenant, cancelled, "cancel")
    undone = _call(tenant, api.undo_disruption, d.id, current_user=_staff(tenant))
    assert undone.cancelled_at is not None
    assert _run(_fetch(tenant, "SELECT is_active FROM doctor_schedule_exceptions WHERE id = :e",
                       e=d.schedule_exception_id))[0]["is_active"] is False
    assert [n["template_key"] for n in _notes(tenant, waiting)] == ["doctor_unavailable", "doctor_available"]
    assert "doctor_available" not in [n["template_key"] for n in _notes(tenant, rescheduled)]
    assert "doctor_available" not in [n["template_key"] for n in _notes(tenant, cancelled)]
    assert _appt_row(tenant, waiting)["disruption_id"] is None
    with pytest.raises(HTTPException) as exc:
        _call(tenant, api.undo_disruption, d.id, current_user=_staff(tenant))
    assert exc.value.status_code == 409


def test_undo_delay_restores_the_time(tenant):
    day = _day(32)
    doctor = _setup(tenant, day)
    waiting = _appointment(tenant, doctor, _at(day, 10))
    arrived = _appointment(tenant, doctor, _at(day, 10, 30), status="checked_in")
    d = _create(tenant, doctor_id=doctor, disruption_type="delay", start_at=_at(day, 9), end_at=_at(day, 12),
                delay_minutes=30)
    _call(tenant, api.undo_disruption, d.id, current_user=_staff(tenant))
    assert _appt_row(tenant, waiting)["expected_time"] is None and _appt_row(tenant, arrived)["expected_time"] is None
    assert [n["template_key"] for n in _notes(tenant, waiting)] == ["doctor_delayed", "doctor_available"]
    assert _notes(tenant, arrived) == []
