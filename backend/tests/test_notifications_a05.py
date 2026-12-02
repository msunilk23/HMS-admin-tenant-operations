"""
A-05 — Notification service on MSG91.

Acceptance criteria covered here (real PostgreSQL, tenant schema migrated by Alembic):
  * Booking produces a queued notification; the worker sends it via a mocked MSG91 client.
  * WhatsApp failure triggers SMS fallback once; no duplicate SMS on retry.
  * Delivery webhook updates status (the signature check is in test_msg91_webhook_a05.py).

Also: undelivered-WhatsApp fallback after the configured delay, template registry
admin API, missing template / phone / variable handling, patient welcome and
prescription-ready notifications (in-house PDF + signed link), reply events.
"""
import asyncio
import json
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.integrations.msg91 import MSG91ProviderError, MSG91TimeoutError, Msg91TemplateSending
from app.services.tenant_provisioning import run_tenant_migrations_sync
from app.worker.outbox_consumer import HandlerRegistry, OutboxConsumer

PG_URL = settings.DATABASE_URL
_IST = ZoneInfo("Asia/Kolkata")
FIRST, LAST, PHONE = "Notifyfirst", "Notifylast", "9000000002"


def _run(coro):
    return asyncio.run(coro)


# ── fixtures ──────────────────────────────────────────────────────────────────

async def _register_tenant(schema: str) -> None:
    engine = create_async_engine(PG_URL)
    async with engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.execute(
            text("INSERT INTO public.tenants (id, schema_name, hospital_name, contact_email, is_active, display_token,"
                 " created_at, updated_at) VALUES (:id, :s, 'A05 Hospital', :e, true, :dt, now(), now())"),
            {"id": uuid.uuid4(), "s": schema, "e": f"{schema}@example.test", "dt": uuid.uuid4().hex},
        )
    await engine.dispose()


async def _drop_tenant(schema: str) -> None:
    engine = create_async_engine(PG_URL)
    async with engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await conn.execute(text("DELETE FROM public.tenants WHERE schema_name = :s"), {"s": schema})
    await engine.dispose()


@pytest.fixture(scope="module")
def tenant_schema():
    schema = f"a05_{uuid.uuid4().hex[:8]}"
    _run(_register_tenant(schema))
    try:
        run_tenant_migrations_sync(schema)
        yield schema
    finally:
        _run(_drop_tenant(schema))


@pytest.fixture()
def schema(tenant_schema):
    """Each test starts with no notifications, templates or outbox events."""
    async def _clear():
        engine = create_async_engine(PG_URL)
        async with engine.begin() as conn:
            for table in ("outbox_events", "notifications", "notification_templates"):
                await conn.execute(text(f'DELETE FROM "{tenant_schema}".{table}'))
        await engine.dispose()
    _run(_clear())
    return tenant_schema


def _engine(schema: str):
    return create_async_engine(PG_URL, connect_args={"server_settings": {"search_path": f"{schema},public"}})


class _Pool:
    def __init__(self, schema: str):
        self.engine = _engine(schema)
        self.factory = async_sessionmaker(self.engine, expire_on_commit=False)

    async def dispose(self):
        await self.engine.dispose()


async def _fetch(schema: str, sql: str, **params):
    engine = _engine(schema)
    async with engine.connect() as conn:
        rows = (await conn.execute(text(sql), params)).mappings().all()
    await engine.dispose()
    return [dict(r) for r in rows]


async def _exec(schema: str, sql: str, **params):
    engine = _engine(schema)
    async with engine.begin() as conn:
        await conn.execute(text(sql), params)
    await engine.dispose()


async def _add(schema: str, *objects):
    engine = _engine(schema)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        for obj in objects:
            s.add(obj)
            await s.flush()
        await s.commit()
    await engine.dispose()


async def _default_facility(schema: str) -> uuid.UUID:
    """The tenant's default facility (A-06: facility_id columns reference facilities)."""
    return (await _fetch(schema, "SELECT id FROM facilities WHERE is_default"))[0]["id"]


