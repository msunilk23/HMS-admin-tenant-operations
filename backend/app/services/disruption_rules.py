"""SQL rule shared by the worker jobs (A-12), kept apart from ``disruptions`` to avoid import cycles."""
from __future__ import annotations

from sqlalchemy import exists

from app.models.tenant.appointment import Appointment
from app.models.tenant.schedule_disruption import ScheduleDisruption


def waiting_on_unavailable_doctor():
    """The appointment's slot lies in an active block/leave it is linked to: no reminders, no automatic no-show."""
    return exists().where(
        ScheduleDisruption.id == Appointment.disruption_id,
        ScheduleDisruption.disruption_type.in_(("block", "leave")),
        ScheduleDisruption.cancelled_at.is_(None),
        Appointment.slot_time >= ScheduleDisruption.start_at,
        Appointment.slot_time < ScheduleDisruption.end_at,
    )
