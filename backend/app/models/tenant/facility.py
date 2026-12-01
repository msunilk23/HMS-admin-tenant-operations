"""Facilities master (A-06): the sites of a hospital tenant.

Every ``facility_id`` column in the tenant schema references this table. Exactly
one active facility is the default (``is_default``); new records that are not
given a facility (schedules, pharmacy location setup) use it.
"""
import uuid
from typing import Optional

from sqlalchemy import Boolean, CheckConstraint, Index, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TimestampMixin


class Facility(Base, TimestampMixin):
    __tablename__ = "facilities"
    __table_args__ = (
        UniqueConstraint("code", name="uq_facilities_code"),
        CheckConstraint("is_active OR NOT is_default", name="ck_facilities_default_is_active"),
        Index("uq_facilities_single_default", "is_default", unique=True,
              postgresql_where=text("is_default"), sqlite_where=text("is_default")),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    address: Mapped[Optional[str]] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Kolkata",
                                          server_default="Asia/Kolkata")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
