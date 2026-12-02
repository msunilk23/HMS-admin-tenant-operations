"""Schemas for doctor disruptions (A-12)."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

DisruptionType = Literal["delay", "block", "leave"]


class DisruptionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doctor_id: uuid.UUID
    disruption_type: DisruptionType
    start_at: datetime
    end_at: datetime
    delay_minutes: Optional[int] = Field(None, ge=1, le=600)        # delay only
    reason_internal: Optional[str] = Field(None, max_length=500)     # staff only, never sent to patients
    facility_id: Optional[uuid.UUID] = None                          # default facility when omitted

    @model_validator(mode="after")
    def _check(self) -> "DisruptionCreate":
        if self.end_at <= self.start_at:
            raise ValueError("end_at must be after start_at")
        if self.disruption_type == "delay" and self.delay_minutes is None:
            raise ValueError("a delay needs delay_minutes")
        if self.disruption_type != "delay" and self.delay_minutes is not None:
            raise ValueError("delay_minutes is only for a delay")
        return self


class DisruptionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    doctor_id: uuid.UUID
    facility_id: uuid.UUID
    disruption_type: str
    start_at: datetime
    end_at: datetime
    delay_minutes: Optional[int]
    reason_internal: Optional[str]
    created_by: Optional[uuid.UUID]
    schedule_exception_id: Optional[uuid.UUID]
    cancelled_at: Optional[datetime]
    created_at: datetime
    doctor_name: Optional[str] = None
    affected_count: int = 0


class AffectedAppointment(BaseModel):
    """One appointment in a disruption's window, for the front-desk screen."""
    appointment_id: uuid.UUID
    patient_id: uuid.UUID
    patient_name: str
    uhid: str
    slot_time: datetime
    expected_time: Optional[datetime]
    status: str
    checked_in: bool
    notified: bool
    reply: Optional[str]          # reschedule | reschedule_no_slot | other_doctor | moved | cancel


class DisruptionPreview(BaseModel):
    checked_in: list[AffectedAppointment]
    not_arrived: list[AffectedAppointment]


class BulkAction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["reschedule", "cancel"]
    appointment_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=200)


class BulkFailure(BaseModel):
    appointment_id: uuid.UUID
    reason: str


class BulkResult(BaseModel):
    done: list[uuid.UUID]
    failed: list[BulkFailure]


class Alternative(BaseModel):
    doctor_id: uuid.UUID
    doctor_name: str
    slot_time: datetime


class MoveAppointment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doctor_id: uuid.UUID
    slot_time: datetime
