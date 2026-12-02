"""Facilities master admin API (A-06).

``/api/v1/facilities`` — staff can list facilities (e.g. to filter availability);
hospital admins create and update them. Facilities are deactivated, never deleted,
because every ``facility_id`` column references them. Exactly one active facility
is the default; it cannot be deactivated (make another one the default first).
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_role
from app.db.engine import get_session
from app.models.tenant.facility import Facility
from app.schemas.facility import FacilityCreate, FacilityRead, FacilityUpdate
from app.services.audit_service import record_audit

router = APIRouter()
require_facility_admin = require_role("hospital_admin")
require_facility_reader = require_role("hospital_admin", "operations_manager", "receptionist", "doctor", "nurse", "pharmacist",
                                       "lab_technician", "billing_officer")

_FIELDS = ("code", "name", "address", "timezone", "is_active", "is_default")


def _snapshot(f: Facility) -> dict:
    return {field: getattr(f, field) for field in _FIELDS}


async def _clear_default(session: AsyncSession, keep: uuid.UUID) -> None:
    await session.execute(update(Facility).where(Facility.is_default.is_(True), Facility.id != keep)
                          .values(is_default=False))
    await session.flush()


@router.get("", response_model=list[FacilityRead])
async def list_facilities(
    include_inactive: bool = False,
    session: AsyncSession = Depends(get_session),
    current_user: dict = Depends(require_facility_reader),
):
    query = select(Facility).order_by(Facility.is_default.desc(), Facility.code)
    if not include_inactive:
        query = query.where(Facility.is_active.is_(True))
    return list((await session.execute(query)).scalars().all())


@router.post("", response_model=FacilityRead, status_code=status.HTTP_201_CREATED)
async def create_facility(
    payload: FacilityCreate,
    session: AsyncSession = Depends(get_session),
    current_user: dict = Depends(require_facility_admin),
):
    if await session.scalar(select(Facility.id).where(Facility.code == payload.code)):
        raise HTTPException(status_code=409, detail="A facility with this code already exists")
    facility = Facility(id=uuid.uuid4(), is_active=True, **payload.model_dump())
    if facility.is_default:
        await _clear_default(session, keep=facility.id)
    session.add(facility)
    await session.flush()
    record_audit(session, current_user=current_user, action="CREATE", resource_type="facility",
                 resource_id=facility.id, new_value=_snapshot(facility))
    await session.commit()
    await session.refresh(facility)
    return facility


@router.patch("/{facility_id}", response_model=FacilityRead)
async def update_facility(
    facility_id: uuid.UUID,
    payload: FacilityUpdate,
    session: AsyncSession = Depends(get_session),
    current_user: dict = Depends(require_facility_admin),
):
    facility = await session.get(Facility, facility_id, with_for_update=True)
    if facility is None:
        raise HTTPException(status_code=404, detail="Facility not found")
    before = _snapshot(facility)
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("is_default") is False and facility.is_default:
        raise HTTPException(status_code=409, detail="Make another facility the default instead")
    will_be_default = changes.get("is_default", facility.is_default)
    if changes.get("is_active") is False and will_be_default:
        raise HTTPException(status_code=409, detail="The default facility cannot be deactivated")
    if changes.get("is_default") and not changes.get("is_active", facility.is_active):
        raise HTTPException(status_code=409, detail="An inactive facility cannot be the default")
    if changes.get("is_default") and not facility.is_default:
        await _clear_default(session, keep=facility.id)
    for field, value in changes.items():
        setattr(facility, field, value)
    record_audit(session, current_user=current_user, action="UPDATE", resource_type="facility",
                 resource_id=facility.id, old_value=before, new_value=_snapshot(facility))
    await session.commit()
    await session.refresh(facility)
    return facility
