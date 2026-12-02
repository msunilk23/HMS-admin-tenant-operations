"""
A-05b — Vendor-neutral patient messaging.

Acceptance criteria:
  * the same notification is sent via MSG91 or Twilio depending on the tenant's route (mocked providers);
  * OTP via either vendor;
  * Twilio status webhook updates status and rejects a bad signature;
  * templates managed from the UI (API here; screens in the frontend tests);
  * existing MSG91 templates keep working after the migration.
"""
import base64
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlencode

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1 import integrations
from app.api.v1.notification_templates import create_template, list_template_keys, update_template
from app.integrations.messaging import MessagingTimeoutError
from app.integrations.msg91 import MSG91Provider, MSG91TimeoutError
from app.integrations.twilio import TwilioMessagingProvider, TwilioProviderError, TwilioTimeoutError, twilio_signature
from app.schemas.notification import NotificationTemplateCreate, NotificationTemplateRead, NotificationTemplateUpdate
from app.services.notification_delivery import NotificationDelivery
from app.services.notifications import send_notification
from app.services.patient_otp_delivery import PatientOtpDelivery
from app.services.tenant_integration_service import get_messaging_provider
from app.worker.outbox_consumer import OutboxMessage
from app.models.tenant.patient import Patient
from tests.test_facilities_a06 import _alembic, _columns, _drop, _engine, _exec, _fetch, _register, _run
from tests.test_walkins_a09 import _patient, _user, _with_session, tenant  # noqa: F401

CONTENT_SID = "HX" + "a" * 32
OTHER_SID = "HX" + "b" * 32
APPT_VARS = ["patient_name", "hospital_name", "appointment_date", "appointment_time", "doctor_name"]


# ── migration ─────────────────────────────────────────────────────────────────

def test_migration_moves_msg91_templates_to_vendor_rows_and_is_reversible():
    schema = f"a05bm_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        _alembic(schema, "upgrade", "0104")
        sms, wa = uuid.uuid4(), uuid.uuid4()
        _run(_exec(schema, "INSERT INTO notification_templates (id, template_key, channel, language,"
                           " msg91_template_id, variables, buttons, has_document, is_active)"
                           " VALUES (:i, 'appt_confirmed', 'sms', 'en', 'flow-1', '[\"patient_name\"]', '[]', false, true)",
                   i=sms))
        _run(_exec(schema, "INSERT INTO notification_templates (id, template_key, channel, language,"
                           " whatsapp_template_name, variables, buttons, has_document, is_active)"
                           " VALUES (:i, 'appt_confirmed', 'whatsapp', 'en', 'appt_wa', '[]', '[\"confirm\"]', false, true)",
                   i=wa))
        _alembic(schema, "upgrade", "head")
        rows = {r["id"]: r for r in _run(_fetch(
            schema, "SELECT id, provider, provider_template_ref, dlt_template_id FROM notification_templates"))}
        assert (rows[sms]["provider"], rows[sms]["provider_template_ref"]) == ("msg91", "flow-1")
        assert (rows[wa]["provider"], rows[wa]["provider_template_ref"]) == ("msg91", "appt_wa")
        assert not ({"msg91_template_id", "whatsapp_template_name"} & _run(_columns(schema, "notification_templates")))
        # the same key/channel/language may now exist once per vendor
        _run(_exec(schema, "INSERT INTO notification_templates (id, template_key, channel, language, provider,"
                           " provider_template_ref, variables, buttons, has_document, is_active) VALUES (:i,"
                           " 'appt_confirmed', 'sms', 'en', 'twilio', :ref, '[]', '[]', false, true)",
                   i=uuid.uuid4(), ref=CONTENT_SID))
        with pytest.raises(IntegrityError):
            _run(_exec(schema, "INSERT INTO notification_templates (id, template_key, channel, language, provider,"
                               " provider_template_ref, variables, buttons, has_document, is_active) VALUES (:i,"
                               " 'appt_confirmed', 'sms', 'en', 'twilio', :ref, '[]', '[]', false, true)",
                       i=uuid.uuid4(), ref=OTHER_SID))
        with pytest.raises(IntegrityError):
            _run(_exec(schema, "UPDATE notification_templates SET provider = 'fax' WHERE id = :i", i=sms))

        _alembic(schema, "downgrade", "0104")
        back = {r["id"]: r for r in _run(_fetch(
            schema, "SELECT id, msg91_template_id, whatsapp_template_name FROM notification_templates"))}
        assert set(back) == {sms, wa}                     # Twilio rows cannot be represented before A-05b
        assert back[sms]["msg91_template_id"] == "flow-1" and back[wa]["whatsapp_template_name"] == "appt_wa"
        _alembic(schema, "upgrade", "head")
    finally:
        _run(_drop(schema))


