"""Schemas for the facilities master (A-06)."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _check_timezone(value: Optional[str]) -> Optional[str]:
    if value is None:
        return value
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown timezone: {value!r}") from None
    return value


class FacilityCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., pattern=r"^[A-Z0-9][A-Z0-9_-]{0,31}$")
    name: str = Field(..., min_length=1, max_length=200)
    address: Optional[str] = Field(None, max_length=1000)
    timezone: str = "Asia/Kolkata"
    is_default: bool = False

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        return _check_timezone(value)


class FacilityUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Optional[str] = Field(None, min_length=1, max_length=200)
    address: Optional[str] = Field(None, max_length=1000)
    timezone: Optional[str] = None
    is_active: Optional[bool] = None
    is_default: Optional[bool] = None

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: Optional[str]) -> Optional[str]:
        return _check_timezone(value)


class FacilityRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    address: Optional[str]
    timezone: str
    is_active: bool
    is_default: bool
    created_at: datetime
    updated_at: datetime
