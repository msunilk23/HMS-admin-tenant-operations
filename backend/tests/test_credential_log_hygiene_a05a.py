"""A-05a — staff-credential helpers never log phone numbers (or passwords)."""
import logging
import sys
import types
from types import SimpleNamespace

import pytest

from app.core import sms

PHONE, PASSWORD = "9876543210", "Temp-Pass-123"


def _fake_twilio(monkeypatch, *, fail: bool):
    class Messages:
        def create(self, **kwargs):
            if fail:
                raise RuntimeError(f"Twilio rejected message to +91{PHONE}")   # provider errors echo the number

    class Client:
        def __init__(self, *args):
            self.messages = Messages()

    module = types.ModuleType("twilio.rest")
    module.Client = Client
    monkeypatch.setitem(sys.modules, "twilio", types.ModuleType("twilio"))
    monkeypatch.setitem(sys.modules, "twilio.rest", module)
    # Settings has no TWILIO_* fields (finding recorded in A-05a); stand in a configured object.
    monkeypatch.setattr(sms, "settings", SimpleNamespace(
        TWILIO_ACCOUNT_SID="AC1", TWILIO_AUTH_TOKEN="t", TWILIO_SMS_FROM_NUMBER="+1000",
        TWILIO_WHATSAPP_FROM="whatsapp:+1000"))


def _send(fn, via):
    kwargs = dict(to_phone=PHONE, full_name="Staff Person", username="staff1", password=PASSWORD,
                  hospital_name="H", send_via=via)
    if fn is sms.send_staff_credentials:
        kwargs["role"] = "nurse"
    fn(**kwargs)


@pytest.mark.parametrize("fn", [sms.send_staff_credentials, sms.send_doctor_credentials])
@pytest.mark.parametrize("via", ["sms", "whatsapp"])
@pytest.mark.parametrize("outcome", ["sent", "failed", "not_configured"])
def test_credential_helpers_log_no_phone_or_password(monkeypatch, caplog, fn, via, outcome):
    if outcome == "not_configured":
        monkeypatch.setattr(sms, "settings", SimpleNamespace(
            TWILIO_ACCOUNT_SID=None, TWILIO_AUTH_TOKEN=None, TWILIO_SMS_FROM_NUMBER=None, TWILIO_WHATSAPP_FROM=None))
    else:
        _fake_twilio(monkeypatch, fail=outcome == "failed")
    with caplog.at_level(logging.DEBUG, logger="app.core.sms"):
        _send(fn, via)
    text = caplog.text + "".join(str(r.exc_info) for r in caplog.records if r.exc_info)
    assert caplog.records, "expected a log line"
    assert PHONE not in text and PHONE[-6:] not in text
    assert PASSWORD not in text


def test_mask_phone_keeps_only_last_four_digits():
    assert sms._mask_phone("+919876543210") == "******3210"
    assert sms._mask_phone("") == "<none>"


def test_current_settings_without_twilio_fields_still_log_no_phone(caplog):
    """Production today: Settings lacks TWILIO_* so the helper fails before sending; the log stays clean."""
    with caplog.at_level(logging.DEBUG, logger="app.core.sms"):
        _send(sms.send_staff_credentials, "sms")
    assert caplog.records and PHONE not in caplog.text and PHONE[-6:] not in caplog.text