def _templates(*, whatsapp=True, sms=True, key="appt_confirmed",
               variables=("patient_name", "hospital_name", "appointment_date", "appointment_time", "doctor_name"),
               buttons=("confirm", "reschedule", "cancel"), has_document=False):
    from app.models.tenant.notification import NotificationTemplate

    rows = []
    if whatsapp:
        rows.append(NotificationTemplate(
            id=uuid.uuid4(), template_key=key, channel="whatsapp", language="en",
            whatsapp_template_name=f"{key}_wa", variables=list(variables), buttons=list(buttons),
            has_document=has_document, is_active=True))
    if sms:
        rows.append(NotificationTemplate(
            id=uuid.uuid4(), template_key=key, channel="sms", language="en",
            msg91_template_id=f"{key}_flow", variables=list(variables), buttons=[], is_active=True))
    return rows


def _patient(phone=PHONE):
    from app.models.tenant.patient import Patient

    return Patient(id=uuid.uuid4(), uhid=f"A05-{uuid.uuid4().hex[:8]}", first_name=FIRST, last_name=LAST,
                   gender="female", phone=phone)


class FakeMSG91(Msg91TemplateSending):
    """Stands in for MSG91Provider; records every send. ``send_template`` (A-05b) is the real MSG91 mapping."""

    def __init__(self, whatsapp=None, sms=None):
        self.whatsapp_effects = list(whatsapp or [])
        self.sms_effects = list(sms or [])
        self.whatsapp_calls, self.sms_calls = [], []

    @staticmethod
    def _next(effects, default):
        effect = effects.pop(0) if effects else default
        if isinstance(effect, BaseException):
            raise effect
        return effect

    async def send_whatsapp_template(self, **kwargs):
        self.whatsapp_calls.append(kwargs)
        return self._next(self.whatsapp_effects, {"request_id": f"wa-{len(self.whatsapp_calls)}"})

    async def send_sms(self, **kwargs):
        self.sms_calls.append(kwargs)
        return self._next(self.sms_effects, {"type": "success", "request_id": f"sms-{len(self.sms_calls)}"})


def _delivery(pool: _Pool, fake: FakeMSG91, channels=("whatsapp", "sms"), **kw):
    from app.services.notification_delivery import NotificationDelivery

    async def resolve(tenant_schema, channel):
        return fake if channel in channels else None

    kw.setdefault("fallback_delay_seconds", 900)
    return NotificationDelivery(session_factory=pool.factory, resolve_client=resolve, **kw)


def _consumer(pool: _Pool, delivery) -> OutboxConsumer:
    registry = HandlerRegistry()
    delivery.register(registry)
    return OutboxConsumer(session_factory=pool.factory, registry=registry, batch_size=10, max_attempts=3,
                          lease_seconds=300, backoff_base_seconds=0, backoff_max_seconds=0)


async def _drain(consumer: OutboxConsumer, schema: str):
    while await consumer.process_tenant(schema):
        pass


async def _queue(schema, patient, *, key="appt_confirmed", variables=None, channels=("whatsapp", "sms"),
                 appointment_id=None, attachment=None):
    from app.services.notifications import send_notification

    engine = _engine(schema)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        n = send_notification(s, patient, key, variables if variables is not None else {
            "patient_name": FIRST, "hospital_name": "A05 Hospital", "appointment_date": "01 Jan 2027",
            "appointment_time": "09:00 AM", "doctor_name": "Dr. Notify"}, channels=channels,
            appointment_id=appointment_id, attachment=attachment)
        await s.commit()
    await engine.dispose()
    return n.id


async def _notification(schema, notification_id):
    [row] = await _fetch(schema, "SELECT * FROM notifications WHERE id = :i", i=notification_id)
    return row


async def _events(schema, event_type=None):
    rows = await _fetch(schema, "SELECT * FROM outbox_events ORDER BY created_at")
    return [r for r in rows if event_type is None or r["event_type"] == event_type]


def _no_personal_data(payload) -> None:
    blob = json.dumps(payload)
    for value in (FIRST, LAST, PHONE):
        assert value not in blob


# ── acceptance: booking → queued notification → worker sends via MSG91 ────────

def _future_monday() -> date:
    earliest = datetime.now(_IST).date() + timedelta(days=14)
    return earliest + timedelta(days=(0 - earliest.weekday()) % 7)


