"""
A-10 — Appointment lifecycle completion.

Acceptance criteria:
  * each terminal state (completed, cancelled, no_show) reachable and tested;
  * illegal transitions refused.

Scope: no-show endpoint; worker job marks past-day unattended appointments ``no_show``;
consultation completion marks the linked appointment ``completed``; reschedule and cancel
send templates; every transition writes status history and an outbox event.
"""
import uuid
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1.appointments import (
    book_appointment, cancel_appointment, no_show_appointment, reschedule_appointment,
)
from app.schemas.appointment import AppointmentCancel, AppointmentCreate, AppointmentNoShow, AppointmentReschedule
from app.services.appointment_lifecycle import AppointmentNoShowJob
from app.services.appointment_status import AppointmentTransitionError, can_transition, set_status
from app.services.consultation_completion import complete_consultation
from app.worker.jobs import default_jobs
from tests.test_facilities_a06 import _IST, _engine, _exec, _fetch, _run
from tests.test_walkins_a09 import _at, _day, _doctor, _patient, _user, _with_session, tenant  # noqa: F401


# ── transition rules (unit) ───────────────────────────────────────────────────

class _Session:
    def __init__(self):
        self.added = []

    def add(self, obj):
        self.added.append(obj)


ALLOWED = {
    ("held", "scheduled"), ("held", "confirmed"), ("held", "cancelled"),
    ("scheduled", "confirmed"), ("scheduled", "checked_in"), ("scheduled", "cancelled"), ("scheduled", "no_show"),
    ("confirmed", "scheduled"), ("confirmed", "checked_in"), ("confirmed", "cancelled"), ("confirmed", "no_show"),
    ("checked_in", "completed"), ("checked_in", "cancelled"),
}
STATUSES = ("held", "scheduled", "confirmed", "checked_in", "completed", "cancelled", "no_show")


@pytest.mark.parametrize("from_status", STATUSES)
@pytest.mark.parametrize("to_status", STATUSES)
def test_transition_rules(from_status, to_status):
    appt = SimpleNamespace(id=uuid.uuid4(), status=from_status)
    session = _Session()
    if from_status == to_status:
        assert set_status(session, appt, to_status, None) is None and session.added == []
    elif (from_status, to_status) in ALLOWED:
        assert can_transition(from_status, to_status)
        set_status(session, appt, to_status, None)
        assert appt.status == to_status and len(session.added) == 1
    else:
        assert not can_transition(from_status, to_status)
        with pytest.raises(AppointmentTransitionError):
            set_status(session, appt, to_status, None)
        assert appt.status == from_status and session.added == []


@pytest.mark.parametrize("status", ["confirmed", "completed", "cancelled", "no_show"])
def test_new_appointments_cannot_start_in_a_later_status(status):
    with pytest.raises(AppointmentTransitionError):
        set_status(_Session(), SimpleNamespace(id=uuid.uuid4(), status=None), status, None, initial=True)


# ── helpers ───────────────────────────────────────────────────────────────────

def _appointment(schema, doctor_id, slot_time, status="scheduled", appt_type="opd", channel="phone"):
    appt_id, patient_id = uuid.uuid4(), _patient(schema)
    _run(_exec(schema, "INSERT INTO appointments (id, patient_id, uhid, doctor_id, slot_time, status, type, channel,"
                       " appt_type, slot_kind, facility_id) VALUES (:a, :p, (SELECT uhid FROM patients WHERE id = :p),"
                       " :d, :s, :st, 'phone', :ch, :t, 'slot', (SELECT id FROM facilities WHERE is_default))",
               a=appt_id, p=patient_id, d=doctor_id, s=slot_time, st=status, ch=channel, t=appt_type))
    return appt_id


def _status(schema, appt_id):
    return _run(_fetch(schema, "SELECT status FROM appointments WHERE id = :a", a=appt_id))[0]["status"]


