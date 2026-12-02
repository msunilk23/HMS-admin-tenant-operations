"""
A-10a — Follow-ups before A-11 (backend items 1–5 and 9).

1. Login facility falls back to the default facility.
2. ``POST /api/v1/queue`` with an ``appointment_id`` checks the appointment and marks it checked in.
3. Notifications still ``queued`` whose ``notification.requested`` event is ``dead`` become ``failed``.
4. The MSG91 webhook is rate limited per client IP.
5. (test hygiene — covered in ``test_pf1_migration_contract``)
9. A hospital admin can undo a wrong no-show on the slot's day, with a reason.
"""
import uuid
from datetime import datetime, time, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1 import integrations
from app.api.v1.appointments import revert_no_show
from app.api.v1.auth import _load_login_facility
from app.api.v1.queue import issue_token
from app.models.tenant.patient import Patient
from app.schemas.appointment import AppointmentNoShowRevert
from app.schemas.queue import QueueTokenCreate
from app.services.notification_delivery import NotificationDelivery
from app.services.notifications import send_notification
from tests.test_appointment_lifecycle_a10 import _appointment, _events, _history, _status, _yesterday_at
from tests.test_facilities_a06 import _IST, _engine, _exec, _fetch, _run
from tests.test_walkins_a09 import _day, _doctor, _patient, _user, _with_session, tenant  # noqa: F401


def _default_facility(schema):
    return _run(_fetch(schema, "SELECT id FROM facilities WHERE is_default"))[0]["id"]


def _tenant_row(schema):
    row = _run(_fetch(schema, "SELECT id, schema_name FROM public.tenants WHERE schema_name = :s", s=schema))[0]
    return SimpleNamespace(id=row["id"], schema_name=row["schema_name"])


# ── 1. login facility ─────────────────────────────────────────────────────────

def _login_facility(schema):
    tenant_row = _tenant_row(schema)
    return _run(_with_session(schema, lambda s: _load_login_facility(tenant_row, s)))


def _pharmacy(schema, facility_id, code):
    _run(_exec(schema, "INSERT INTO pharmacy_locations (id, tenant_id, facility_id, location_code, location_name,"
                       " location_type, active) VALUES (:i, (SELECT id FROM public.tenants WHERE schema_name = :s),"
                       " :f, :c, :c, 'PHARMACY', true)", i=uuid.uuid4(), s=schema, f=facility_id, c=code))


def _facility(schema, code):
    facility_id = uuid.uuid4()
    _run(_exec(schema, "INSERT INTO facilities (id, code, name, timezone, is_active, is_default)"
                       " VALUES (:i, :c, :c, 'Asia/Kolkata', true, false)", i=facility_id, c=code))
    return facility_id


def test_login_facility_falls_back_to_the_default_facility(tenant):
    _run(_exec(tenant, "DELETE FROM pharmacy_locations"))
    default = _default_facility(tenant)
    assert _login_facility(tenant) == str(default)                     # no pharmacy location
    other = _facility(tenant, f"F{uuid.uuid4().hex[:6]}")
    _pharmacy(tenant, other, "PH-1")
    assert _login_facility(tenant) == str(other)                       # the one pharmacy facility (unchanged)
    _pharmacy(tenant, default, "PH-2")
    assert _login_facility(tenant) == str(default)                     # ambiguous → default
    _run(_exec(tenant, "DELETE FROM pharmacy_locations"))


# ── 2. queue token for an existing appointment ───────────────────────────────

def _issue(schema, patient_id, appointment_id, doctor_id=None, user=None):
    payload = QueueTokenCreate(patient_id=patient_id, appointment_id=appointment_id, doctor_id=doctor_id,
                               queue_type="consultation")
    return _run(_with_session(schema, lambda s: issue_token(payload, session=s, current_user=user or _user(schema))))


def _patient_of(schema, appt_id):
    return _run(_fetch(schema, "SELECT patient_id FROM appointments WHERE id = :a", a=appt_id))[0]["patient_id"]


def test_token_for_an_appointment_checks_it_in(tenant):
    doctor = _doctor(tenant, _day())
    appt = _appointment(tenant, doctor, datetime.now(timezone.utc) + timedelta(minutes=20))
    user = _user(tenant)
    token = _issue(tenant, _patient_of(tenant, appt), appt, doctor, user=user)
    assert token.appointment_id == appt
    assert _status(tenant, appt) == "checked_in"
    assert _history(tenant, appt) == [{"from_status": "scheduled", "to_status": "checked_in",
                                       "actor_user_id": uuid.UUID(user["sub"]), "reason": None}]
    assert _events(tenant, appt) == ["appointment.checked_in"]
    visit = _run(_fetch(tenant, "SELECT appointment_id FROM visits WHERE id = :v", v=token.visit_id))[0]
    assert visit["appointment_id"] == appt
    assert _run(_fetch(tenant, "SELECT count(*) AS n FROM appointments WHERE doctor_id = :d", d=doctor))[0]["n"] == 1


def test_token_for_an_appointment_is_refused_when_it_does_not_fit(tenant):
    doctor = _doctor(tenant, _day())
    now = datetime.now(timezone.utc)
    other_patients = _appointment(tenant, doctor, now)
    cancelled = _appointment(tenant, doctor, now, status="cancelled")
    checked_in = _appointment(tenant, doctor, now, status="checked_in")
    cases = [
        (_patient(tenant), other_patients, 400),                       # belongs to another patient
        (_patient_of(tenant, cancelled), cancelled, 400),              # cannot be checked in
        (_patient_of(tenant, checked_in), checked_in, 409),            # already checked in
        (_patient(tenant), uuid.uuid4(), 404),                         # unknown
    ]
    for patient_id, appt_id, code in cases:
        with pytest.raises(HTTPException) as exc:
            _issue(tenant, patient_id, appt_id)
        assert exc.value.status_code == code, (appt_id, exc.value.detail)
    assert (_status(tenant, other_patients), _status(tenant, cancelled)) == ("scheduled", "cancelled")


