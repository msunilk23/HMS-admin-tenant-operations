"""Doctor disruptions API (A-12): ``/api/v1/schedule-disruptions``.

Receptionists and hospital admins create, preview, act on and undo disruptions; a doctor may list their own.
See ``app.services.disruptions`` for the rules.
"""
from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.appointments import _enrich
from app.core.dependencies import require_feature, require_role
from app.db.engine import get_session
from app.models.tenant.appointment import Appointment
from app.models.tenant.doctor import Doctor
from app.models.tenant.schedule_disruption import ScheduleDisruption
from app.schemas.appointment import AppointmentRead
from app.schemas.disruption import (
    AffectedAppointment, Alternative, BulkAction, BulkFailure, BulkResult, DisruptionCreate, DisruptionPreview,
    DisruptionRead, MoveAppointment,
)
from app.services import disruptions as service
from app.services.appointment_status import actor_id
from app.services.facility_service import FacilityError
from app.websocket.manager import ws_manager

router = APIRouter(dependencies=[Depends(require_feature("appointments"))])
_front_desk = require_role("receptionist", "hospital_admin", "operations_manager")
_readers = require_role("receptionist", "hospital_admin", "operations_manager", "doctor")


async def _read(session: AsyncSession, d: ScheduleDisruption) -> DisruptionRead:
    doctor = await session.get(Doctor, d.doctor_id)
    count = await session.scalar(select(func.count(Appointment.id)).where(Appointment.disruption_id == d.id)) or 0
    return DisruptionRead.model_validate(d).model_copy(update={
        "doctor_name": doctor.full_name if doctor else None, "affected_count": count})


async def _get(session: AsyncSession, disruption_id: uuid.UUID) -> ScheduleDisruption:
    d = (await session.execute(select(ScheduleDisruption).where(
        ScheduleDisruption.id == disruption_id).with_for_update())).scalar_one_or_none()
    if d is None:
        raise HTTPException(status_code=404, detail="Disruption not found")
    return d


async def _broadcast(current_user: dict, event: str, disruption_id: uuid.UUID) -> None:
    await ws_manager.broadcast(current_user.get("tenant_schema", "public"), "appointment:update",
                               {"event": event, "disruption_id": str(disruption_id)})


@router.post("/preview", response_model=DisruptionPreview)
async def preview_disruption(payload: DisruptionCreate, session: AsyncSession = Depends(get_session),
                             current_user: dict = Depends(_front_desk)):
    """Appointments the disruption would affect, split into checked in / not arrived. Changes nothing."""
    rows = await service.describe(session, await service.window_appointments(
        session, payload.doctor_id, payload.start_at, payload.end_at))
    return DisruptionPreview(
        checked_in=[AffectedAppointment(**r) for r in rows if r["checked_in"]],
        not_arrived=[AffectedAppointment(**r) for r in rows if not r["checked_in"]],
    )


@router.post("", response_model=DisruptionRead, status_code=status.HTTP_201_CREATED)
async def create_disruption(payload: DisruptionCreate, session: AsyncSession = Depends(get_session),
                            current_user: dict = Depends(_front_desk)):
    try:
        d = await service.create_disruption(session, payload, current_user)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except FacilityError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await session.commit()
    await _broadcast(current_user, "disruption_created", d.id)
    return await _read(session, d)


@router.get("", response_model=list[DisruptionRead])
async def list_disruptions(doctor_id: Optional[uuid.UUID] = Query(None), active_only: bool = Query(True),
                           session: AsyncSession = Depends(get_session), current_user: dict = Depends(_readers)):
    query = select(ScheduleDisruption).order_by(ScheduleDisruption.start_at.desc()).limit(200)
    if current_user.get("role") == "doctor":
        own = await session.scalar(select(Doctor.id).where(Doctor.user_id == actor_id(current_user)))
        if own is None or (doctor_id is not None and doctor_id != own):
            raise HTTPException(status_code=403, detail="Doctors can see only their own disruptions")
        doctor_id = own
    if doctor_id is not None:
        query = query.where(ScheduleDisruption.doctor_id == doctor_id)
    if active_only:
        query = query.where(ScheduleDisruption.cancelled_at.is_(None))
    return [await _read(session, d) for d in (await session.execute(query)).scalars().all()]