def _history(schema, appt_id):
    return _run(_fetch(schema, "SELECT from_status, to_status, actor_user_id, reason FROM appointment_status_history"
                               " WHERE appointment_id = :a ORDER BY changed_at, to_status", a=appt_id))


def _events(schema, appt_id):
    return sorted(r["event_type"] for r in _run(_fetch(
        schema, "SELECT event_type FROM outbox_events WHERE aggregate_id = :a", a=appt_id)))


def _notifications(schema, appt_id):
    return sorted(r["template_key"] for r in _run(_fetch(
        schema, "SELECT template_key FROM notifications WHERE appointment_id = :a", a=appt_id)))


def _call(schema, fn, *args, **kwargs):
    return _run(_with_session(schema, lambda s: fn(*args, session=s, **kwargs)))


def _yesterday_at(hh, mm=0):
    day = datetime.now(_IST).date() - timedelta(days=1)
    return datetime.combine(day, time(hh, mm), tzinfo=_IST).astimezone(timezone.utc)


# ── no-show endpoint ──────────────────────────────────────────────────────────

def test_no_show_endpoint_marks_a_past_appointment(tenant):
    doctor = _doctor(tenant, _day())
    appt = _appointment(tenant, doctor, datetime.now(timezone.utc) - timedelta(hours=1))
    user = _user(tenant)
    result = _call(tenant, no_show_appointment, appt, AppointmentNoShow(reason="did not come"), current_user=user)
    assert result.status == "no_show"
    assert _history(tenant, appt) == [{"from_status": "scheduled", "to_status": "no_show",
                                       "actor_user_id": uuid.UUID(user["sub"]), "reason": "did not come"}]
    assert _events(tenant, appt) == ["appointment.no_show"]
    assert _notifications(tenant, appt) == []


def test_no_show_is_refused_before_the_slot_and_after_check_in(tenant):
    doctor = _doctor(tenant, _day())
    future = _appointment(tenant, doctor, datetime.now(timezone.utc) + timedelta(hours=2))
    checked_in = _appointment(tenant, doctor, datetime.now(timezone.utc) - timedelta(hours=1), status="checked_in")
    for appt in (future, checked_in):
        with pytest.raises(HTTPException) as exc:
            _call(tenant, no_show_appointment, appt, None, current_user=_user(tenant))
        assert exc.value.status_code == 400
    assert (_status(tenant, future), _status(tenant, checked_in)) == ("scheduled", "checked_in")
    with pytest.raises(HTTPException) as exc:
        _call(tenant, no_show_appointment, uuid.uuid4(), None, current_user=_user(tenant))
    assert exc.value.status_code == 404


def test_terminal_states_refuse_reschedule_cancel_and_no_show(tenant):
    day = _day()
    doctor = _doctor(tenant, day)
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    for status in ("no_show", "cancelled", "completed"):
        appt = _appointment(tenant, doctor, past, status=status)
        for fn, args in ((reschedule_appointment, (AppointmentReschedule(slot_time=_at(day, 9, 30)),)),
                         (cancel_appointment, (None,)), (no_show_appointment, (None,))):
            with pytest.raises(HTTPException) as exc:
                _call(tenant, fn, appt, *args, current_user=_user(tenant))
            assert exc.value.status_code == 400, (status, fn.__name__)
        assert _status(tenant, appt) == status and _history(tenant, appt) == []


# ── worker job: past-day unattended → no_show ─────────────────────────────────

def _job(schema, now=None):
    async def go():
        engine = _engine(schema)
        try:
            job = AppointmentNoShowJob(session_factory=async_sessionmaker(engine, expire_on_commit=False))
            return await job.run(schema, now=now)
        finally:
            await engine.dispose()
    return _run(go())


