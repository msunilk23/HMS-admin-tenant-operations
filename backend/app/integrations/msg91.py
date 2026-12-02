"""MSG91 SMS, OTP and WhatsApp template adapter."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import re
from typing import Any

import httpx

from app.core.sms import _normalise_phone
from app.integrations.messaging import MessagingError, MessagingTimeoutError


class MSG91Error(MessagingError):
    """Safe provider error that never includes credentials, OTPs, or response bodies."""


class MSG91TimeoutError(MSG91Error, MessagingTimeoutError):
    """MSG91 did not respond within the configured request timeout."""


class MSG91ProviderError(MSG91Error):
    """MSG91 returned an unsuccessful response."""


class _MSG91RequestLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = re.sub(
            r"(https://control\.msg91\.com/api/v5/[^\s\"?]+)\?[^\s\"]+",
            r"\1?<redacted>",
            message,
        )
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


logging.getLogger("httpx").addFilter(_MSG91RequestLogFilter())


class Msg91TemplateSending:
    """A-05b: the vendor-neutral ``send_template`` on top of MSG91's WhatsApp and SMS-flow APIs.

    WhatsApp: ``template_ref`` is the approved template name; values fill the body in order, the quick-reply
    payloads and a document header are set per message. SMS: ``template_ref`` is the flow id; values become
    ``var1..varN``.
    """
    provider_name = "msg91"

    async def send_template(self, *, channel: str, to: str, template_ref: str, language: str,
                            values: Sequence[str], button_payloads: Sequence[str] = (),
                            document_url: str | None = None, document_filename: str | None = None) -> dict[str, Any]:
        if channel == "whatsapp":
            result = await self.send_whatsapp_template(
                to=to, template_name=template_ref, language=language, body_values=list(values),
                button_payloads=list(button_payloads), document_url=document_url,
                document_filename=document_filename,
            )
        elif channel == "sms":
            result = await self.send_sms(to=to, template_id=template_ref,
                                         variables={f"var{i}": v for i, v in enumerate(values, start=1)})
        else:
            raise ValueError(f"Unsupported channel: {channel}")
        request_id = result.get("request_id") if isinstance(result, dict) else None
        return {"message_id": str(request_id)} if request_id is not None else {}


class MSG91Provider(Msg91TemplateSending):
    provider_name = "msg91"
    BASE_URL = "https://control.msg91.com/api/v5"

    def __init__(
        self,
        *,
        auth_key: str,
        otp_template_id: str | None = None,
        sms_template_id: str | None = None,
        timeout_seconds: float = 10.0,
        client: httpx.AsyncClient | None = None,
        whatsapp_integrated_number: str | None = None,
    ) -> None:
        if not auth_key.strip():
            raise ValueError("MSG91 auth key is required")
        if timeout_seconds <= 0:
            raise ValueError("MSG91 timeout must be positive")
        self._auth_key = auth_key
        # Defaults from connections saved before template ids moved to Message Templates; normally unset.
        self._otp_template_id = (otp_template_id or "").strip() or None
        self._sms_template_id = (sms_template_id or "").strip() or None
        self._timeout_seconds = timeout_seconds
        self._client = client
        self._whatsapp_number = (whatsapp_integrated_number or "").strip() or None

    async def send_otp(
        self,
        *,
        to: str,
        otp_length: int = 6,
        expiry_minutes: int | None = None,
        otp: str | None = None,
        template_id: str | None = None,
    ) -> dict[str, Any]:
        """Send an OTP with MSG91's OTP template ``template_id`` (from Message Templates), else the connection's
        legacy default. With ``otp`` MSG91 delivers that code (HMS generates and verifies it, A-08);
        without it MSG91 generates one."""
        if otp is not None and not (otp.isdigit() and 4 <= len(otp) <= 10):
            raise ValueError("MSG91 OTP must be 4 to 10 digits")
        if not 4 <= otp_length <= 10:
            raise ValueError("MSG91 OTP length must be between 4 and 10")
        if expiry_minutes is not None and expiry_minutes <= 0:
            raise ValueError("MSG91 OTP expiry must be positive")
        otp_template = (template_id or "").strip() or self._otp_template_id
        if not otp_template:
            raise ValueError("No MSG91 OTP template: add an active MSG91 'otp' SMS template under Message Templates")
        params: dict[str, str | int] = {
            "template_id": otp_template,
            "mobile": _normalise_phone(to),
            "otp_length": otp_length,
        }
        if expiry_minutes is not None:
            params["otp_expiry"] = expiry_minutes
        if otp is not None:
            params["otp"] = otp
            params["otp_length"] = len(otp)
        result = await self._request("POST", "/otp", params=params)
        self._raise_provider_error(result)
        return self._safe_result(result)

    async def verify_otp(self, *, to: str, otp: str) -> bool:
        result = await self._request(
            "GET",
            "/otp/verify",
            params={"mobile": _normalise_phone(to), "otp": otp},
        )
        response_type = str(result.get("type", "")).lower()
        if response_type == "error":
            message = str(result.get("message", "")).lower()
            if any(
                phrase in message
                for phrase in (
                    "invalid otp",
                    "otp not match",
                    "otp did not match",
                    "otp does not match",
                    "otp mismatch",
                    "otp expired",
                    "wrong otp",
                )
            ):
                return False
            raise MSG91ProviderError("MSG91 rejected OTP verification")
        if response_type != "success":
            raise MSG91ProviderError("MSG91 returned an invalid verification response")
        return True

    async def resend_otp(self, *, to: str, retry_type: str = "text") -> dict[str, Any]:
        if retry_type not in {"text", "voice"}:
            raise ValueError("MSG91 retry type must be text or voice")
        result = await self._request(
            "GET",
            "/otp/retry",
            params={"mobile": _normalise_phone(to), "retrytype": retry_type},
        )
        self._raise_provider_error(result)
        return self._safe_result(result)

    async def send_sms(
        self,
        *,
        to: str,
        variables: Mapping[str, str] | None = None,
        template_id: str | None = None,
    ) -> dict[str, Any]:
        """Send an SMS through an approved MSG91 flow (``template_id``, else the connection default)."""
        flow_id = (template_id or "").strip() or self._sms_template_id
        if not flow_id:
            raise ValueError("No MSG91 SMS template given for this message")
        recipient: dict[str, str] = {"mobiles": _normalise_phone(to)}
        if variables:
            for name, value in variables.items():
                if re.fullmatch(r"var\d+", name) is None or not isinstance(value, str):
                    raise ValueError("Invalid MSG91 SMS template variable")
                recipient[name] = value
        result = await self._request(
            "POST",
            "/flow",
            json_body={
                "template_id": flow_id,
                "recipients": [recipient],
            },
        )
        self._raise_provider_error(result)
        return self._safe_result(result)

    async def send_whatsapp_template(
        self,
        *,
        to: str,
        template_name: str,
        language: str,
        body_values: Sequence[str],
        button_payloads: Sequence[str] = (),
        document_url: str | None = None,
        document_filename: str | None = None,
    ) -> dict[str, Any]:
        """Send an approved WhatsApp template (MSG91 bulk outbound API).

        ``body_values`` fill the body placeholders in order; ``button_payloads``
        are the quick-reply payloads returned to the webhook when tapped;
        ``document_url`` fills a document header. Returns ``{"request_id": ...}``.
        """
        if not self._whatsapp_number:
            raise ValueError("MSG91 WhatsApp integrated number is not configured")
        values = [*body_values, *button_payloads, *([document_url] if document_url else [])]
        if not template_name or not all(isinstance(v, str) for v in values):
            raise ValueError("MSG91 WhatsApp template values must be strings")
        components: dict[str, dict[str, str]] = {}
        if document_url:
            components["header_1"] = {"type": "document", "value": document_url,
                                      "filename": document_filename or "document.pdf"}
        for index, value in enumerate(body_values, start=1):
            components[f"body_{index}"] = {"type": "text", "value": value}
        for index, payload in enumerate(button_payloads, start=1):
            components[f"button_{index}"] = {"subtype": "quick_reply", "type": "payload", "value": payload}
        result = await self._request(
            "POST",
            "/whatsapp/whatsapp-outbound-message/bulk/",
            json_body={
                "integrated_number": self._whatsapp_number,
                "content_type": "template",
                "payload": {
                    "messaging_product": "whatsapp",
                    "type": "template",
                    "template": {
                        "name": template_name,
                        "language": {"code": language, "policy": "deterministic"},
                        "namespace": None,
                        "to_and_components": [
                            {"to": [_normalise_phone(to).lstrip("+")], "components": components}
                        ],
                    },
                },
            },
        )
        status = str(result.get("status", result.get("type", ""))).lower()
        if status != "success" or result.get("hasError"):
            raise MSG91ProviderError("MSG91 rejected the WhatsApp request")
        request_id = result.get("request_id")
        if not isinstance(request_id, (str, int)):
            data = result.get("data")
            request_id = data.get("request_id") if isinstance(data, dict) else None
        return {"request_id": str(request_id)} if request_id is not None else {}

    async def send_message(self, *, to: str, body: str, **kwargs: Any) -> dict[str, Any]:
        variables = kwargs.get("variables")
        if variables is None:
            variables = {"var1": body}
        if not isinstance(variables, Mapping) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in variables.items()
        ):
            raise ValueError("MSG91 SMS variables must be a mapping of strings")
        return await self.send_sms(to=to, variables=variables)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.BASE_URL}{path}"
        headers = {"authkey": self._auth_key}
        try:
            if self._client is None:
                async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                    response = await client.request(
                        method,
                        url,
                        params=params,
                        json=json_body,
                        headers=headers,
                    )
            else:
                response = await self._client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=self._timeout_seconds,
                )
        except httpx.TimeoutException:
            raise MSG91TimeoutError("MSG91 request timed out") from None
        except httpx.HTTPError:
            raise MSG91ProviderError("MSG91 request failed") from None

        if not response.is_success:
            raise MSG91ProviderError(f"MSG91 returned HTTP {response.status_code}")
        try:
            result = response.json()
        except ValueError:
            raise MSG91ProviderError("MSG91 returned an invalid response") from None
        if not isinstance(result, dict):
            raise MSG91ProviderError("MSG91 returned an invalid response")
        return result

    @staticmethod
    def _raise_provider_error(result: dict[str, Any]) -> None:
        response_type = str(result.get("type", "")).lower()
        if response_type == "error":
            raise MSG91ProviderError("MSG91 rejected the request")
        if response_type != "success":
            raise MSG91ProviderError("MSG91 returned an invalid response")

    @staticmethod
    def _safe_result(result: dict[str, Any]) -> dict[str, Any]:
        return {
            key: result[key]
            for key in ("type", "request_id")
            if key in result and isinstance(result[key], (str, int, bool))
        }
