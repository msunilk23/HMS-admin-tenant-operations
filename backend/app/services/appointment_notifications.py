"""Patient messages about one appointment (A-10, A-11).

Every appointment template (confirmed, rescheduled, cancelled, reminder) gets the same variables:
``patient_name``, ``hospital_name``, ``appointment_date``, ``appointment_time`` (tenant-local) and
``doctor_name``. Walk-ins are at the desk and get no message.
"""
from __future__ import annotations

from datetime import timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant.appointment import Appointment
from app.models.tenant.doctor import Doctor
from app.models.tenant.patient import Patient
from app.services.notifications import hospital_context, send_notification


async def notify_appointment(session: AsyncSession, appt: Appointment, template_key: str,
                             tenant_schema: Optional[str], *,
                             context: Optional[tuple[str, ZoneInfo]] = None,
                             extra: Optional[dict[str, str]] = None) -> bool:
    """Queue ``template_key`` for the appointment's patient; False when nothing was queued."""
    if appt.appt_type == "walkin":
        return False
    patient = await session.get(Patient, appt.patient_id)
    if patient is None:
        return False
    doctor = await session.get(Doctor, appt.doctor_id)
    hospital_name, tenant_tz = context or await hospital_context(session, tenant_schema)
    slot = appt.slot_time if appt.slot_time.tzinfo else appt.slot_time.replace(tzinfo=timezone.utc)
    slot_local = slot.astimezone(tenant_tz)
    send_notification(session, patient, template_key, {
        "patient_name": patient.first_name,
        "hospital_name": hospital_name,
        "appointment_date": slot_local.strftime("%d %b %Y"),
        "appointment_time": slot_local.strftime("%I:%M %p"),
        "doctor_name": doctor.full_name if doctor else "",
        **(extra or {}),
    }, appointment_id=appt.id)
    return True
