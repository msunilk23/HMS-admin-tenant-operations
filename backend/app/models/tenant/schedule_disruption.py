"""Doctor disruptions (A-12): a delay, a blocked period or leave affecting booked appointments."""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

DISRUPTION_TYPES = ("delay", "block", "leave")


class ScheduleDisruption(Base, TimestampMixin):
    __tablename__ = "schedule_disruptions"
    __table_args__ = (
        CheckConstraint("disruption_type IN ('delay', 'block', 'leave')", name="ck_schedule_disruptions_type"),
        CheckConstraint("end_at > start_at", name="ck_schedule_disruptions_period"),
        CheckConstraint("(disruption_type = 'delay') = (delay_minutes IS NOT NULL)",
                        name="ck_schedule_disruptions_delay_minutes"),
        Index("ix_schedule_disruptions_doctor_period", "doctor_id", "start_at", "end_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    doctor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("doctors.id"), nullable=False)
    facility_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("facilities.id"), nullable=False, index=True)
    disruption_type: Mapped[str] = mapped_column(String(10), nullable=False)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    delay_minutes: Mapped[Optional[int]] = mapped_column(Integer)
    reason_internal: Mapped[Optional[str]] = mapped_column(Text)              # staff only, never sent to patients
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column()
    schedule_exception_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("doctor_schedule_exceptions.id", ondelete="SET NULL"))      # block / leave
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    cancelled_by: Mapped[Optional[uuid.UUID]] = mapped_column()