async def _seed_booking(schema):
    from app.models.tenant.doctor import Doctor
    from app.models.tenant.doctor_schedule import DoctorSchedule

    day = _future_monday()
    patient = _patient()
    doctor = Doctor(id=uuid.uuid4(), user_id=uuid.uuid4(), full_name="Dr. Notify", specialization="GM",
                    consultation_fee=0)
    schedule = DoctorSchedule(id=uuid.uuid4(), doctor_id=doctor.id, weekday=day.weekday(), start_time=time(9, 0),
                              end_time=time(12, 0), slot_duration_minutes=60, capacity=1,
                              effective_from=day, effective_to=day, is_active=True,
                              facility_id=await _default_facility(schema))
    await _add(schema, patient, doctor, schedule, *_templates())
    return patient, doctor, day


def test_booking_queues_notification_and_worker_sends_whatsapp(schema):
    from app.api.v1.appointments import book_appointment
    from app.schemas.appointment import AppointmentCreate

    fake = FakeMSG91()

    async def go():
        patient, doctor, day = await _seed_booking(schema)
        slot = datetime.combine(day, time(9, 0), tzinfo=_IST).astimezone(timezone.utc)
        engine = _engine(schema)
        async with async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)() as s:
            appt = await book_appointment(
                AppointmentCreate(patient_id=patient.id, doctor_id=doctor.id, slot_time=slot, type="phone"),
                session=s,
                current_user={"sub": str(uuid.uuid4()), "role": "receptionist", "tenant_schema": schema},
            )
        await engine.dispose()

        queued = await _fetch(schema, "SELECT * FROM notifications WHERE appointment_id = :a", a=appt.id)
        events = await _events(schema, "notification.requested")

        pool = _Pool(schema)
        try:
            await _drain(_consumer(pool, _delivery(pool, fake)), schema)
        finally:
            await pool.dispose()
        return appt, patient, day, queued, events, await _notification(schema, queued[0]["id"])

    appt, patient, day, queued, events, sent = _run(go())

    assert len(queued) == 1
    n = queued[0]
    assert (n["status"], n["template_key"], n["patient_id"]) == ("queued", "appt_confirmed", patient.id)
    assert n["channels"] == ["whatsapp", "sms"]
    assert n["variables"]["appointment_time"] == "09:00 AM"
    assert n["variables"]["appointment_date"] == day.strftime("%d %b %Y")

    assert len(events) == 1
    assert events[0]["payload"]["notification_id"] == str(n["id"])
    _no_personal_data(events[0]["payload"])

    [call] = fake.whatsapp_calls
    assert call["template_name"] == "appt_confirmed_wa"
    assert call["to"] == PHONE
    assert call["body_values"] == [FIRST, "A05 Hospital", day.strftime("%d %b %Y"), "09:00 AM", "Dr. Notify"]
    assert [b.split(":")[-1] for b in call["button_payloads"]] == ["confirm", "reschedule", "cancel"]
    assert fake.sms_calls == []
    assert (sent["status"], sent["channel"], sent["provider_message_id"]) == ("sent", "whatsapp", "wa-1")
    assert sent["sent_at"] is not None and sent["fallback_due_at"] is not None


def test_notification_is_rolled_back_with_the_booking(schema):
    from app.services.notifications import send_notification

    async def go():
        patient = _patient()
        await _add(schema, patient)
        engine = _engine(schema)
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            send_notification(s, patient, "appt_confirmed", {"patient_name": FIRST})
            await s.flush()
            await s.rollback()
        await engine.dispose()
        return await _fetch(schema, "SELECT id FROM notifications"), await _events(schema)

    rows, events = _run(go())
    assert rows == [] and events == []


# ── acceptance: WhatsApp failure → SMS fallback once, no duplicate on retry ───