# ── template schemas and API ──────────────────────────────────────────────────

def test_template_schema_validates_each_vendor():
    t = NotificationTemplateCreate(template_key="appt_confirmed", channel="whatsapp", provider="twilio",
                                   provider_template_ref=CONTENT_SID, variables=APPT_VARS)
    assert t.provider == "twilio"
    legacy = NotificationTemplateCreate(template_key="appt_confirmed", channel="sms", msg91_template_id="flow-9",
                                        variables=APPT_VARS)
    assert (legacy.provider, legacy.provider_template_ref) == ("msg91", "flow-9")
    legacy_wa = NotificationTemplateCreate(template_key="appt_confirmed", channel="whatsapp",
                                           whatsapp_template_name="appt_wa")
    assert (legacy_wa.provider, legacy_wa.provider_template_ref) == ("msg91", "appt_wa")
    bad = [
        dict(template_key="appt_confirmed", channel="sms", provider="twilio", provider_template_ref="not-a-sid"),
        dict(template_key="appt_confirmed", channel="sms", provider="twilio"),                       # no ref
        dict(template_key="appt_confirmed", channel="sms", provider="twilio", provider_template_ref=CONTENT_SID,
             buttons=["confirm"]),                                                                    # SMS buttons
        dict(template_key="appt_confirmed", channel="sms", provider="msg91", provider_template_ref="f",
             msg91_template_id="g"),                                                                  # conflicting
        dict(template_key="appt_confirmed", channel="sms", provider="fax", provider_template_ref="x"),
        dict(template_key="appt_confirmed", channel="sms", provider="msg91", provider_template_ref="f",
             dlt_template_id="12ab"),                                                                 # DLT is digits
    ]
    for case in bad:
        with pytest.raises(ValidationError):
            NotificationTemplateCreate(**case)


def _admin(schema):
    return _user(schema, "hospital_admin")


def _create(schema, **fields):
    return _run(_with_session(schema, lambda s: create_template(
        NotificationTemplateCreate(**fields), session=s, current_user=_admin(schema))))


def test_template_api_keeps_one_template_per_vendor_and_reads_legacy_fields(tenant):
    key = f"k{uuid.uuid4().hex[:6]}"
    legacy = _create(tenant, template_key=key, channel="sms", msg91_template_id="flow-1", variables=["patient_name"],
                     dlt_template_id="1107161234567890123")
    read = NotificationTemplateRead.model_validate(legacy)
    assert (read.provider, read.provider_template_ref, read.msg91_template_id, read.whatsapp_template_name) == (
        "msg91", "flow-1", "flow-1", None)
    assert read.dlt_template_id == "1107161234567890123"
    twilio = _create(tenant, template_key=key, channel="sms", provider="twilio", provider_template_ref=CONTENT_SID,
                     variables=["patient_name"])
    assert NotificationTemplateRead.model_validate(twilio).msg91_template_id is None
    with pytest.raises(HTTPException) as exc:
        _create(tenant, template_key=key, channel="sms", provider="twilio", provider_template_ref=OTHER_SID)
    assert exc.value.status_code == 409
    updated = _run(_with_session(tenant, lambda s: update_template(
        twilio.id, NotificationTemplateUpdate(provider_template_ref=OTHER_SID), session=s,
        current_user=_admin(tenant))))
    assert updated.provider_template_ref == OTHER_SID
    with pytest.raises(HTTPException) as exc:
        _run(_with_session(tenant, lambda s: update_template(
            twilio.id, NotificationTemplateUpdate(provider_template_ref="bad"), session=s,
            current_user=_admin(tenant))))
    assert exc.value.status_code == 422


