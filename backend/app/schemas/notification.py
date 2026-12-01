"""Schemas for the notification template registry (A-05)."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

_NAME = r"^[a-z][a-z0-9_]{0,63}$"


class _TemplateFields(BaseModel):
    language: str = Field("en", pattern=r"^[a-z]{2}(_[A-Z]{2})?$")
    msg91_template_id: Optional[str] = Field(None, min_length=1, max_length=100)
    whatsapp_template_name: Optional[str] = Field(None, min_length=1, max_length=100)
    variables: list[str] = Field(default_factory=list, max_length=20)
    buttons: list[str] = Field(default_factory=list, max_length=3)       # WhatsApp allows 3 quick replies
    has_document: bool = False
    is_active: bool = True


class NotificationTemplateCreate(_TemplateFields):
    template_key: str = Field(..., pattern=_NAME)
    channel: Literal["whatsapp", "sms"]

    @model_validator(mode="after")
    def _check(self) -> "NotificationTemplateCreate":
        import re

        for name in [*self.variables, *self.buttons]:
            if not re.match(_NAME, name):
                raise ValueError(f"invalid variable or button code: {name!r}")
        if len(set(self.variables)) != len(self.variables) or len(set(self.buttons)) != len(self.buttons):
            raise ValueError("variables and buttons must be unique")
        if self.channel == "sms":
            if not self.msg91_template_id:
                raise ValueError("an SMS template needs msg91_template_id (the MSG91 flow ID)")
            if self.buttons or self.has_document:
                raise ValueError("SMS templates cannot have buttons or a document")
        if self.channel == "whatsapp" and not self.whatsapp_template_name:
            raise ValueError("a WhatsApp template needs whatsapp_template_name")
        return self


class NotificationTemplateUpdate(BaseModel):
    """Partial update; the result is re-validated as a whole."""
    language: Optional[str] = None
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
    msg91_template_id: Optional[str]
    whatsapp_template_name: Optional[str]
    variables: list[str]
    buttons: list[str]
    has_document: bool
    is_active: bool
    created_at: datetime
    updated_at: datetime
