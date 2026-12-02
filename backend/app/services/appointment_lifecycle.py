"""Appointment lifecycle completion (A-10).

* :class:`AppointmentNoShowJob` — periodic worker job (per tenant): appointments still
  ``scheduled``/``confirmed`` whose slot was on an earlier tenant-local day, and that have no
  visit, become ``no_show`` (history actor = NULL, ``appointment.no_show`` with
  ``automatic=true``). Held appointments are left to the hold expiry (A-11).
* :func:`complete_linked_appointment` — called by consultation completion: the visit's
  appointment becomes ``completed``. A visit opened without check-in (scheduled/confirmed
  appointment) is recorded as checked in first. A cancelled, no-show or held appointment is
  left alone so the clinical completion is never blocked.

Every change goes through ``set_status`` (history) and writes an outbox event.
"""
from __future__ import annotations

import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, time, timezone
from typing import Optional

from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.tenant.appointment import Appointment
from app.models.tenant.visit import Visit
from app.services.appointment_status import actor_id, set_status
from app.services.disruption_rules import waiting_on_unavailable_doctor
from app.services.doctor_availability_service import tenant_timezone
from app.services.outbox import EventType, appointment_payload, emit_event
from app.worker.outbox_consumer import quoted_schema

logger = logging.getLogger(__name__)

NO_SHOW_INTERVAL_SECONDS = 15 * 60
NO_SHOW_BATCH = 200
AUTO_NO_SHOW_REASON = "not attended (marked automatically after the appointment day)"


class AppointmentNoShowJob:
    def __init__(self, session_factory: Optional[async_sessionmaker] = None) -> None:
        if session_factory is None:
            from app.db.engine import AsyncSessionLocal
            session_factory = AsyncSessionLocal
        self.session_factory = session_factory

    @asynccontextmanager
    async def _session(self, schema: str):
        async with self.session_factory() as session:
            await session.execute(text(f"SET search_path TO {quoted_schema(schema)}, public"))
            yield session

    async def run(self, schema: str, now: Optional[datetime] = None) -> int:
        """Mark past-day unattended appointments in ``schema``; return how many changed."""
        now = now or datetime.now(timezone.utc)
        total = 0
        while True:
            async with self._session(schema) as s:
                _, local_tz = await tenant_timezone(s, schema)
                local_midnight = datetime.combine(now.astimezone(local_tz).date(), time.min, tzinfo=local_tz)
                rows = (await s.execute(
                    select(Appointment)
                    .where(
                        Appointment.status.in_(("scheduled", "confirmed")),
                        Appointment.slot_time < local_midnight.astimezone(timezone.utc),
                        ~exists().where(Visit.appointment_id == Appointment.id),
                        ~waiting_on_unavailable_doctor(),       # A-12: told the doctor is away
                    )
                    .order_by(Appointment.slot_time)
                    .limit(NO_SHOW_BATCH)
                    .with_for_update(skip_locked=True)
                )).scalars().all()
                for appt in rows:
                    previous_status = appt.status
                    set_status(s, appt, "no_show", None, AUTO_NO_SHOW_REASON)
                    emit_event(s, EventType.APPOINTMENT_NO_SHOW, ("appointment", appt.id), {
                        **appointment_payload(appt),
                        "previous_status": previous_status,
                        "automatic": True,
                    })
                await s.commit()
            total += len(rows)
            if len(rows) < NO_SHOW_BATCH:
                break
        if total:
            logger.info("marked %d past-day appointment(s) no_show in tenant schema=%s", total, schema)
        return total


async def complete_linked_appointment(session: AsyncSession, visit: Visit, current_user: dict) -> Optional[Appointment]:
    """Mark the visit's appointment ``completed`` (in the caller's transaction)."""
    if visit.appointment_id is None:
        return None
    appt = (await session.execute(
        select(Appointment).where(Appointment.id == visit.appointment_id).with_for_update()
    )).scalar_one_or_none()
    if appt is None:
        return None
    actor: Optional[uuid.UUID] = actor_id(current_user)
    if appt.status in ("scheduled", "confirmed"):
        set_status(session, appt, "checked_in", actor, "visit opened without check-in")
        emit_event(session, EventType.APPOINTMENT_CHECKED_IN, ("appointment", appt.id), {
            **appointment_payload(appt), "visit_id": visit.id,
        })
    if appt.status != "checked_in":
        return appt                      # completed already, cancelled, no_show or held: leave it
    set_status(session, appt, "completed", actor)
    emit_event(session, EventType.APPOINTMENT_COMPLETED, ("appointment", appt.id), {
        **appointment_payload(appt), "visit_id": visit.id,
    })
    return appt
