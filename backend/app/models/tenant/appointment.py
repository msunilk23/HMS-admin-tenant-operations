from typing import Optional
import uuid
from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

# A-07: booking channel / appointment type. The old ``type`` column (walkin|phone|online)
# is kept for existing clients; it maps to channel + appt_type as below.
APPOINTMENT_CHANNELS = ("desk", "phone", "web", "app", "home")
APPOINTMENT_TYPES = ("opd", "walkin", "home", "tele")
SLOT_KINDS = ("slot", "overflow")
LEGACY_TYPE_MAP = {"walkin": ("desk", "walkin"), "phone": ("phone", "opd"), "online": ("web", "opd")}


def legacy_type_for(channel: str, appt_type: str) -> str:
    """Old ``type`` value for clients that still read it."""
    if appt_type == "walkin":
        return "walkin"
    if channel in ("web", "app"):
        return "online"
    return "phone"


def _default_from_legacy(index: int):
    def default(context) -> str:
        legacy = context.get_current_parameters().get("type") or "walkin"
        return LEGACY_TYPE_MAP.get(legacy, LEGACY_TYPE_MAP["walkin"])[index]
    return default


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Appointment(Base, TimestampMixin):
    __tablename__ = "appointments"
    __table_args__ = (
        CheckConstraint(_in("channel", APPOINTMENT_CHANNELS), name="ck_appointments_channel"),
        CheckConstraint(_in("appt_type", APPOINTMENT_TYPES), name="ck_appointments_appt_type"),
        CheckConstraint(_in("slot_kind", SLOT_KINDS), name="ck_appointments_slot_kind"),
        Index("ix_appointments_held_expiry", "hold_expires_at", postgresql_where=text("status = 'held'"),
              sqlite_where=text("status = 'held'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id"), nullable=False, index=True)
    uhid: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    doctor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("doctors.id"), nullable=False, index=True)
    slot_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="scheduled")
    # status: held | scheduled | confirmed | checked_in | completed | cancelled | no_show
    type: Mapped[str] = mapped_column(String(20), nullable=False, default="walkin")
    # type (legacy): walkin | phone | online — kept for existing clients; see channel/appt_type
    channel: Mapped[str] = mapped_column(String(10), nullable=False, default=_default_from_legacy(0))
    appt_type: Mapped[str] = mapped_column(String(10), nullable=False, default=_default_from_legacy(1))
    slot_kind: Mapped[str] = mapped_column(String(10), nullable=False, default="slot", server_default="slot")
    hold_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    original_slot_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    reminder_day_before_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))    # A-11
    reminder_hours_before_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))  # A-11
    expected_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))  # NULL = on time
    disruption_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        ForeignKey("schedule_disruptions.id", ondelete="SET NULL", name="fk_appointments_disruption"))   # A-12
    # A-12: patient's answer to "doctor unavailable", or how staff resolved it:
    # reschedule | reschedule_no_slot | other_doctor | moved | cancel
    disruption_reply: Mapped[Optional[str]] = mapped_column(String(20))
    disruption_notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    delay_notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))        # throttle
    delay_notified_expected_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[Optional[str]] = mapped_column(Text)
    cancelled_by: Mapped[Optional[uuid.UUID]] = mapped_column()
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    notes: Mapped[Optional[str]] = mapped_column(Text)
    booked_by_user_id: Mapped[Optional[uuid.UUID]] = mapped_column()  # receptionist or patient self
    department_id: Mapped[Optional[uuid.UUID]] = mapped_column(ForeignKey("departments.id"), nullable=True, index=True)
    facility_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("facilities.id"), nullable=False, index=True)


class AppointmentStatusHistory(Base):
    """One row per appointment status change (A-07)."""
    __tablename__ = "appointment_status_history"
    __table_args__ = (
        Index("ix_appointment_status_history_appointment", "appointment_id", "changed_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    appointment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False)
    from_status: Mapped[Optional[str]] = mapped_column(String(20))  # NULL for the initial booking
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column()
    reason: Mapped[Optional[str]] = mapped_column(Text)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                 default=lambda: datetime.now(timezone.utc),
                                                 server_default=func.now())