def test_whatsapp_failure_falls_back_to_sms_once(schema):
    fake = FakeMSG91(whatsapp=[MSG91ProviderError("MSG91 rejected the request")])

    async def go():
        patient = _patient()
        await _add(schema, patient, *_templates())
        nid = await _queue(schema, patient)
        pool = _Pool(schema)
        try:
            delivery = _delivery(pool, fake)
            await _drain(_consumer(pool, delivery), schema)
            # the same event delivered again (e.g. worker crash after send) must not send again
            [event] = await _events(schema, "notification.requested")
            await _exec(schema, "UPDATE outbox_events SET status = 'pending', available_at = now() WHERE id = :i",
                        i=event["id"])
            await _drain(_consumer(pool, delivery), schema)
        finally:
            await pool.dispose()
        return await _notification(schema, nid)

    n = _run(go())
    assert len(fake.whatsapp_calls) == 1
    assert len(fake.sms_calls) == 1
    assert fake.sms_calls[0]["template_id"] == "appt_confirmed_flow"
    assert fake.sms_calls[0]["variables"] == {"var1": FIRST, "var2": "A05 Hospital", "var3": "01 Jan 2027",
                                              "var4": "09:00 AM", "var5": "Dr. Notify"}
    assert (n["status"], n["channel"], n["provider_message_id"]) == ("sent", "sms", "sms-1")
    assert n["whatsapp_attempted_at"] is not None and n["sms_attempted_at"] is not None
    assert "WhatsApp" in n["error"]


def test_sms_provider_error_is_retried_by_the_outbox_without_resending_whatsapp(schema):
    fake = FakeMSG91(whatsapp=[MSG91ProviderError("x")], sms=[MSG91ProviderError("MSG91 returned HTTP 503")])

    async def go():
        patient = _patient()
        await _add(schema, patient, *_templates())
        nid = await _queue(schema, patient)
        pool = _Pool(schema)
        try:
            await _drain(_consumer(pool, _delivery(pool, fake)), schema)
        finally:
            await pool.dispose()
        return await _notification(schema, nid), await _events(schema, "notification.requested")

    n, [event] = _run(go())
    assert len(fake.whatsapp_calls) == 1          # never resent
    assert len(fake.sms_calls) == 2               # failed once, retried once, sent
    assert event["attempts"] == 2 and event["status"] == "done"
    assert (n["status"], n["channel"]) == ("sent", "sms")


def test_sms_timeout_is_not_retried_to_avoid_duplicates(schema):
    fake = FakeMSG91(whatsapp=[MSG91ProviderError("x")], sms=[MSG91TimeoutError("MSG91 request timed out")])

    async def go():
        patient = _patient()
        await _add(schema, patient, *_templates())
        nid = await _queue(schema, patient)
        pool = _Pool(schema)
        try:
            await _drain(_consumer(pool, _delivery(pool, fake)), schema)
        finally:
            await pool.dispose()
        return await _notification(schema, nid)

    n = _run(go())
    assert len(fake.sms_calls) == 1
    assert n["status"] == "failed" and "timed out" in n["error"]


def test_whatsapp_not_configured_goes_straight_to_sms(schema):
    fake = FakeMSG91()

    async def go():
        patient = _patient()
        await _add(schema, patient, *_templates())
        nid = await _queue(schema, patient)
        pool = _Pool(schema)
        try:
            await _drain(_consumer(pool, _delivery(pool, fake, channels=("sms",))), schema)
        finally:
            await pool.dispose()
        return await _notification(schema, nid)

    n = _run(go())
    assert fake.whatsapp_calls == [] and len(fake.sms_calls) == 1
    assert (n["status"], n["channel"], n["fallback_due_at"]) == ("sent", "sms", None)


# ── fallback when WhatsApp is sent but not delivered in time ──────────────────

def test_undelivered_whatsapp_falls_back_to_sms_after_delay_once(schema):
    fake = FakeMSG91()

    async def go():
        patient = _patient()
        await _add(schema, patient, *_templates())
        nid = await _queue(schema, patient)
        pool = _Pool(schema)
        try:
            delivery = _delivery(pool, fake, fallback_delay_seconds=600)
            consumer = _consumer(pool, delivery)
            await _drain(consumer, schema)
            not_yet = await delivery.schedule_fallbacks(schema)
            await _exec(schema, "UPDATE notifications SET fallback_due_at = now() - interval '1 second'")
            due = await delivery.schedule_fallbacks(schema)
            again = await delivery.schedule_fallbacks(schema)
            await _drain(consumer, schema)
            await _drain(consumer, schema)
        finally:
            await pool.dispose()
        return not_yet, due, again, await _notification(schema, nid)

    not_yet, due, again, n = _run(go())
    assert (not_yet, due, again) == (0, 1, 0)
    assert len(fake.whatsapp_calls) == 1 and len(fake.sms_calls) == 1
    assert (n["status"], n["channel"], n["fallback_due_at"]) == ("sent", "sms", None)


