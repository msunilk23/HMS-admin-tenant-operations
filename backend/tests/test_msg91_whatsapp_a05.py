"""A-05 — MSG91 adapter: WhatsApp template send (quick replies, document) and SMS flow by template."""
import json

import httpx
import pytest

from app.integrations.msg91 import MSG91Provider, MSG91ProviderError


def _provider(handler, **kw):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    kw.setdefault("whatsapp_integrated_number", "919800000000")
    return MSG91Provider(auth_key="k-secret", otp_template_id="otp", sms_template_id="default-flow",
                         client=client, **kw), client


@pytest.mark.asyncio
async def test_whatsapp_template_request_shape():
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["headers"] = request.headers
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json={"status": "success", "hasError": False, "request_id": "req-1"})

    provider, client = _provider(handler)
    async with client:
        result = await provider.send_whatsapp_template(
            to="9876543210", template_name="appt_confirmed_wa", language="en",
            body_values=["Asha", "10:00 AM"], button_payloads=["hms:n1:confirm", "hms:n1:cancel"],
            document_url="https://hms.example.test/api/public/v1/documents/t", document_filename="prescription.pdf",
        )

    assert result == {"request_id": "req-1"}
    assert captured["url"] == "https://control.msg91.com/api/v5/whatsapp/whatsapp-outbound-message/bulk/"
    assert captured["headers"]["authkey"] == "k-secret"
    body = captured["body"]
    assert body["integrated_number"] == "919800000000"
    assert body["content_type"] == "template"
    template = body["payload"]["template"]
    assert template["name"] == "appt_confirmed_wa"
    assert template["language"] == {"code": "en", "policy": "deterministic"}
    [recipient] = template["to_and_components"]
    assert recipient["to"] == ["919876543210"]
    assert recipient["components"] == {
        "header_1": {"type": "document", "value": "https://hms.example.test/api/public/v1/documents/t",
                     "filename": "prescription.pdf"},
        "body_1": {"type": "text", "value": "Asha"},
        "body_2": {"type": "text", "value": "10:00 AM"},
        "button_1": {"subtype": "quick_reply", "type": "payload", "value": "hms:n1:confirm"},
        "button_2": {"subtype": "quick_reply", "type": "payload", "value": "hms:n1:cancel"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [
    {"status": "fail", "hasError": True, "errors": "Template not approved"},
    {"status": "success", "hasError": True},
    {"type": "error", "message": "bad"},
])
async def test_whatsapp_rejection_is_a_safe_provider_error(response):
    provider, client = _provider(lambda request: httpx.Response(200, json=response))
    async with client:
        with pytest.raises(MSG91ProviderError) as exc:
            await provider.send_whatsapp_template(to="9876543210", template_name="t", language="en", body_values=[])
    assert "Template not approved" not in str(exc.value)


@pytest.mark.asyncio
async def test_whatsapp_requires_integrated_number():
    provider, client = _provider(lambda request: httpx.Response(200, json={}), whatsapp_integrated_number=None)
    async with client:
        with pytest.raises(ValueError, match="integrated number"):
            await provider.send_whatsapp_template(to="9876543210", template_name="t", language="en", body_values=[])


@pytest.mark.asyncio
async def test_whatsapp_rejects_non_string_values():
    provider, client = _provider(lambda request: httpx.Response(200, json={}))
    async with client:
        with pytest.raises(ValueError):
            await provider.send_whatsapp_template(to="9876543210", template_name="t", language="en", body_values=[5])


@pytest.mark.asyncio
async def test_sms_flow_by_template_id():
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json={"type": "success", "request_id": "sms-9"})

    provider, client = _provider(handler)
    async with client:
        result = await provider.send_sms(to="9876543210", template_id="appt_flow", variables={"var1": "Asha"})

    assert result == {"type": "success", "request_id": "sms-9"}
    assert captured["body"] == {"template_id": "appt_flow", "recipients": [{"mobiles": "+919876543210", "var1": "Asha"}]}


@pytest.mark.asyncio
async def test_sms_without_template_id_keeps_default_flow():
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.read())
        return httpx.Response(200, json={"type": "success"})

    provider, client = _provider(handler)
    async with client:
        await provider.send_sms(to="9876543210")
    assert captured["body"]["template_id"] == "default-flow"


def test_msg91_catalogue_supports_whatsapp_and_webhooks():
    from app.integrations.providers import public_provider_catalogue

    msg91 = next(p for p in public_provider_catalogue() if p["provider_code"] == "msg91")
    assert msg91["supported_channels"] == ["SMS", "WHATSAPP"]
    assert msg91["supports_webhooks"] is True
    assert "whatsapp_integrated_number" in [f["field_code"] for f in msg91["public_fields"]]
    secrets = {f["field_code"]: f for f in msg91["secret_fields"]}
    assert secrets["webhook_secret"]["required"] is False
