"""Structured patient allergies and the patient banner (A-17)."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.tenant.clinical_alert import ClinicalAlert
from app.models.tenant.patient_allergy import PatientAllergy
from app.models.tenant.visit import Visit
from app.models.tenant.vitals import Vitals


class DuplicateAllergy(ValueError):
    pass


async def active_allergies(session: AsyncSession, patient_id: uuid.UUID) -> list[PatientAllergy]:
    return list((await session.scalars(
        select(PatientAllergy)
        .where(PatientAllergy.patient_id == patient_id, PatientAllergy.is_active.is_(True))
        .order_by(PatientAllergy.created_at, PatientAllergy.allergen))).all())


async def add_allergy(session: AsyncSession, *, patient_id: uuid.UUID, allergen: str, allergy_type: str,
                      reaction: str | None, severity: str, recorded_by: uuid.UUID | None,
                      source: str = "manual") -> PatientAllergy:
    existing = await session.scalar(select(PatientAllergy).where(
        PatientAllergy.patient_id == patient_id, PatientAllergy.is_active.is_(True),
        func.lower(PatientAllergy.allergen) == allergen.lower()))
    if existing is not None:
        raise DuplicateAllergy(f"'{allergen}' is already recorded for this patient")
    row = PatientAllergy(id=uuid.uuid4(), patient_id=patient_id, allergen=allergen, allergy_type=allergy_type,
                         reaction=reaction, severity=severity, recorded_by=recorded_by, source=source)
    session.add(row)
    await session.flush()
    return row


def inactivate(row: PatientAllergy, *, user_id: uuid.UUID | None, reason: str) -> None:
    row.is_active = False
    row.inactivated_by = user_id
    row.inactivated_at = datetime.now(timezone.utc)
    row.inactivation_reason = reason


async def known_no_allergies(session: AsyncSession, patient_id: uuid.UUID) -> bool | None:
    """The latest vitals' "known no allergies" answer for the patient, if any."""
    return await session.scalar(
        select(Vitals.known_no_allergies).join(Visit, Visit.id == Vitals.visit_id)
        .where(Visit.patient_id == patient_id, Vitals.known_no_allergies.is_not(None))
        .order_by(Vitals.recorded_at.desc()).limit(1))


async def banner(session: AsyncSession, patient_id: uuid.UUID, visit: Visit | None = None) -> dict:
    allergies = await active_allergies(session, patient_id)
    alerts = (await session.scalars(select(ClinicalAlert).where(
        ClinicalAlert.patient_id == patient_id, ClinicalAlert.is_active.is_(True))
        .order_by(ClinicalAlert.created_at.desc()))).all()
    return {
        "patient_id": patient_id,
        "visit_id": visit.id if visit else None,
        "allergies": allergies,
        "known_no_allergies": None if allergies else await known_no_allergies(session, patient_id),
        "alerts": list(alerts),
        "follow_up_of_visit_id": visit.follow_up_of_visit_id if visit else None,
    }


def allergy_snapshot(rows: list[PatientAllergy]) -> list[dict]:
    """Allergies as captured in clinical documents."""
    return [{"allergen": a.allergen, "type": a.allergy_type, "reaction": a.reaction, "severity": a.severity}
            for a in rows]