def test_template_keys_endpoint_lists_the_variables_each_key_needs():
    keys = {k.template_key: k for k in _run(list_template_keys(current_user={"role": "hospital_admin"}))}
    assert keys["appt_confirmed"].variables == APPT_VARS
    assert keys["appt_reminder"].variables == APPT_VARS
    assert keys["prescription_ready"].variables == ["patient_name", "hospital_name", "doctor_name", "document_link"]
    assert keys["otp"].variables == ["otp", "expiry_minutes"] and keys["otp"].channels == ["sms"]


# ── adapters ──────────────────────────────────────────────────────────────────

def _twilio(handler, **overrides):
    config = dict(account_sid="AC" + "1" * 32, api_key_sid="SK" + "2" * 32, api_key_secret="key-secret",
                  sms_from="+15005550006", messaging_service_sid=None, whatsapp_from="+14155238886",
                  status_callback_url="https://hms.example/api/v1/integrations/webhooks/twilio/ep-1")
    config.update(overrides)
    return TwilioMessagingProvider(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), **config)


def _form(request):
    return {k: v[0] for k, v in parse_qs(request.read().decode()).items()}


def test_twilio_adapter_sends_content_templates_on_both_channels():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(201, json={"sid": f"SM{len(seen):032d}", "status": "queued"})

    async def go():
        provider = _twilio(handler)
        wa = await provider.send_template(channel="whatsapp", to="9876543210", template_ref=CONTENT_SID,
                                          language="en", values=["Asha", "City Hospital"],
                                          document_url="https://hms.example/d/1")
        sms = await provider.send_template(channel="sms", to="+919876543210", template_ref=OTHER_SID,
                                           language="en", values=["Asha"])
        return wa, sms

    wa, sms = _run(go())
    assert wa == {"message_id": "SM" + "1".zfill(32)} and sms["message_id"].startswith("SM")
    first, second = seen
    assert first.url.path == "/2010-04-01/Accounts/AC" + "1" * 32 + "/Messages.json"
    assert first.headers["authorization"] == "Basic " + base64.b64encode(
        b"SK" + b"2" * 32 + b":key-secret").decode()
    body = _form(first)
    assert body["To"] == "whatsapp:+919876543210" and body["From"] == "whatsapp:+14155238886"
    assert body["ContentSid"] == CONTENT_SID
    assert json.loads(body["ContentVariables"]) == {"1": "Asha", "2": "City Hospital", "3": "https://hms.example/d/1"}
    assert body["StatusCallback"].endswith("/webhooks/twilio/ep-1")
    sms_body = _form(second)
    assert sms_body["To"] == "+919876543210" and sms_body["From"] == "+15005550006"


def test_twilio_adapter_prefers_a_messaging_service_and_hides_details_in_errors():
    def ok(request):
        return httpx.Response(201, json={"sid": "SM" + "9" * 32})

    async def via_service():
        provider = _twilio(ok, messaging_service_sid="MG" + "3" * 32)
        await provider.send_template(channel="sms", to="9876543210", template_ref=CONTENT_SID, language="en",
                                     values=[])
    _run(via_service())

    def rejected(request):
        return httpx.Response(400, json={"code": 21211, "message": "Invalid 'To' Phone Number: +919876543210"})

    def slow(request):
        raise httpx.ReadTimeout("timeout", request=request)

    for handler, error in ((rejected, TwilioProviderError), (slow, TwilioTimeoutError)):
        with pytest.raises(error) as exc:
            _run(_twilio(handler).send_template(channel="sms", to="9876543210", template_ref=CONTENT_SID,
                                                language="en", values=[]))
        assert "9876543210" not in str(exc.value)
    assert issubclass(TwilioTimeoutError, MessagingTimeoutError) and issubclass(MSG91TimeoutError, MessagingTimeoutError)


