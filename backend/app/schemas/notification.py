"""Schemas for the notification template registry (A-05; vendor-neutral since A-05b).

A template belongs to one vendor (``provider``: msg91 | twilio) and points at that vendor's approved
template (``provider_template_ref``):

* MSG91 — SMS: flow id; WhatsApp: template name;
* Twilio — Content SID (``HX`` + 32 hex characters), for WhatsApp and SMS.

The pre-A-05b fields ``msg91_template_id`` (SMS) and ``whatsapp_template_name`` (WhatsApp) are still
accepted and mean ``provider=msg91`` with that ref; reads return them for MSG91 templates.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

_NAME = r"^[a-z][a-z0-9_]{0,63}$"
_REF_PATTERNS = {"twilio": re.compile(r"^HX[0-9a-fA-F]{32}$")}
Provider = Literal["msg91", "twilio"]


class _TemplateFields(BaseModel):
    language: str = Field("en", pattern=r"^[a-z]{2}(_[A-Z]{2})?$")
    provider: Optional[Provider] = None                 # default msg91
    provider_template_ref: Optional[str] = Field(None, min_length=1, max_length=100)
    dlt_template_id: Optional[str] = Field(None, pattern=r"^\d{6,30}$")   # Indian SMS DLT registration
    msg91_template_id: Optional[str] = Field(None, min_length=1, max_length=100)        # legacy (SMS)
    whatsapp_template_name: Optional[str] = Field(None, min_length=1, max_length=100)   # legacy (WhatsApp)
    variables: list[str] = Field(default_factory=list, max_length=20)
    buttons: list[str] = Field(default_factory=list, max_length=3)       # WhatsApp allows 3 quick replies
    has_document: bool = False
    is_active: bool = True


class NotificationTemplateCreate(_TemplateFields):
    template_key: str = Field(..., pattern=_NAME)
    channel: Literal["whatsapp", "sms"]

    @model_validator(mode="after")
    def _check(self) -> "NotificationTemplateCreate":
        for name in [*self.variables, *self.buttons]:
            if not re.match(_NAME, name):
                raise ValueError(f"invalid variable or button code: {name!r}")
        if len(set(self.variables)) != len(self.variables) or len(set(self.buttons)) != len(self.buttons):
            raise ValueError("variables and buttons must be unique")

        legacy = self.msg91_template_id if self.channel == "sms" else self.whatsapp_template_name
        if legacy is not None:
            if self.provider not in (None, "msg91"):
                raise ValueError("msg91_template_id / whatsapp_template_name are MSG91 fields")
            if self.provider_template_ref is not None and self.provider_template_ref != legacy:
                raise ValueError("give either provider_template_ref or the MSG91 field, not both")
            self.provider_template_ref = legacy
        self.provider = self.provider or "msg91"
        self.msg91_template_id = self.whatsapp_template_name = None
        if not self.provider_template_ref:
            what = {("msg91", "sms"): "the MSG91 flow ID", ("msg91", "whatsapp"): "the WhatsApp template name"}
            raise ValueError(f"provider_template_ref is required "
                             f"({what.get((self.provider, self.channel), 'the Twilio Content SID')})")
        pattern = _REF_PATTERNS.get(self.provider)
        if pattern is not None and not pattern.match(self.provider_template_ref):
            raise ValueError("a Twilio template needs its Content SID (HX followed by 32 hex characters)")
        if self.channel == "sms" and (self.buttons or self.has_document):
            raise ValueError("SMS templates cannot have buttons or a document")
        return self

    def row_values(self) -> dict:
        """Column values for a ``NotificationTemplate`` (legacy aliases resolved)."""
        return self.model_dump(exclude={"msg91_template_id", "whatsapp_template_name"})


class NotificationTemplateUpdate(BaseModel):
    """Partial update; the result is re-validated as a whole."""
    language: Optional[str] = None
    provider: Optional[Provider] = None
    provider_template_ref: Optional[str] = None
    dlt_template_id: Optional[str] = None
    msg91_template_id: Optional[str] = None
    whatsapp_template_name: Optional[str] = None
    variables: Optional[list[str]] = None
    buttons: Optional[list[str]] = None
    has_document: Optional[bool] = None
    is_active: Optional[bool] = None


class NotificationTemplateRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    template_key: str
    channel: str
    language: str
    provider: str
    provider_template_ref: str
    dlt_template_id: Optional[str] = None
    msg91_template_id: Optional[str] = None          # MSG91 SMS templates only (pre-A-05b readers)
    whatsapp_template_name: Optional[str] = None     # MSG91 WhatsApp templates only (pre-A-05b readers)
    variables: list[str]
    buttons: list[str]
    has_document: bool
    is_active: bool
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _legacy_fields(self) -> "NotificationTemplateRead":
        msg91 = self.provider == "msg91"
        self.msg91_template_id = self.provider_template_ref if msg91 and self.channel == "sms" else None
        self.whatsapp_template_name = self.provider_template_ref if msg91 and self.channel == "whatsapp" else None
        return self


class TemplateKeyRead(BaseModel):
    """A template key HMS sends, with the variables a registered template must take (in any order)."""
    template_key: str
    description: str
    variables: list[str]
    channels: list[str]