def test_delivered_whatsapp_gets_no_sms(schema):
    fake = FakeMSG91()

    async def go():
        from app.services.notification_webhooks import apply_msg91_reports

        patient = _patient()
        await _add(schema, patient, *_templates())
        nid = await _queue(schema, patient)
        pool = _Pool(schema)
        try:
            delivery = _delivery(pool, fake)
            await _drain(_consumer(pool, delivery), schema)
            async with pool.factory() as s:
                await apply_msg91_reports(s, [{"requestId": "wa-1", "status": "delivered"}])
                await s.commit()
            await _exec(schema, "UPDATE notifications SET fallback_due_at = now() - interval '1 second'")
            due = await delivery.schedule_fallbacks(schema)
        finally:
            await pool.dispose()
        return due, await _notification(schema, nid)

    due, n = _run(go())
    assert due == 0 and fake.sms_calls == []
    assert n["status"] == "delivered" and n["delivered_at"] is not None


# ── delivery reports and replies (signature check: test_msg91_webhook_a05.py) ─

def test_delivery_reports_update_status_monotonically(schema):
    fake = FakeMSG91()

    async def go():
        from app.services.notification_webhooks import apply_msg91_reports

        patient = _patient()
        await _add(schema, patient, *_templates())
        nid = await _queue(schema, patient)
        pool = _Pool(schema)
        seen = []
        try:
            await _drain(_consumer(pool, _delivery(pool, fake)), schema)
            for report in ({"requestId": "wa-1", "status": "read"},
                           {"requestId": "wa-1", "status": "delivered"},   # late: must not downgrade
                           {"requestId": "unknown", "status": "delivered"}):
                async with pool.factory() as s:
                    await apply_msg91_reports(s, [report])
                    await s.commit()
                seen.append((await _notification(schema, nid))["status"])
        finally:
            await pool.dispose()
        return seen, await _notification(schema, nid)

    seen, n = _run(go())
    assert seen == ["read", "read", "read"]
    assert n["read_at"] is not None


def test_whatsapp_failed_report_triggers_sms_fallback_now(schema):
    fake = FakeMSG91()

    async def go():
        from app.services.notification_webhooks import apply_msg91_reports

        patient = _patient()
        await _add(schema, patient, *_templates())
        nid = await _queue(schema, patient)
        pool = _Pool(schema)
        try:
            delivery = _delivery(pool, fake)
            await _drain(_consumer(pool, delivery), schema)
            async with pool.factory() as s:
                await apply_msg91_reports(s, [{"requestId": "wa-1", "status": "failed", "reason": "not on WhatsApp"}])
                await s.commit()
            due = await delivery.schedule_fallbacks(schema)
            await _drain(_consumer(pool, delivery), schema)
        finally:
            await pool.dispose()
        return due, await _notification(schema, nid)

    due, n = _run(go())
    assert due == 1 and len(fake.sms_calls) == 1
    assert (n["status"], n["channel"]) == ("sent", "sms")


