"""Patient OTP login and field-staff device binding (A-08). Tenant schema."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import DateTime, Index, Integer, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class PatientOtpChallenge(Base):
    """One OTP sent to a phone. The code is stored only as an HMAC; the encrypted copy the
    worker needs to send it is erased as soon as it was handed to MSG91."""
    __tablename__ = "patient_otp_challenges"
    __table_args__ = (Index("ix_patient_otp_challenges_phone_created", "phone", "created_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    phone: Mapped[str] = mapped_column(String(15), nullable=False)          # normalised 10-digit number
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    code_ciphertext: Mapped[Optional[str]] = mapped_column(Text)            # erased after sending
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    send_error: Mapped[Optional[str]] = mapped_column(String(200))
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now,
                                                 server_default=func.now())


class PatientSession(Base):
    """A signed-in phone. Refresh tokens rotate: only ``refresh_jti`` is valid; presenting an
    older refresh token revokes the session (token theft)."""
    __tablename__ = "patient_sessions"
    __table_args__ = (Index("ix_patient_sessions_phone", "phone"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    phone: Mapped[str] = mapped_column(String(15), nullable=False)
    refresh_jti: Mapped[str] = mapped_column(String(32), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now,
                                                 server_default=func.now())
    last_refreshed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class FieldStaffDevice(Base):
    """The one device a field-staff user may sign in from. Registered at first login; a hospital
    admin releases it (``released_at``) so the user can register a new device."""
    __tablename__ = "field_staff_devices"
    __table_args__ = (
        Index("uq_field_staff_devices_active_user", "user_id", unique=True,
              postgresql_where=text("released_at IS NULL"), sqlite_where=text("released_at IS NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)   # public.users.id
    device_hash: Mapped[str] = mapped_column(String(64), nullable=False)    # sha256 of the device id
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now,
                                                    server_default=func.now())
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    released_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))
    released_by: Mapped[Optional[uuid.UUID]] = mapped_column()
