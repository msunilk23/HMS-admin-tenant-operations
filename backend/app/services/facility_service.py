"""Facility lookups shared by the API (A-06)."""
from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant.facility import Facility


class FacilityError(ValueError):
    """The facility is unknown, inactive, or no default facility exists."""


async def default_facility(session: AsyncSession) -> Optional[Facility]:
    return await session.scalar(select(Facility).where(Facility.is_default.is_(True), Facility.is_active.is_(True)))


async def resolve_facility_id(session: AsyncSession, facility_id: Optional[uuid.UUID]) -> uuid.UUID:
    """``facility_id`` if it is an active facility; the default facility when None."""
    if facility_id is None:
        facility = await default_facility(session)
        if facility is None:
            raise FacilityError("No default facility is configured")
        return facility.id
    facility = await session.get(Facility, facility_id)
    if facility is None or not facility.is_active:
        raise FacilityError("Unknown or inactive facility")
    return facility.id