def test_worker_marks_past_day_unattended_appointments_no_show(tenant):
    doctor = _doctor(tenant, _day())
    today_start = datetime.combine(datetime.now(_IST).date(), time(0, 1), tzinfo=_IST).astimezone(timezone.utc)
    ids = {
        "scheduled": _appointment(tenant, doctor, _yesterday_at(10)),
        "confirmed": _appointment(tenant, doctor, _yesterday_at(11), status="confirmed"),
        "checked_in": _appointment(tenant, doctor, _yesterday_at(10), status="checked_in"),
        "cancelled": _appointment(tenant, doctor, _yesterday_at(10), status="cancelled"),
        "held": _appointment(tenant, doctor, _yesterday_at(10), status="held"),
        "today": _appointment(tenant, doctor, today_start),
        "with_visit": _appointment(tenant, doctor, _yesterday_at(12)),
    }
    _run(_exec(tenant, "INSERT INTO visits (id, facility_id, patient_id, uhid, doctor_id, appointment_id, status)"
                       " SELECT :v, facility_id, patient_id, uhid, doctor_id, id, 'WAITING_FOR_NURSE' FROM appointments"
                       " WHERE id = :a", v=uuid.uuid4(), a=ids["with_visit"]))

    assert _job(tenant) >= 2
    statuses = {key: _status(tenant, appt) for key, appt in ids.items()}
    assert statuses == {"scheduled": "no_show", "confirmed": "no_show", "checked_in": "checked_in",
                        "cancelled": "cancelled", "held": "held", "today": "scheduled", "with_visit": "scheduled"}
    for key in ("scheduled", "confirmed"):
        [row] = _history(tenant, ids[key])
        assert (row["from_status"], row["to_status"], row["actor_user_id"]) == (key, "no_show", None)
        assert row["reason"]
        assert _events(tenant, ids[key]) == ["appointment.no_show"]
    assert _job(tenant) == 0                                  # idempotent


def test_worker_uses_the_tenant_local_day(tenant):
    doctor = _doctor(tenant, _day())
    # 23:30 local yesterday is still "yesterday" at 00:15 local today, though both are the same UTC day.
    late = _yesterday_at(23, 30)
    appt = _appointment(tenant, doctor, late)
    now = datetime.combine(datetime.now(_IST).date(), time(0, 15), tzinfo=_IST).astimezone(timezone.utc)
    _job(tenant, now=now)
    assert _status(tenant, appt) == "no_show"
    early = _appointment(tenant, doctor, now - timedelta(minutes=10))     # 00:05 today local
    _job(tenant, now=now)
    assert _status(tenant, early) == "scheduled"


def test_no_show_job_is_registered_per_tenant():
    job = next(j for j in default_jobs() if j.name == "appointment_no_show")
    assert job.per_tenant and job.interval_seconds > 0


# ── consultation completion → completed ───────────────────────────────────────

def _visit_in_consultation(schema, appt_id):
    visit_id = uuid.uuid4()
    _run(_exec(schema, "INSERT INTO visits (id, facility_id, patient_id, uhid, doctor_id, appointment_id, status)"
                       " SELECT :v, facility_id, patient_id, uhid, doctor_id, id, 'IN_CONSULTATION' FROM appointments"
                       " WHERE id = :a", v=visit_id, a=appt_id))
    _run(_exec(schema, "INSERT INTO consultations (id, visit_id, uhid, status) SELECT :c, id, uhid, 'completed'"
                       " FROM visits WHERE id = :v", c=uuid.uuid4(), v=visit_id))
    return visit_id


def _complete(schema, visit_id):
    facility = _run(_fetch(schema, "SELECT id FROM facilities WHERE is_default"))[0]["id"]
    tenant_id = _run(_fetch(schema, "SELECT id FROM public.tenants WHERE schema_name = :s", s=schema))[0]["id"]
    user = {**_user(schema, "hospital_admin"), "facility_id": str(facility), "tenant_id": str(tenant_id)}

    async def go(s):
        await complete_consultation(s, visit_id, user)
        await s.commit()
    _run(_with_session(schema, go))
    return user


