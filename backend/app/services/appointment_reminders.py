"""Appointment reminders (A-11).

Periodic job, per tenant. For ``scheduled``/``confirmed`` appointments only (never held, checked-in,
completed, cancelled or no-show; walk-ins are checked in from the start):

* **day before** — from ``REMINDER_DAY_BEFORE_LOCAL_TIME`` (tenant-local) on the day before the
  appointment until midnight. Not sent for appointments booked after that time (the confirmation
  was just sent) and never sent late on the appointment day.
* **hours before** — when the slot is at most ``REMINDER_HOURS_BEFORE`` hours away and still in the
  future. Not sent for appointments booked inside that window.

Each reminder is sent once (``reminder_day_before_at`` / ``reminder_hours_before_at``; a reschedule
clears them) as the ``appt_reminder`` template through the outbox.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, time, timedelta, timezone
from typing import Optional

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.config import settings
from app.models.tenant.appointment import Appointment
from app.services.appointment_notifications import notify_appointment
from app.services.disruption_rules import waiting_on_unavailable_doctor
from app.services.notifications import TemplateKey, hospital_context
from app.worker.outbox_consumer import quoted_schema

logger = logging.getLogger(__name__)

REMINDER_INTERVAL_SECONDS = 300
REMINDER_BATCH = 200
REMINDABLE = ("scheduled", "confirmed")


def _day_before_time() -> time:
    return time.fromisoformat(settings.REMINDER_DAY_BEFORE_LOCAL_TIME)


class AppointmentReminderJob:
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
        now = now or datetime.now(timezone.utc)
        return await self._day_before(schema, now) + await self._hours_before(schema, now)

    async def _send(self, schema: str, now: datetime, conditions, marker: str) -> int:
        total = 0
        while True:
            async with self._session(schema) as s:
                context = await hospital_context(s, schema)
                rows = (await s.execute(
                    select(Appointment)
                    .where(Appointment.status.in_(REMINDABLE), getattr(Appointment, marker).is_(None),
                           ~waiting_on_unavailable_doctor(), *conditions)          # A-12
                    .order_by(Appointment.slot_time)
                    .limit(REMINDER_BATCH)
                    .with_for_update(skip_locked=True)
                )).scalars().all()
                for appt in rows:
                    await notify_appointment(s, appt, TemplateKey.APPT_REMINDER, schema, context=context)
                    setattr(appt, marker, now)
                await s.commit()
            total += len(rows)
            if len(rows) < REMINDER_BATCH:
                return total

    async def _day_before(self, schema: str, now: datetime) -> int:
        async with self._session(schema) as s:
            _, local_tz = await hospital_context(s, schema)
        local_now = now.astimezone(local_tz)
        due_at = datetime.combine(local_now.date(), _day_before_time(), tzinfo=local_tz)
        if local_now < due_at:
            return 0
        tomorrow = datetime.combine(local_now.date() + timedelta(days=1), time.min, tzinfo=local_tz)
        sent = await self._send(schema, now, (
            Appointment.slot_time >= tomorrow.astimezone(timezone.utc),
            Appointment.slot_time < (tomorrow + timedelta(days=1)).astimezone(timezone.utc),
            Appointment.created_at < due_at.astimezone(timezone.utc),
        ), "reminder_day_before_at")
        if sent:
            logger.info("queued %d day-before reminder(s) in tenant schema=%s", sent, schema)
        return sent

    async def _hours_before(self, schema: str, now: datetime) -> int:
        window = timedelta(hours=settings.REMINDER_HOURS_BEFORE)
        sent = await self._send(schema, now, (
            Appointment.slot_time > now,
            Appointment.slot_time <= now + window,
            Appointment.created_at < Appointment.slot_time - window,
        ), "reminder_hours_before_at")
        if sent:
            logger.info("queued %d hours-before reminder(s) in tenant schema=%s", sent, schema)
        return sent
