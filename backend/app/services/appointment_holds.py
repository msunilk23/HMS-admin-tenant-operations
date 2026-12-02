"""Release expired holds (A-11).

A held appointment stops counting against capacity the moment ``hold_expires_at`` passes
(``occupies_capacity``). This periodic job then records it as ``cancelled`` ("hold expired",
actor NULL) with an ``appointment.hold_expired`` event. No message: the patient was never told.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.tenant.appointment import Appointment
from app.services.appointment_status import set_status
from app.services.outbox import EventType, appointment_payload, emit_event
from app.worker.outbox_consumer import quoted_schema

logger = logging.getLogger(__name__)

HOLD_EXPIRY_INTERVAL_SECONDS = 60
HOLD_EXPIRY_BATCH = 200
HOLD_EXPIRED_REASON = "hold expired"


class HoldExpiryJob:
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
        total = 0
        while True:
            async with self._session(schema) as s:
                rows = (await s.execute(
                    select(Appointment)
                    .where(Appointment.status == "held", Appointment.hold_expires_at <= now)
                    .order_by(Appointment.hold_expires_at)
                    .limit(HOLD_EXPIRY_BATCH)
                    .with_for_update(skip_locked=True)
                )).scalars().all()
                for appt in rows:
                    set_status(s, appt, "cancelled", None, HOLD_EXPIRED_REASON)
                    emit_event(s, EventType.APPOINTMENT_HOLD_EXPIRED, ("appointment", appt.id), {
                        **appointment_payload(appt),
                        "hold_expires_at": appt.hold_expires_at,
                    })
                await s.commit()
            total += len(rows)
            if len(rows) < HOLD_EXPIRY_BATCH:
                break
        if total:
            logger.info("released %d expired hold(s) in tenant schema=%s", total, schema)
        return total
