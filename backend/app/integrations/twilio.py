"""Twilio messaging adapter (A-05b) — async, REST over httpx (no synchronous Twilio client).

Templates are Twilio Content templates (``ContentSid`` ``HX…``) for WhatsApp and SMS; values are passed
as ``ContentVariables`` ``{"1": …, "2": …}`` in the template's variable order. A WhatsApp template with a
media header takes the document URL as its last variable. Quick-reply buttons are defined in the Content
template itself (Twilio does not take per-message payloads), so ``button_payloads`` is ignored here.

Twilio has no OTP product in this adapter: the patient OTP is sent with the tenant's ``otp`` template.
Delivery reports come back to ``StatusCallback`` and are verified with :func:`twilio_signature`.
Errors never include phone numbers or Twilio's response text (which echoes them).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from app.core.sms import _normalise_phone
from app.integrations.messaging import MessagingError, MessagingTimeoutError


class TwilioError(MessagingError):
    """Safe Twilio error (no phone numbers, codes or response bodies)."""


class TwilioTimeoutError(TwilioError, MessagingTimeoutError):
    """Twilio did not answer in time."""


class TwilioProviderError(TwilioError):
    """Twilio refused the request."""


def twilio_signature(auth_token: str, url: str, params: Mapping[str, str]) -> str:
    """``X-Twilio-Signature`` for a form POST: base64(HMAC-SHA1(auth token, url + sorted key/value pairs))."""
    payload = url + "".join(f"{key}{params[key]}" for key in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


class TwilioMessagingProvider:
    provider_name = "twilio"
    BASE_URL = "https://api.twilio.com/2010-04-01"

    def __init__(
        self,
        *,
        account_sid: str,
        api_key_sid: str,
        api_key_secret: str,
        sms_from: str | None = None,
        messaging_service_sid: str | None = None,
        whatsapp_from: str | None = None,
        status_callback_url: str | None = None,
        timeout_seconds: float = 10.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not (account_sid.strip() and api_key_sid.strip() and api_key_secret.strip()):
            raise ValueError("Twilio account SID, API key SID and API key secret are required")
        self._account_sid = account_sid.strip()
        self._auth = (api_key_sid.strip(), api_key_secret)
        self._sms_from = (sms_from or "").strip() or None
        self._messaging_service_sid = (messaging_service_sid or "").strip() or None
        self._whatsapp_from = (whatsapp_from or "").strip() or None
        self.status_callback_url = status_callback_url
        self._timeout_seconds = timeout_seconds
        self._client = client

    async def send_template(self, *, channel: str, to: str, template_ref: str, language: str,
                            values: Sequence[str], button_payloads: Sequence[str] = (),
                            document_url: str | None = None, document_filename: str | None = None) -> dict[str, Any]:
        variables = [*values, *([document_url] if document_url else [])]
        if not all(isinstance(v, str) for v in variables):
            raise ValueError("Twilio template values must be strings")
        form: dict[str, str] = {
            "ContentSid": template_ref,
            "ContentVariables": json.dumps({str(i): v for i, v in enumerate(variables, start=1)}),
        }
        recipient = _normalise_phone(to)
        if channel == "whatsapp":
            if not self._whatsapp_from:
                raise ValueError("Twilio WhatsApp sender is not configured")
            form["To"], form["From"] = f"whatsapp:{recipient}", f"whatsapp:{_normalise_phone(self._whatsapp_from)}"
        elif channel == "sms":
            form["To"] = recipient
            if self._messaging_service_sid:
                form["MessagingServiceSid"] = self._messaging_service_sid
            elif self._sms_from:
                form["From"] = self._sms_from
            else:
                raise ValueError("Twilio SMS sender is not configured")
        else:
            raise ValueError(f"Unsupported channel: {channel}")
        if self.status_callback_url:
            form["StatusCallback"] = self.status_callback_url
        result = await self._post(f"/Accounts/{self._account_sid}/Messages.json", form)
        sid = result.get("sid")
        return {"message_id": str(sid)} if isinstance(sid, str) and sid else {}

    async def _post(self, path: str, form: dict[str, str]) -> dict[str, Any]:
        url = f"{self.BASE_URL}{path}"
        try:
            if self._client is None:
                async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                    response = await client.post(url, data=form, auth=self._auth)
            else:
                response = await self._client.post(url, data=form, auth=self._auth, timeout=self._timeout_seconds)
        except httpx.TimeoutException:
            raise TwilioTimeoutError("Twilio request timed out") from None
        except httpx.HTTPError:
            raise TwilioProviderError("Twilio request failed") from None
        if not response.is_success:
            code = None
            try:
                body = response.json()
                code = body.get("code") if isinstance(body, dict) else None
            except ValueError:
                pass
            suffix = f" (error {code})" if isinstance(code, int) else ""
            raise TwilioProviderError(f"Twilio returned HTTP {response.status_code}{suffix}")
        try:
            result = response.json()
        except ValueError:
            raise TwilioProviderError("Twilio returned an invalid response") from None
        if not isinstance(result, dict):
            raise TwilioProviderError("Twilio returned an invalid response")
        return result
