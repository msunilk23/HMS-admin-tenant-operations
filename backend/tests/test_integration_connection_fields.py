"""
Connections hold account and sender details; template ids live on Message Templates.

  * MSG91 login codes use the MSG91 ``otp`` template from Message Templates, falling back to the template id an
    older connection still carries; with neither, nothing is sent and the reason is recorded.
  * MSG91 can be built from the auth key alone.
  * Amending an older connection keeps values of retired fields (MSG91 template ids, Twilio region).
"""
import json
import uuid
from types import SimpleNamespace

import httpx

from app.integrations.msg91 import MSG91Provider
from app.services.tenant_integration_service import get_messaging_provider, update_connection
from tests.test_facilities_a06 import _exec, _run
from tests.test_vendor_messaging_a05b import _otp_challenge, _send_otp, _Session, _template_rows
from tests.test_walkins_a09 import tenant  # noqa: F401


def _msg91(handler, **defaults):
    return MSG91Provider(auth_key="k", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), **defaults)


def _recorder():
    calls = []

    def handler(request):
        calls.append(dict(request.url.params))
        return httpx.Response(200, json={"type": "success", "request_id": "r-1"})
    return calls, handler


def test_msg91_login_code_uses_the_otp_template_from_message_templates(tenant):
    _run(_exec(tenant, "DELETE FROM notification_templates WHERE template_key = 'otp'"))
    _template_rows(tenant, "otp", "msg91", "sms", "msg91-otp-tpl", ["otp"])
    calls, handler = _recorder()
    row = _send_otp(tenant, _otp_challenge(tenant), _msg91(handler, otp_template_id="old-connection-tpl"))
    assert row["sent_at"] is not None and row["send_error"] is None
    assert calls[0]["template_id"] == "msg91-otp-tpl"          # Message Templates wins over the old value


def test_msg91_login_code_falls_back_to_an_older_connection_value(tenant):
    _run(_exec(tenant, "DELETE FROM notification_templates WHERE template_key = 'otp'"))
    calls, handler = _recorder()
    row = _send_otp(tenant, _otp_challenge(tenant), _msg91(handler, otp_template_id="old-connection-tpl"))
    assert row["sent_at"] is not None
    assert calls[0]["template_id"] == "old-connection-tpl"


def test_msg91_login_code_without_any_otp_template_is_not_sent(tenant):
    _run(_exec(tenant, "DELETE FROM notification_templates WHERE template_key = 'otp'"))
    calls, handler = _recorder()
    row = _send_otp(tenant, _otp_challenge(tenant), _msg91(handler))
    assert row["sent_at"] is None and "Message Templates" in row["send_error"]
    assert calls == []


def test_msg91_is_built_from_the_auth_key_alone(monkeypatch):
    async def secret(**kwargs):
        return json.dumps({"auth_key": "k"})

    monkeypatch.setattr("app.services.tenant_integration_service.get_persisted_secret", secret)
    route = SimpleNamespace(provider="msg91", channel="SMS", environment="TEST")
    connection = SimpleNamespace(provider="msg91", environment="TEST", credential_version=1, status="TEST",
                                 public_configuration={})
    provider = _run(get_messaging_provider(session=_Session([route, route, connection]), tenant_id=uuid.uuid4(),
                                           channel="SMS"))
    assert isinstance(provider, MSG91Provider)


class _UpdateSession:
    def __init__(self, record):
        self.record = record

    async def execute(self, statement):
        return SimpleNamespace(scalar_one_or_none=lambda: self.record)

    def add(self, value):
        pass

    async def commit(self):
        pass


def test_amending_an_older_connection_keeps_retired_field_values():
    record = SimpleNamespace(
        provider="msg91", capability="communication", environment="TEST", status="TEST", connection_name="MSG91",
        id=uuid.uuid4(),
        public_configuration={"otp_template_id": "old-otp", "sms_template_id": "old-flow",
                              "whatsapp_integrated_number": "919800000000"},
    )
    _run(update_connection(session=_UpdateSession(record), tenant_id=uuid.uuid4(), provider="msg91",
                           environment="TEST", public_configuration={"whatsapp_integrated_number": "919811111111"}))
    assert record.public_configuration == {"whatsapp_integrated_number": "919811111111",
                                           "otp_template_id": "old-otp", "sms_template_id": "old-flow"}