def test_consultation_completion_marks_the_appointment_completed(tenant):
    doctor = _doctor(tenant, _day())
    appt = _appointment(tenant, doctor, datetime.now(timezone.utc) - timedelta(minutes=30), status="checked_in")
    user = _complete(tenant, _visit_in_consultation(tenant, appt))
    assert _status(tenant, appt) == "completed"
    assert _history(tenant, appt) == [{"from_status": "checked_in", "to_status": "completed",
                                       "actor_user_id": uuid.UUID(user["sub"]), "reason": None}]
    assert _events(tenant, appt) == ["appointment.completed"]


def test_completion_of_a_visit_opened_without_check_in_records_both_steps(tenant):
    doctor = _doctor(tenant, _day())
    appt = _appointment(tenant, doctor, datetime.now(timezone.utc) - timedelta(minutes=30))
    _complete(tenant, _visit_in_consultation(tenant, appt))
    assert _status(tenant, appt) == "completed"
    assert [(h["from_status"], h["to_status"]) for h in _history(tenant, appt)] == [
        ("scheduled", "checked_in"), ("checked_in", "completed")]
    assert _events(tenant, appt) == ["appointment.checked_in", "appointment.completed"]


def test_completion_leaves_a_cancelled_appointment_alone(tenant):
    doctor = _doctor(tenant, _day())
    appt = _appointment(tenant, doctor, datetime.now(timezone.utc) - timedelta(minutes=30), status="cancelled")
    visit = _visit_in_consultation(tenant, appt)
    _complete(tenant, visit)                                   # the clinical completion is not blocked
    assert _status(tenant, appt) == "cancelled"
    assert _run(_fetch(tenant, "SELECT status FROM visits WHERE id = :v", v=visit))[0]["status"] == "CLOSED"


# ── reschedule and cancel send templates ──────────────────────────────────────

def test_reschedule_and_cancel_send_templates(tenant):
    day = _day()
    doctor = _doctor(tenant, day)
    patient = _patient(tenant)
    booked = _call(tenant, book_appointment, AppointmentCreate(
        patient_id=patient, doctor_id=doctor, slot_time=_at(day, 9, 0), type="phone"), current_user=_user(tenant))
    _call(tenant, reschedule_appointment, booked.id, AppointmentReschedule(slot_time=_at(day, 9, 30)),
          current_user=_user(tenant))
    _call(tenant, cancel_appointment, booked.id, AppointmentCancel(reason="patient request"),
          current_user=_user(tenant))
    assert _notifications(tenant, booked.id) == ["appt_cancelled", "appt_confirmed", "appt_rescheduled"]
    variables = {r["template_key"]: r["variables"] for r in _run(_fetch(
        tenant, "SELECT template_key, variables FROM notifications WHERE appointment_id = :a", a=booked.id))}
    assert variables["appt_rescheduled"]["appointment_time"] == _at(day, 9, 30).astimezone(_IST).strftime("%I:%M %p")
    assert set(variables["appt_cancelled"]) == {"patient_name", "hospital_name", "appointment_date",
                                                "appointment_time", "doctor_name"}
    assert "patient request" not in str(variables["appt_cancelled"])     # free text never goes to the patient
    assert _events(tenant, booked.id) == ["appointment.booked", "appointment.cancelled", "appointment.rescheduled"]
    assert [h["to_status"] for h in _history(tenant, booked.id)] == ["scheduled", "cancelled"]


def test_cancelling_a_walkin_sends_no_message(tenant):
    doctor = _doctor(tenant, _day())
    appt = _appointment(tenant, doctor, datetime.now(timezone.utc), status="checked_in", appt_type="walkin",
                        channel="desk")
    _call(tenant, cancel_appointment, appt, None, current_user=_user(tenant))
    assert _status(tenant, appt) == "cancelled"
    assert _notifications(tenant, appt) == []
    assert _events(tenant, appt) == ["appointment.cancelled"]