def test_button_reply_emits_reply_received_event_with_ids_only(schema):
    fake = FakeMSG91()

    async def go():
        from app.models.tenant.appointment import Appointment
        from app.services.notification_webhooks import apply_msg91_reports

        patient = _patient()
        await _add(schema, patient, *_templates())
        appt_id = uuid.uuid4()
        nid = await _queue(schema, patient)
        await _exec(schema, "UPDATE notifications SET appointment_id = NULL")
        pool = _Pool(schema)
        try:
            await _drain(_consumer(pool, _delivery(pool, fake)), schema)
            payload = fake.whatsapp_calls[0]["button_payloads"][1]       # "reschedule"
            async with pool.factory() as s:
                await apply_msg91_reports(s, [{"direction": "inbound", "button": {"payload": payload, "text": "Reschedule"},
                                               "customerNumber": "91" + PHONE}])
                await s.commit()
            # a forged payload for a notification that does not exist is ignored
            async with pool.factory() as s:
                await apply_msg91_reports(s, [{"button": {"payload": f"hms:{uuid.uuid4()}:cancel"}}])
                await s.commit()
        finally:
            await pool.dispose()
        return nid, await _notification(schema, nid), await _events(schema, "notification.reply_received")

    nid, n, events = _run(go())
    assert n["reply"] == "reschedule" and n["replied_at"] is not None
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["notification_id"] == str(nid) and payload["reply"] == "reschedule"
    assert payload["template_key"] == "appt_confirmed"
    _no_personal_data(payload)


# ── failure handling: no template, no phone, missing variable ─────────────────

@pytest.mark.parametrize("case", ["no_template", "no_phone", "missing_variable"])
def test_unsendable_notification_is_marked_failed_without_provider_call(schema, case):
    fake = FakeMSG91()

    async def go():
        patient = _patient(phone="" if case == "no_phone" else PHONE)
        templates = [] if case == "no_template" else _templates()
        await _add(schema, patient, *templates)
        variables = {"patient_name": FIRST} if case == "missing_variable" else None
        nid = await _queue(schema, patient, variables=variables)
        pool = _Pool(schema)
        try:
            await _drain(_consumer(pool, _delivery(pool, fake)), schema)
        finally:
            await pool.dispose()
        return await _notification(schema, nid), await _events(schema, "notification.requested")

    n, [event] = _run(go())
    assert fake.whatsapp_calls == [] and fake.sms_calls == []
    assert n["status"] == "failed" and n["error"]
    assert event["status"] == "done"   # nothing to retry
    assert PHONE not in n["error"] and FIRST not in n["error"]


def test_send_notification_rejects_unknown_channel():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.services.notifications import send_notification

    with pytest.raises(ValueError):
        send_notification(MagicMock(), SimpleNamespace(id=uuid.uuid4()), "appt_confirmed", {}, channels=["email"])


# ── welcome + prescription call sites ─────────────────────────────────────────

def test_patient_registration_queues_welcome_notification(schema):
    from app.api.v1.patients import register_patient
    from app.schemas.patient import PatientCreate

    async def go():
        engine = _engine(schema)
        async with async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)() as s:
            from app.db.engine import tenant_schema_var
            token = tenant_schema_var.set(schema)
            try:
                patient = await register_patient(
                    PatientCreate(first_name=FIRST, last_name=LAST, gender="female", phone="9000000077",
                                  dob=date(1990, 1, 1), aadhar_number="999900001111", override_duplicate=True),
                    session=s,
                    current_user={"sub": str(uuid.uuid4()), "role": "receptionist", "tenant_schema": schema},
                )
            finally:
                tenant_schema_var.reset(token)
        await engine.dispose()
        return patient, await _fetch(schema, "SELECT * FROM notifications WHERE patient_id = :p", p=patient.id)

    patient, rows = _run(go())
    assert len(rows) == 1
    assert rows[0]["template_key"] == "patient_welcome" and rows[0]["status"] == "queued"
    assert rows[0]["variables"]["uhid"] == patient.uhid
    assert rows[0]["variables"]["hospital_name"] == "A05 Hospital"


