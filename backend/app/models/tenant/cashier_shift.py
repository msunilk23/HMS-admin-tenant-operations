"""A-16: a cashier's shift at a facility — opened, collections recorded against it, closed with a count.

``counted`` / ``system_totals`` / ``variance`` are ``{payment_method: "amount"}`` (decimal strings). The expected
cash includes the opening float. A closed shift accepts no payments; only a hospital admin can reopen it, and each
earlier close is kept in ``close_history``.
"""
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Optional

from sqlalchemy import CheckConstraint, DateTime, Index, Numeric, String, Text, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class CashierShift(Base):
    __tablename__ = "cashier_shifts"
    __table_args__ = (
        CheckConstraint("status IN ('OPEN', 'CLOSED')", name="ck_cashier_shifts_status"),
        CheckConstraint("opening_float >= 0", name="ck_cashier_shifts_float"),
        Index("uq_cashier_shifts_one_open_per_user", "user_id", unique=True,
              postgresql_where=text("status = 'OPEN'"), sqlite_where=text("status = 'OPEN'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    user_role: Mapped[str] = mapped_column(String(40), nullable=False)
    facility_id: Mapped[Optional[uuid.UUID]] = mapped_column(nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="OPEN")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    opening_float: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False, default=Decimal("0"))
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_by: Mapped[Optional[uuid.UUID]] = mapped_column(nullable=True)
    counted: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    system_totals: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    variance: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    total_counted: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    total_system: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    total_variance: Mapped[Optional[Decimal]] = mapped_column(Numeric(12, 2), nullable=True)
    remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reopened_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    reopened_by: Mapped[Optional[uuid.UUID]] = mapped_column(nullable=True)
    reopen_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    close_history: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