@router.get("/{disruption_id}/appointments", response_model=list[AffectedAppointment])
async def disruption_appointments(disruption_id: uuid.UUID, session: AsyncSession = Depends(get_session),
                                  current_user: dict = Depends(_front_desk)):
    rows = (await session.execute(select(Appointment).where(
        Appointment.disruption_id == disruption_id).order_by(Appointment.slot_time))).scalars().all()
    return [AffectedAppointment(**r) for r in await service.describe(session, list(rows))]


@router.post("/{disruption_id}/undo", response_model=DisruptionRead)
async def undo_disruption(disruption_id: uuid.UUID, session: AsyncSession = Depends(get_session),
                          current_user: dict = Depends(_front_desk)):
    d = await _get(session, disruption_id)
    try:
        await service.undo_disruption(session, d, current_user)
    except service.DisruptionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    await session.commit()
    await _broadcast(current_user, "disruption_cancelled", d.id)
    return await _read(session, d)


@router.post("/{disruption_id}/bulk", response_model=BulkResult)
async def bulk_action(disruption_id: uuid.UUID, payload: BulkAction, session: AsyncSession = Depends(get_session),
                      current_user: dict = Depends(_front_desk)):
    """Reschedule (doctor's next free slot after the disruption) or cancel several affected appointments."""
    d = await _get(session, disruption_id)
    if d.cancelled_at is not None:
        raise HTTPException(status_code=409, detail="This disruption was undone")
    done, failed = await service.bulk_action(session, d, payload.action, payload.appointment_ids, current_user)
    await session.commit()
    await _broadcast(current_user, "disruption_updated", d.id)
    return BulkResult(done=done, failed=[BulkFailure(appointment_id=i, reason=r) for i, r in failed])


async def _waiting_appointment(session: AsyncSession, appointment_id: uuid.UUID, lock: bool = False) -> Appointment:
    query = select(Appointment).where(Appointment.id == appointment_id)
    appt = (await session.execute(query.with_for_update() if lock else query)).scalar_one_or_none()
    if appt is None:
        raise HTTPException(status_code=404, detail="Appointment not found")
    return appt


@router.get("/appointments/{appointment_id}/alternatives", response_model=list[Alternative])
async def alternatives(appointment_id: uuid.UUID, session: AsyncSession = Depends(get_session),
                       current_user: dict = Depends(_front_desk)):
    """Doctors in the same department with their first free slot (from the appointment's time, 7 days)."""
    appt = await _waiting_appointment(session, appointment_id)
    return [Alternative(**o) for o in await service.alternatives(session, appt, current_user.get("tenant_schema"))]


@router.post("/appointments/{appointment_id}/move", response_model=AppointmentRead)
async def move_appointment(appointment_id: uuid.UUID, payload: MoveAppointment,
                           session: AsyncSession = Depends(get_session), current_user: dict = Depends(_front_desk)):
    """Move an appointment to another doctor (or another slot) and tell the patient (``appt_rescheduled``)."""
    appt = await _waiting_appointment(session, appointment_id, lock=True)
    if await session.get(Doctor, payload.doctor_id) is None:
        raise HTTPException(status_code=404, detail="Doctor not found")
    try:
        await service.move_appointment(session, appt, payload.doctor_id, payload.slot_time, actor_id(current_user),
                                       current_user.get("tenant_schema"), resolution="moved",
                                       reason="moved to another doctor")
    except service.SlotUnavailable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except service.DisruptionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    await session.commit()
    await session.refresh(appt)
    if appt.disruption_id:
        await _broadcast(current_user, "disruption_updated", appt.disruption_id)
    return await _enrich(appt, session)