def test_prescription_ready_sends_in_house_pdf_link(schema, monkeypatch):
    """The worker builds the in-house PDF from the OPD snapshot and sends a signed link."""
    from app.models.tenant.document_request import PrescriptionDocumentRequest
    from app.models.tenant.prescription import Prescription
    from app.models.tenant.visit import Visit
    from app.services import document_links

    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://hms.example.test")
    fake = FakeMSG91()

    async def go():
        patient = _patient()
        visit = Visit(id=uuid.uuid4(), facility_id=await _default_facility(schema), patient_id=patient.id, uhid=patient.uhid, status="CLOSED")
        rx = Prescription(id=uuid.uuid4(), visit_id=visit.id, uhid=patient.uhid, status="finalized",
                          medicines=[], created_at=datetime.now(timezone.utc))
        from app.core.prescription_pdf_service import canonical_prescription_snapshot

        snapshot = canonical_prescription_snapshot({     # as captured at OPD consultation completion
            "id": rx.id, "visit_id": visit.id, "uhid": patient.uhid, "status": "finalized", "instructions": None,
            "medicines": [], "created_at": rx.created_at, "patient_id": patient.id, "patient_name": "Snapshot Name",
            "doctor_id": None, "doctor_name": None})
        request = PrescriptionDocumentRequest(id=uuid.uuid4(), prescription_id=rx.id, visit_id=visit.id,
                                              snapshot_json=snapshot, status="PENDING_GENERATION")
        await _add(schema, patient, visit, rx, request, *_templates(
            key="prescription_ready", variables=("patient_name", "hospital_name", "document_link"),
            buttons=(), has_document=True))
        nid = await _queue(schema, patient, key="prescription_ready",
                           variables={"patient_name": FIRST, "hospital_name": "A05 Hospital"},
                           attachment={"type": "prescription", "prescription_id": str(rx.id)})
        pool = _Pool(schema)
        try:
            await _drain(_consumer(pool, _delivery(pool, fake)), schema)
        finally:
            await pool.dispose()
        docs = await _fetch(schema, "SELECT id FROM document_versions WHERE parent_id = :p", p=rx.id)
        req = (await _fetch(schema, "SELECT status, document_version_id FROM prescription_document_requests"
                                    " WHERE id = :i", i=request.id))[0]
        return await _notification(schema, nid), docs, req, await _events(schema, "notification.requested")

    n, docs, req, events = _run(go())
    assert [e["last_error"] for e in events] == [None]
    assert n["status"] == "sent"
    assert len(docs) == 1 and req["status"] == "GENERATED" and req["document_version_id"] == docs[0]["id"]
    [call] = fake.whatsapp_calls
    link = call["document_url"]
    assert link.startswith("https://hms.example.test/api/public/v1/documents/")
    assert call["body_values"][-1] == link
    assert document_links.verify_document_token(link.rsplit("/", 1)[1]) == (schema, docs[0]["id"])


def test_pharmacy_no_longer_uses_cloudinary_or_twilio_for_patients():
    import inspect

    from app.api.v1 import appointments, patients, pharmacy

    for module in (appointments, patients, pharmacy):
        source = inspect.getsource(module)
        for name in ("send_prescription_whatsapp", "send_patient_welcome", "send_appointment_confirmation",
                     "generate_and_upload_prescription_pdf", "_send_prescription_pdf_task"):
            assert name not in source, f"{module.__name__} still uses {name}"


# ── template registry admin API ───────────────────────────────────────────────

def test_template_registry_crud(schema):
    from app.api.v1 import notification_templates as api
    from app.schemas.notification import NotificationTemplateCreate, NotificationTemplateUpdate

    admin = {"sub": str(uuid.uuid4()), "role": "hospital_admin", "tenant_schema": schema}

    async def go():
        engine = _engine(schema)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as s:
                created = await api.create_template(NotificationTemplateCreate(
                    template_key="appt_reminder", channel="whatsapp", whatsapp_template_name="appt_reminder_v1",
                    variables=["patient_name", "appointment_time"], buttons=["confirm", "cancel"]),
                    session=s, current_user=admin)
            async with factory() as s:
                with pytest.raises(HTTPException) as dup:
                    await api.create_template(NotificationTemplateCreate(
                        template_key="appt_reminder", channel="whatsapp", whatsapp_template_name="other"),
                        session=s, current_user=admin)
            async with factory() as s:
                updated = await api.update_template(created.id, NotificationTemplateUpdate(is_active=False),
                                                    session=s, current_user=admin)
            async with factory() as s:
                listed = await api.list_templates(session=s, current_user=admin)
        finally:
            await engine.dispose()
        return created, dup.value, updated, listed

    created, dup, updated, listed = _run(go())
    assert created.language == "en" and created.is_active
    assert dup.status_code == 409
    assert updated.is_active is False
    assert [t.template_key for t in listed] == ["appt_reminder"]


