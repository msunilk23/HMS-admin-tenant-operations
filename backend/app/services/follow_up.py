"""Free follow-up rule (A-17).

Each doctor has a window (``free_follow_up_days``) and a number of free revisits (``free_follow_up_visits``).
A revisit to the same doctor within the window of the patient's last *paid* visit (a visit that was not itself a
free follow-up) is free, until that visit's free revisits are used up. Check-in applies the rule on the server:
reception no longer decides it.

The paid visit row is locked while its free revisits are counted, so two check-ins at the same moment cannot both
use the last free revisit.
"""
from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.engine import tenant_schema_var
from app.models.tenant.doctor import Doctor
from app.models.tenant.visit import Visit, VisitStatus
from app.services.doctor_availability_service import tenant_timezone


@dataclass
class FollowUpDecision:
    eligible: bool
    reason: str
    window_days: int = 0
    free_visits: int = 0
    used: int = 0
    index_visit_id: Optional[uuid.UUID] = None
    index_visit_date: Optional[date] = None
    days_since: Optional[int] = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class FollowUpNotEligible(ValueError):
    """Reception asked for a free follow-up the doctor's rule does not allow."""


async def _local_date(session: AsyncSession, moment: datetime) -> date:
    _, tz = await tenant_timezone(session, tenant_schema_var.get())
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(tz).date()


async def evaluate(session: AsyncSession, patient_id: uuid.UUID, doctor: Doctor | None, *,
                   now: datetime | None = None, lock: bool = False,
                   exclude_visit_id: uuid.UUID | None = None) -> FollowUpDecision:
    """Whether a new visit of ``patient_id`` to ``doctor`` now is a free follow-up."""
    if doctor is None:
        return FollowUpDecision(False, "No doctor selected")
    days, visits = int(doctor.free_follow_up_days or 0), int(doctor.free_follow_up_visits or 0)
    if days <= 0 or visits <= 0:
        return FollowUpDecision(False, "This doctor has no free follow-up", days, visits)

    stmt = (select(Visit)
            .where(Visit.patient_id == patient_id, Visit.doctor_id == doctor.id,
                   Visit.follow_up_of_visit_id.is_(None), Visit.status != VisitStatus.CANCELLED.value)
            .order_by(Visit.created_at.desc()).limit(1))
    if exclude_visit_id is not None:
        stmt = stmt.where(Visit.id != exclude_visit_id)
    if lock:
        stmt = stmt.with_for_update()
    index = await session.scalar(stmt)
    if index is None:
        return FollowUpDecision(False, "No earlier paid visit with this doctor", days, visits)

    now = now or datetime.now(timezone.utc)
    index_date = await _local_date(session, index.created_at or now)
    since = ((await _local_date(session, now)) - index_date).days
    used = int(await session.scalar(select(func.count()).select_from(Visit).where(
        Visit.follow_up_of_visit_id == index.id, Visit.status != VisitStatus.CANCELLED.value)) or 0)
    base = dict(window_days=days, free_visits=visits, used=used, index_visit_id=index.id,
                index_visit_date=index_date, days_since=since)
    if since > days:
        return FollowUpDecision(False, f"Last paid visit was {since} days ago (free within {days})", **base)
    if used >= visits:
        return FollowUpDecision(False, "Free follow-ups for the last paid visit are used up", **base)
    return FollowUpDecision(True, f"Free follow-up within {days} days of the visit on {index_date.isoformat()}",
                            **base)


async def apply_at_check_in(session: AsyncSession, patient_id: uuid.UUID, doctor: Doctor | None, *,
                            requested: bool, now: datetime | None = None) -> FollowUpDecision:
    """Decide the fee waiver for a check-in. ``requested`` (the old client flag) can no longer force a waiver."""
    decision = await evaluate(session, patient_id, doctor, now=now, lock=True)
    if requested and not decision.eligible:
        raise FollowUpNotEligible(f"Not eligible for a free follow-up: {decision.reason}")
    return decision
