import uuid
from datetime import date, time
from typing import Optional

from sqlalchemy import Boolean, CheckConstraint, Date, ForeignKey, Integer, String, Text, Time, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class DoctorSchedule(Base, TimestampMixin):
    __tablename__ = "doctor_schedules"
    __table_args__ = (
        CheckConstraint("overflow_capacity >= 0", name="ck_doctor_schedules_overflow_capacity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    doctor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("doctors.id"), nullable=False, index=True)
    department_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("departments.id"), nullable=True, index=True)
    facility_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("facilities.id"), nullable=False, index=True)
    weekday: Mapped[int] = mapped_column(Integer, nullable=False)  # 0=Mon ... 6=Sun
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    slot_duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=15)
    capacity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # A-09: walk-ins this session takes beyond its slots (appointments.slot_kind = 'overflow').
    overflow_capacity: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    effective_from: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    effective_to: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    room: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    appointment_type: Mapped[Optional[str]] = mapped_column(String(30), nullable=True, default="consultation")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
