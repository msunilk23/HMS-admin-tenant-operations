"""Service/tariff master admin API (A-13).

``/api/v1/tariff`` — rate plans, services and their dated prices, and a price quote.

* Reading (lists, quote): hospital admin, receptionist, billing officer. Not the operations manager, who sees
  no billing figures (A-12b).
* Writing: hospital admin only. Every write is audited. Prices are never edited in place: a new period is
  added (overlaps refused) and an existing one can only be given an end date, so past bills stay explainable.
* Consultation services for doctors and lab services for Lab Test Master rows are created and kept in step
  by those masters (``app.services.tariff.sync_*``); they cannot be created or relinked here.
"""
from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import require_role
from app.db.engine import get_session
from app.models.tenant.facility import Facility
from app.models.tenant.tariff import RatePlan, Service, ServicePrice
from app.schemas.tariff import (
    PriceQuoteRead,
    RatePlanCreate,
    RatePlanRead,
    RatePlanUpdate,
    ServiceCreate,
    ServicePriceCreate,
    ServicePriceEnd,
    ServicePriceRead,
    ServiceRead,
    ServiceUpdate,
)
from app.services import tariff
from app.services.appointment_status import actor_id
from app.services.audit_service import record_audit

router = APIRouter()

READ_ROLES = ("hospital_admin", "receptionist", "billing_officer")
WRITE_ROLES = ("hospital_admin",)
require_reader = require_role(*READ_ROLES)
require_writer = require_role(*WRITE_ROLES)


def _json(value):
    return value if value is None or isinstance(value, (bool, int, str)) else str(value)


def _snapshot(obj, fields: tuple[str, ...]) -> dict:
    return {f: _json(getattr(obj, f)) for f in fields}


_PLAN_FIELDS = ("code", "name", "plan_type", "is_default", "is_active", "notes")
_SERVICE_FIELDS = ("code", "name", "category", "sac_hsn", "gst_rate", "is_active")
_PRICE_FIELDS = ("service_id", "rate_plan_id", "facility_id", "price", "effective_from", "effective_to")


async def _commit_or_409(session: AsyncSession, detail: str) -> None:
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(status_code=409, detail=detail) from exc


# ── rate plans ────────────────────────────────────────────────────────────────

@router.get("/rate-plans", response_model=list[RatePlanRead])
async def list_rate_plans(
    include_inactive: bool = False,
    session: AsyncSession = Depends(get_session),
    _: dict = Depends(require_reader),
):
    stmt = select(RatePlan)
    if not include_inactive:
        stmt = stmt.where(RatePlan.is_active.is_(True))
    return (await session.execute(stmt.order_by(RatePlan.is_default.desc(), RatePlan.name))).scalars().all()


@router.post("/rate-plans", response_model=RatePlanRead, status_code=status.HTTP_201_CREATED)
async def create_rate_plan(
    payload: RatePlanCreate,
    session: AsyncSession = Depends(get_session),
    current_user: dict = Depends(require_writer),
):
    plan = RatePlan(id=uuid.uuid4(), code=payload.code.strip().upper(), name=payload.name.strip(),
                    plan_type=payload.plan_type, notes=payload.notes, is_default=False, is_active=True)
    session.add(plan)
    record_audit(session, current_user=current_user, action="CREATE", resource_type="rate_plan",
                 resource_id=plan.id, new_value=_snapshot(plan, _PLAN_FIELDS))
    await _commit_or_409(session, "Rate plan code already exists")
    return plan


@router.patch("/rate-plans/{plan_id}", response_model=RatePlanRead)
async def update_rate_plan(
    plan_id: uuid.UUID,
    payload: RatePlanUpdate,
    session: AsyncSession = Depends(get_session),
    current_user: dict = Depends(require_writer),
):
    plan = await session.get(RatePlan, plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="Rate plan not found")
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("is_active") is False and plan.is_default:
        raise HTTPException(status_code=422, detail="The default rate plan cannot be deactivated")
    old = _snapshot(plan, _PLAN_FIELDS)
    for field, value in changes.items():
        if value is not None or field == "notes":
            setattr(plan, field, value.strip() if isinstance(value, str) else value)
    record_audit(session, current_user=current_user, action="UPDATE", resource_type="rate_plan",
                 resource_id=plan.id, old_value=old, new_value=_snapshot(plan, _PLAN_FIELDS))
    await session.commit()
    return plan


# ── services ──────────────────────────────────────────────────────────────────

@router.get("/services", response_model=list[ServiceRead])
async def list_services(
    q: str = Query("", max_length=100),
    category: Optional[str] = Query(None, max_length=20),
    include_inactive: bool = False,
    limit: int = Query(100, ge=1, le=500),
    session: AsyncSession = Depends(get_session),
    _: dict = Depends(require_reader),
):
    stmt = select(Service)
    if not include_inactive:
        stmt = stmt.where(Service.is_active.is_(True))
    if category:
        stmt = stmt.where(Service.category == category)
    if q.strip():
        like = f"%{q.strip()}%"
        stmt = stmt.where(or_(Service.code.ilike(like), Service.name.ilike(like)))
    return (await session.execute(stmt.order_by(Service.category, Service.name).limit(limit))).scalars().all()