@pytest.mark.parametrize("payload", [
    {"template_key": "appt_confirmed", "channel": "sms"},                                   # no flow id
    {"template_key": "appt_confirmed", "channel": "whatsapp"},                              # no template name
    {"template_key": "Bad Key!", "channel": "sms", "msg91_template_id": "f"},
    {"template_key": "appt_confirmed", "channel": "email", "msg91_template_id": "f"},
    {"template_key": "appt_confirmed", "channel": "sms", "msg91_template_id": "f", "buttons": ["confirm"]},
    {"template_key": "appt_confirmed", "channel": "sms", "msg91_template_id": "f", "variables": ["a", "a"]},
])
def test_template_validation(payload):
    from pydantic import ValidationError

    from app.schemas.notification import NotificationTemplateCreate

    with pytest.raises(ValidationError):
        NotificationTemplateCreate(**payload)


def test_template_registry_is_hospital_admin_only():
    from app.api.v1 import notification_templates as api

    with pytest.raises(HTTPException) as exc:
        _run(api.require_template_admin(current_user={"role": "receptionist"}))
    assert exc.value.status_code == 403
    assert _run(api.require_template_admin(current_user={"role": "hospital_admin"}))["role"] == "hospital_admin"


# ── migration 0099 ────────────────────────────────────────────────────────────

def _alembic(schema: str, *args: str) -> None:
    import os
    import subprocess
    import sys
    from pathlib import Path

    proc = subprocess.run([sys.executable, "-m", "alembic", "-x", f"tenant={schema}", *args],
                          cwd=Path(__file__).resolve().parents[1], env={**os.environ, "DATABASE_URL": PG_URL},
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-2000:]


async def _columns(schema: str, table: str) -> set[str]:
    rows = await _fetch(schema, "SELECT column_name FROM information_schema.columns"
                                " WHERE table_schema = :s AND table_name = :t", s=schema, t=table)
    return {r["column_name"] for r in rows}


def test_0099_upgrade_downgrade_and_prescription_repair():
    schema = f"a05m_{uuid.uuid4().hex[:8]}"
    _run(_register_tenant(schema))
    try:
        _alembic(schema, "upgrade", "0098")
        before = _run(_columns(schema, "prescriptions"))
        assert {"consultation_id", "doctor_id", "status"}.isdisjoint(before)   # the drift being repaired
        # an existing prescription row (raw SQL: the ORM cannot load this table before 0099)
        visit_id, rx_id, patient_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        _run(_exec(schema, "INSERT INTO patients (id, uhid, first_name, last_name, gender, phone)"
                           " VALUES (:p, 'M-1', 'A', 'B', 'female', '9000000003')", p=patient_id))
        _run(_exec(schema, "INSERT INTO visits (id, facility_id, patient_id, uhid, status)"
                           " VALUES (:v, :f, :p, 'M-1', 'CLOSED')", v=visit_id, f=uuid.uuid4(), p=patient_id))
        _run(_exec(schema, "INSERT INTO prescriptions (id, visit_id, uhid, version) VALUES (:r, :v, 'M-1', 1)",
                   r=rx_id, v=visit_id))

        _alembic(schema, "upgrade", "head")
        assert {"consultation_id", "doctor_id", "status"} <= _run(_columns(schema, "prescriptions"))
        assert _run(_fetch(schema, "SELECT status FROM prescriptions WHERE id = :r", r=rx_id)) == [{"status": "finalized"}]
        assert _run(_columns(schema, "notifications")) and _run(_columns(schema, "notification_templates"))

        _alembic(schema, "downgrade", "0098")
        assert not _run(_columns(schema, "notifications"))
        assert {"consultation_id", "doctor_id", "status"}.isdisjoint(_run(_columns(schema, "prescriptions")))
        assert _run(_fetch(schema, "SELECT id FROM prescriptions WHERE id = :r", r=rx_id))   # data kept

        _alembic(schema, "upgrade", "head")                                    # and back again
        assert _run(_columns(schema, "notifications"))
    finally:
        _run(_drop_tenant(schema))