# ── 3. notifications whose outbox event died ──────────────────────────────────

def _queue_notification(schema):
    patient_id = _patient(schema)

    async def go(s):
        patient = await s.get(Patient, patient_id)
        n = send_notification(s, patient, "appt_confirmed", {"patient_name": "Test"})
        await s.commit()
        return n.id
    return _run(_with_session(schema, go))


def _fail_dead(schema):
    async def go():
        engine = _engine(schema)
        try:
            delivery = NotificationDelivery(session_factory=async_sessionmaker(engine, expire_on_commit=False))
            return await delivery.fail_dead_notifications(schema)
        finally:
            await engine.dispose()
    return _run(go())


def _notification(schema, nid):
    return _run(_fetch(schema, "SELECT status, error, failed_at FROM notifications WHERE id = :n", n=nid))[0]


def test_queued_notification_with_a_dead_event_is_marked_failed(tenant):
    dead, alive = _queue_notification(tenant), _queue_notification(tenant)
    _run(_exec(tenant, "UPDATE outbox_events SET status = 'dead', last_error = 'PrescriptionDocumentError: x'"
                       " WHERE aggregate_id = :n", n=dead))
    assert _fail_dead(tenant) == 1
    row = _notification(tenant, dead)
    assert row["status"] == "failed" and row["failed_at"] is not None
    assert "gave up" in row["error"]
    assert _notification(tenant, alive)["status"] == "queued"
    assert _fail_dead(tenant) == 0                                       # idempotent


def test_dead_notification_job_is_registered_per_tenant():
    from app.worker.jobs import default_jobs
    job = next(j for j in default_jobs() if j.name == "notification_dead_events")
    assert job.per_tenant and job.interval_seconds > 0


# ── 4. MSG91 webhook rate limit ───────────────────────────────────────────────

def test_msg91_webhook_is_rate_limited_per_ip():
    app = FastAPI()
    app.include_router(integrations.webhook_router, prefix="/api/v1/integrations")
    client = TestClient(app)
    resolve = AsyncMock()
    with patch.object(integrations, "hit_rate_limit", AsyncMock(return_value=False)) as limit, \
         patch.object(integrations, "_resolve_msg91_webhook", resolve):
        response = client.post("/api/v1/integrations/webhooks/msg91/ep-1", json={},
                               headers={"X-HMS-Webhook-Secret": "x"})
    assert response.status_code == 429
    resolve.assert_not_awaited()
    scope = limit.await_args.args[0]
    assert scope == "msg91_webhook" and limit.await_args.kwargs["fail_open"] is True


# ── 9. undo a wrong no-show ───────────────────────────────────────────────────

def _revert(schema, appt_id, reason="patient was in the waiting area", role="hospital_admin"):
    user = _user(schema, role)
    result = _run(_with_session(schema, lambda s: revert_no_show(
        appt_id, AppointmentNoShowRevert(reason=reason), session=s, current_user=user)))
    return result, user


def test_admin_can_undo_a_no_show_on_the_same_day(tenant):
    doctor = _doctor(tenant, _day())
    today_slot = max(datetime.combine(datetime.now(_IST).date(), time(0, 0), tzinfo=_IST).astimezone(timezone.utc),
                     datetime.now(timezone.utc) - timedelta(minutes=5))
    appt = _appointment(tenant, doctor, today_slot, status="no_show")
    result, user = _revert(tenant, appt)
    assert result.status == "scheduled"
    assert _history(tenant, appt) == [{"from_status": "no_show", "to_status": "scheduled",
                                       "actor_user_id": uuid.UUID(user["sub"]),
                                       "reason": "patient was in the waiting area"}]
    assert _events(tenant, appt) == ["appointment.no_show_reverted"]
    audit = _run(_fetch(tenant, "SELECT action, reason FROM audit_logs WHERE resource_id = :a", a=str(appt)))
    assert audit == [{"action": "NO_SHOW_REVERTED", "reason": "patient was in the waiting area"}]


def test_undo_no_show_is_refused_on_a_later_day_or_wrong_status(tenant):
    doctor = _doctor(tenant, _day())
    yesterday = _appointment(tenant, doctor, _yesterday_at(10), status="no_show")
    scheduled = _appointment(tenant, doctor, datetime.now(timezone.utc) - timedelta(minutes=5))
    for appt in (yesterday, scheduled):
        with pytest.raises(HTTPException) as exc:
            _revert(tenant, appt)
        assert exc.value.status_code == 400
    assert (_status(tenant, yesterday), _status(tenant, scheduled)) == ("no_show", "scheduled")


def test_undo_no_show_needs_a_reason():
    for reason in ("", "  "):
        with pytest.raises(ValidationError):
            AppointmentNoShowRevert(reason=reason)


def test_undo_no_show_is_hospital_admin_only():
    from app.api.v1.appointments import router
    route = next(r for r in router.routes if getattr(r, "path", "").endswith("/revert-no-show"))
    [check] = [d.call for d in route.dependant.dependencies if d.name == "current_user"]
    assert _run(check(current_user={"role": "hospital_admin"})) == {"role": "hospital_admin"}
    for role in ("receptionist", "doctor", "nurse"):
        with pytest.raises(HTTPException) as exc:
            _run(check(current_user={"role": role}))
        assert exc.value.status_code == 403