@router.post("/services", response_model=ServiceRead, status_code=status.HTTP_201_CREATED)
async def create_service(
    payload: ServiceCreate,
    session: AsyncSession = Depends(get_session),
    current_user: dict = Depends(require_writer),
):
    service = Service(id=uuid.uuid4(), code=payload.code.strip().upper(), name=payload.name.strip(),
                      category=payload.category, sac_hsn=(payload.sac_hsn or "").strip() or None,
                      gst_rate=payload.gst_rate, is_active=True)
    session.add(service)
    record_audit(session, current_user=current_user, action="CREATE", resource_type="service",
                 resource_id=service.id, new_value=_snapshot(service, _SERVICE_FIELDS))
    await _commit_or_409(session, "Service code already exists")
    return service


@router.patch("/services/{service_id}", response_model=ServiceRead)
async def update_service(
    service_id: uuid.UUID,
    payload: ServiceUpdate,
    session: AsyncSession = Depends(get_session),
    current_user: dict = Depends(require_writer),
):
    service = await session.get(Service, service_id)
    if service is None:
        raise HTTPException(status_code=404, detail="Service not found")
    changes = payload.model_dump(exclude_unset=True)
    if (service.doctor_id or service.lab_test_id) and ("is_active" in changes or "name" in changes):
        raise HTTPException(status_code=422,
                            detail="Name and status of this service follow its doctor or lab test")
    old = _snapshot(service, _SERVICE_FIELDS)
    for field, value in changes.items():
        if field == "sac_hsn":
            value = (value or "").strip() or None
        elif value is None:
            continue
        setattr(service, field, value.strip() if isinstance(value, str) else value)
    record_audit(session, current_user=current_user, action="UPDATE", resource_type="service",
                 resource_id=service.id, old_value=old, new_value=_snapshot(service, _SERVICE_FIELDS))
    await session.commit()
    return service


# ── prices ────────────────────────────────────────────────────────────────────

@router.get("/services/{service_id}/prices", response_model=list[ServicePriceRead])
async def list_service_prices(
    service_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    _: dict = Depends(require_reader),
):
    if await session.get(Service, service_id) is None:
        raise HTTPException(status_code=404, detail="Service not found")
    return (await session.execute(select(ServicePrice).where(ServicePrice.service_id == service_id).order_by(
        ServicePrice.rate_plan_id, ServicePrice.facility_id, ServicePrice.effective_from))).scalars().all()


@router.post("/services/{service_id}/prices", response_model=ServicePriceRead, status_code=status.HTTP_201_CREATED)
async def add_service_price(
    service_id: uuid.UUID,
    payload: ServicePriceCreate,
    session: AsyncSession = Depends(get_session),
    current_user: dict = Depends(require_writer),
):
    service = await session.get(Service, service_id)
    if service is None:
        raise HTTPException(status_code=404, detail="Service not found")
    await tariff.require_assignable_plan(session, payload.rate_plan_id)
    if payload.facility_id is not None and await session.get(Facility, payload.facility_id) is None:
        raise HTTPException(status_code=422, detail="Facility not found")
    row = await tariff.add_price(session, service, rate_plan_id=payload.rate_plan_id,
                                 facility_id=payload.facility_id, price=payload.price,
                                 effective_from=payload.effective_from, effective_to=payload.effective_to,
                                 created_by=actor_id(current_user))
    record_audit(session, current_user=current_user, action="CREATE", resource_type="service_price",
                 resource_id=row.id, new_value=_snapshot(row, _PRICE_FIELDS))
    await session.commit()
    return row


@router.post("/prices/{price_id}/end", response_model=ServicePriceRead)
async def end_service_price(
    price_id: uuid.UUID,
    payload: ServicePriceEnd,
    session: AsyncSession = Depends(get_session),
    current_user: dict = Depends(require_writer),
):
    """Give a price period an end date (the only change allowed to an existing price)."""
    row = await session.get(ServicePrice, price_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Price not found")
    if payload.effective_to < row.effective_from:
        raise HTTPException(status_code=422, detail="effective_to is before effective_from")
    if row.effective_to is not None and payload.effective_to > row.effective_to:
        raise HTTPException(status_code=422, detail="A price period can only be shortened")
    old = _snapshot(row, _PRICE_FIELDS)
    row.effective_to = payload.effective_to
    record_audit(session, current_user=current_user, action="UPDATE", resource_type="service_price",
                 resource_id=row.id, old_value=old, new_value=_snapshot(row, _PRICE_FIELDS))
    await session.commit()
    return row


@router.get("/price", response_model=PriceQuoteRead)
async def price_quote(
    service_id: uuid.UUID,
    rate_plan_id: Optional[uuid.UUID] = None,
    facility_id: Optional[uuid.UUID] = None,
    on: Optional[date] = None,
    session: AsyncSession = Depends(get_session),
    current_user: dict = Depends(require_reader),
):
    """Price of a service under a plan on a date (default: today, tenant time), with general-plan fallback."""
    quote = await tariff.resolve_price(session, service_id, rate_plan_id=rate_plan_id, facility_id=facility_id,
                                       on=on or await tariff.tenant_today(session))
    if quote is None:
        raise HTTPException(status_code=404, detail="No price for this service on that date")
    return PriceQuoteRead(service_id=quote.service_id, rate_plan_id=quote.rate_plan_id,
                          facility_id=quote.facility_id, service_price_id=quote.service_price_id,
                          price=quote.amount, effective_from=quote.effective_from,
                          effective_to=quote.effective_to, fell_back_to_general=quote.fell_back_to_general)
