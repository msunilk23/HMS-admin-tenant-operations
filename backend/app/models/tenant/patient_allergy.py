"""Structured patient allergies (A-17) and per-hospital settings."""
import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin

ALLERGY_TYPES = ("drug", "food", "other")
ALLERGY_SEVERITIES = ("mild", "moderate", "severe", "unknown")


class PatientAllergy(Base, TimestampMixin):
    __tablename__ = "patient_allergies"
    __table_args__ = (
        CheckConstraint("allergy_type IN ('drug', 'food', 'other')", name="ck_patient_allergies_type"),
        CheckConstraint("severity IN ('mild', 'moderate', 'severe', 'unknown')", name="ck_patient_allergies_severity"),
        Index("uq_patient_allergies_active", "patient_id", text("lower(allergen)"), unique=True,
              postgresql_where=text("is_active"), sqlite_where=text("is_active")),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    patient_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("patients.id"), nullable=False, index=True)
    allergen: Mapped[str] = mapped_column(String(200), nullable=False)
    allergy_type: Mapped[str] = mapped_column(String(10), nullable=False, default="other")
    reaction: Mapped[Optional[str]] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(10), nullable=False, default="unknown")
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")  # manual | vitals
    recorded_by: Mapped[Optional[uuid.UUID]] = mapped_column(nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    inactivated_by: Mapped[Optional[uuid.UUID]] = mapped_column(nullable=True)
    inactivated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    inactivation_reason: Mapped[Optional[str]] = mapped_column(Text)


class HospitalSetting(Base):
    """Per-hospital key/value settings (tenant schema)."""

    __tablename__ = "hospital_settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[Any] = mapped_column(JSONB, nullable=False)
    updated_by: Mapped[Optional[uuid.UUID]] = mapped_column(nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now(), nullable=False)