def test_msg91_adapter_send_template_keeps_the_msg91_request_shapes():
    seen = []

    def handler(request):
        seen.append(json.loads(request.read()))
        return httpx.Response(200, json={"type": "success", "status": "success", "request_id": "r1"})

    async def go():
        provider = MSG91Provider(auth_key="k", otp_template_id="o", sms_template_id="s", whatsapp_integrated_number="91999",
                                 client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        a = await provider.send_template(channel="sms", to="9876543210", template_ref="flow-1", language="en",
                                         values=["Asha", "City"])
        b = await provider.send_template(channel="whatsapp", to="9876543210", template_ref="appt_wa", language="en",
                                         values=["Asha"], button_payloads=["hms:x:confirm"])
        return a, b

    a, b = _run(go())
    assert a == {"message_id": "r1"} and b == {"message_id": "r1"}
    assert seen[0] == {"template_id": "flow-1", "recipients": [{"mobiles": "+919876543210", "var1": "Asha", "var2": "City"}]}
    assert seen[1]["payload"]["template"]["name"] == "appt_wa"


# ── provider resolution from the tenant's route ──────────────────────────────

class _Session:
    def __init__(self, values):
        self.values = list(values)

    async def scalar(self, statement):
        return self.values.pop(0)


def _twilio_connection(**public):
    return SimpleNamespace(provider="twilio", capability="communication", environment="LIVE", credential_version=2,
                           status="LIVE", endpoint_id="ep-77",
                           public_configuration={"account_sid": "AC" + "1" * 32, "api_key_sid": "SK" + "2" * 32,
                                                 **public})


def test_route_selects_the_twilio_adapter(monkeypatch):
    async def secret(**kwargs):
        assert kwargs["provider"] == "twilio" and kwargs["credential_version"] == 2
        return json.dumps({"api_key_secret": "s3cret", "auth_token": "tok"})

    monkeypatch.setattr("app.services.tenant_integration_service.get_persisted_secret", secret)
    monkeypatch.setattr("app.services.tenant_integration_service.settings.PUBLIC_BASE_URL", "https://hms.example")
    route = SimpleNamespace(provider="twilio", channel="WHATSAPP", environment="LIVE")
    provider = _run(get_messaging_provider(
        session=_Session([route, _twilio_connection(whatsapp_sender="+14155238886")]),
        tenant_id=uuid.uuid4(), channel="WHATSAPP"))
    assert isinstance(provider, TwilioMessagingProvider) and provider.provider_name == "twilio"
    assert provider.status_callback_url == "https://hms.example/api/v1/integrations/webhooks/twilio/ep-77"

    with pytest.raises(ValueError, match="WhatsApp sender"):
        _run(get_messaging_provider(session=_Session([route, _twilio_connection()]), tenant_id=uuid.uuid4(),
                                    channel="WHATSAPP"))
    sms_route = SimpleNamespace(provider="twilio", channel="SMS", environment="LIVE")
    with pytest.raises(ValueError, match="sender phone number or messaging service"):
        _run(get_messaging_provider(session=_Session([sms_route, _twilio_connection()]), tenant_id=uuid.uuid4(),
                                    channel="SMS"))


def test_route_still_selects_msg91(monkeypatch):
    async def secret(**kwargs):
        return json.dumps({"auth_key": "k"})

    monkeypatch.setattr("app.services.tenant_integration_service.get_persisted_secret", secret)
    route = SimpleNamespace(provider="msg91", channel="SMS", environment="TEST")
    connection = SimpleNamespace(provider="msg91", environment="TEST", credential_version=1, status="TEST",
                                 public_configuration={"otp_template_id": "o", "sms_template_id": "s"})
    provider = _run(get_messaging_provider(session=_Session([route, route, connection]), tenant_id=uuid.uuid4(),
                                           channel="SMS"))
    assert isinstance(provider, MSG91Provider)


# ── delivery picks the template of the active vendor ─────────────────────────

def _template_rows(schema, key, provider, channel, ref, variables):
    _run(_exec(schema, "INSERT INTO notification_templates (id, template_key, channel, language, provider,"
                       " provider_template_ref, variables, buttons, has_document, is_active) VALUES"
                       " (:i, :k, :c, 'en', :p, :r, CAST(:v AS jsonb), '[]', false, true)",
               i=uuid.uuid4(), k=key, c=channel, p=provider, r=ref, v=json.dumps(variables)))


def _queue(schema, key, channels):
    patient_id = _patient(schema)

    async def go(s):
        patient = await s.get(Patient, patient_id)
        n = send_notification(s, patient, key, {"patient_name": "Asha", "hospital_name": "City"}, channels=channels)
        await s.commit()
        return n.id
    return _run(_with_session(schema, go))


def _deliver(schema, nid, client):
    async def resolve(tenant_schema, channel):
        return client

    async def go():
        engine = _engine(schema)
        try:
            delivery = NotificationDelivery(session_factory=async_sessionmaker(engine, expire_on_commit=False),
                                            resolve_client=resolve)
            await delivery.handle_requested(OutboxMessage(
                id=uuid.uuid4(), tenant_schema=schema, event_type="notification.requested",
                aggregate_type="notification", aggregate_id=nid, payload={"notification_id": str(nid)}, attempts=1,
                created_at=datetime.now(timezone.utc)))
        finally:
            await engine.dispose()
    _run(go())
    return _run(_fetch(schema, "SELECT status, channel, provider_message_id, error FROM notifications WHERE id = :n",
                       n=nid))[0]


def test_same_notification_goes_through_the_tenants_vendor(tenant):
    key = f"k{uuid.uuid4().hex[:6]}"
    _template_rows(tenant, key, "msg91", "sms", "flow-1", ["patient_name", "hospital_name"])
    _template_rows(tenant, key, "twilio", "sms", CONTENT_SID, ["hospital_name", "patient_name"])
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(201, json={"sid": "SM" + "4" * 32})

    row = _deliver(tenant, _queue(tenant, key, ["sms"]), _twilio(handler))
    assert (row["status"], row["channel"], row["provider_message_id"]) == ("sent", "sms", "SM" + "4" * 32)
    body = _form(sent[0])
    assert body["ContentSid"] == CONTENT_SID
    assert json.loads(body["ContentVariables"]) == {"1": "City", "2": "Asha"}     # Twilio template's own order

    msg91_requests = []

    def msg91_handler(request):
        msg91_requests.append(json.loads(request.read()))
        return httpx.Response(200, json={"type": "success", "request_id": "m-1"})

    msg91 = MSG91Provider(auth_key="k", otp_template_id="o", sms_template_id="s",
                          client=httpx.AsyncClient(transport=httpx.MockTransport(msg91_handler)))
    row = _deliver(tenant, _queue(tenant, key, ["sms"]), msg91)
    assert (row["status"], row["provider_message_id"]) == ("sent", "m-1")
    assert msg91_requests[0]["template_id"] == "flow-1"


def test_missing_template_for_the_active_vendor_is_not_sent(tenant):
    key = f"k{uuid.uuid4().hex[:6]}"
    _template_rows(tenant, key, "msg91", "sms", "flow-1", ["patient_name"])        # only MSG91 is registered
    row = _deliver(tenant, _queue(tenant, key, ["sms"]), _twilio(lambda r: httpx.Response(500)))
    assert row["status"] == "failed" and "twilio" in row["error"]


def test_twilio_timeout_is_not_retried(tenant):
    key = f"k{uuid.uuid4().hex[:6]}"
    _template_rows(tenant, key, "twilio", "sms", CONTENT_SID, ["patient_name"])

    def slow(request):
        raise httpx.ReadTimeout("timeout", request=request)

    row = _deliver(tenant, _queue(tenant, key, ["sms"]), _twilio(slow))
    assert row["status"] == "failed" and "not retried" in row["error"]


# ── patient OTP via Twilio ────────────────────────────────────────────────────

def _otp_challenge(schema):
    from app.services.patient_auth import create_challenge

    async def go(s):
        challenge = create_challenge(s, "9876543210")
        await s.commit()
        return challenge.id
    return _run(_with_session(schema, go))


def _send_otp(schema, challenge_id, client):
    async def resolve(tenant_schema, channel):
        return client

    async def go():
        engine = _engine(schema)
        try:
            delivery = PatientOtpDelivery(session_factory=async_sessionmaker(engine, expire_on_commit=False),
                                          resolve_client=resolve)
            await delivery.handle(OutboxMessage(
                id=uuid.uuid4(), tenant_schema=schema, event_type="patient.otp_requested", aggregate_type="patient_otp",
                aggregate_id=challenge_id, payload={"challenge_id": str(challenge_id)}, attempts=1,
                created_at=datetime.now(timezone.utc)))
        finally:
            await engine.dispose()
    _run(go())
    return _run(_fetch(schema, "SELECT sent_at, send_error, code_ciphertext FROM patient_otp_challenges WHERE id = :c",
                       c=challenge_id))[0]


def test_patient_otp_is_sent_with_the_twilio_otp_template(tenant, caplog):
    _run(_exec(tenant, "DELETE FROM notification_templates WHERE template_key = 'otp'"))
    missing = _send_otp(tenant, _otp_challenge(tenant), _twilio(lambda r: httpx.Response(201, json={"sid": "SMx"})))
    assert missing["sent_at"] is None and "otp" in missing["send_error"]

    _template_rows(tenant, "otp", "twilio", "sms", CONTENT_SID, ["otp", "expiry_minutes"])
    sent = []

    def handler(request):
        sent.append(_form(request))
        return httpx.Response(201, json={"sid": "SM" + "5" * 32})

    caplog.set_level("DEBUG")
    row = _send_otp(tenant, _otp_challenge(tenant), _twilio(handler))
    assert row["sent_at"] is not None and row["send_error"] is None and row["code_ciphertext"] is None
    variables = json.loads(sent[0]["ContentVariables"])
    assert sent[0]["ContentSid"] == CONTENT_SID and variables["1"].isdigit() and len(variables["1"]) == 6
    assert int(variables["2"]) >= 1
    assert variables["1"] not in caplog.text                                  # the code is never logged


# ── Twilio status webhook ─────────────────────────────────────────────────────

URL = "/api/v1/integrations/webhooks/twilio/ep-77"
PUBLIC = "https://hms.example"


def test_signature_matches_the_twilio_library():
    from twilio.request_validator import RequestValidator

    params = {"MessageSid": "SM123", "MessageStatus": "delivered", "To": "whatsapp:+919876543210"}
    url = PUBLIC + URL
    assert twilio_signature("tok", url, params) == RequestValidator("tok").compute_signature(url, params)


def _client():
    app = FastAPI()
    app.include_router(integrations.webhook_router, prefix="/api/v1/integrations")
    return TestClient(app)


def _post(client, params, signature):
    return client.post(URL, content=urlencode(params), headers={
        "Content-Type": "application/x-www-form-urlencoded", "X-Twilio-Signature": signature})


def test_twilio_webhook_applies_signed_status_reports(monkeypatch):
    monkeypatch.setattr(integrations.settings, "PUBLIC_BASE_URL", PUBLIC)
    target = integrations.TwilioWebhookTarget(tenant_schema="t1", auth_token="tok")
    params = {"MessageSid": "SM123", "MessageStatus": "delivered", "To": "+919876543210"}
    apply = AsyncMock(return_value=1)
    with patch.object(integrations, "_resolve_twilio_webhook", AsyncMock(return_value=target)), \
         patch.object(integrations, "_apply_status_report", apply):
        client = _client()
        ok = _post(client, params, twilio_signature("tok", PUBLIC + URL, params))
        bad = _post(client, params, twilio_signature("wrong", PUBLIC + URL, params))
        unsigned = client.post(URL, content=urlencode(params),
                               headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert ok.status_code == 200
    apply.assert_awaited_once_with("t1", "SM123", "delivered")
    assert bad.status_code == 403 and unsigned.status_code == 403


def test_twilio_webhook_unknown_endpoint_and_rate_limit(monkeypatch):
    monkeypatch.setattr(integrations.settings, "PUBLIC_BASE_URL", PUBLIC)
    with patch.object(integrations, "_resolve_twilio_webhook", AsyncMock(return_value=None)):
        assert _post(_client(), {"MessageSid": "SM1"}, "x").status_code == 404
    resolve = AsyncMock()
    with patch.object(integrations, "hit_rate_limit", AsyncMock(return_value=False)), \
         patch.object(integrations, "_resolve_twilio_webhook", resolve):
        assert _post(_client(), {"MessageSid": "SM1"}, "x").status_code == 429
    resolve.assert_not_awaited()


def test_twilio_status_report_updates_the_notification(tenant):
    from app.services.notification_webhooks import apply_status_report

    nid = _queue(tenant, "appt_confirmed", ["sms"])
    _run(_exec(tenant, "UPDATE notifications SET status = 'sent', channel = 'sms', provider_message_id = 'SM777'"
                       " WHERE id = :n", n=nid))

    async def go(s):
        changed = await apply_status_report(s, "SM777", "delivered")
        await s.commit()
        return changed
    assert _run(_with_session(tenant, go)) is True
    row = _run(_fetch(tenant, "SELECT status, delivered_at FROM notifications WHERE id = :n", n=nid))[0]
    assert row["status"] == "delivered" and row["delivered_at"] is not None
