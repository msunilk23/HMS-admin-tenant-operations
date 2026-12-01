"""
A-06 — Facilities master.

Acceptance criteria:
  * availability can be filtered by facility;
  * existing data belongs to the default facility after migration.

Also: facility admin API (create / list / update, one default, the default cannot be
deactivated), schedules default to the default facility, bookings take the facility
of the schedule, facility_id columns reference `facilities` (FK), pharmacy location
setup no longer invents facility ids, migration upgrade/downgrade.
"""
import asyncio
import os
import subprocess
import sys
import uuid
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.services.tenant_provisioning import run_tenant_migrations_sync

PG_URL = settings.DATABASE_URL
BACKEND = Path(__file__).resolve().parents[1]
_IST = ZoneInfo("Asia/Kolkata")


def _run(coro):
    return asyncio.run(coro)


# ── helpers ───────────────────────────────────────────────────────────────────

async def _register(schema: str, hospital: str = "A06 Hospital", tz: str = "Asia/Kolkata") -> uuid.UUID:
    tenant_id = uuid.uuid4()
    engine = create_async_engine(PG_URL)
    async with engine.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        await conn.execute(text(
            "INSERT INTO public.tenants (id, schema_name, hospital_name, contact_email, is_active, display_token,"
            " timezone, created_at, updated_at) VALUES (:i, :s, :h, :e, true, :d, :tz, now(), now())"),
            {"i": tenant_id, "s": schema, "h": hospital, "e": f"{schema}@example.test", "d": uuid.uuid4().hex, "tz": tz})
    await engine.dispose()
    return tenant_id


async def _drop(schema: str) -> None:
    engine = create_async_engine(PG_URL)
    async with engine.begin() as conn:
        await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        await conn.execute(text("DELETE FROM public.tenants WHERE schema_name = :s"), {"s": schema})
    await engine.dispose()


def _alembic(schema: str, *args: str) -> None:
    proc = subprocess.run([sys.executable, "-m", "alembic", "-x", f"tenant={schema}", *args], cwd=BACKEND,
                          env={**os.environ, "DATABASE_URL": PG_URL}, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr[-3000:]


def _engine(schema: str):
    return create_async_engine(PG_URL, connect_args={"server_settings": {"search_path": f"{schema},public"}})


async def _fetch(schema: str, sql: str, **params):
    engine = _engine(schema)
    async with engine.connect() as conn:
        rows = (await conn.execute(text(sql), params)).mappings().all()
    await engine.dispose()
    return [dict(r) for r in rows]


async def _exec(schema: str, sql: str, **params):
    engine = _engine(schema)
    async with engine.begin() as conn:
        await conn.execute(text(sql), params)
    await engine.dispose()


async def _columns(schema: str, table: str) -> set[str]:
    rows = await _fetch(schema, "SELECT column_name FROM information_schema.columns"
                                " WHERE table_schema = :s AND table_name = :t", s=schema, t=table)
    return {r["column_name"] for r in rows}


async def _seed_legacy_rows(schema: str, tenant_id: uuid.UUID, facility_ids: list[uuid.UUID]) -> dict:
    """Rows as they exist before 0100: arbitrary facility UUIDs, no facilities table."""
    ids = {"patient": uuid.uuid4(), "doctor": uuid.uuid4(), "schedule": uuid.uuid4(), "appointment": uuid.uuid4(),
           "lab_order": uuid.uuid4(), "route_config": uuid.uuid4(), "visits": []}
    await _exec(schema, "INSERT INTO patients (id, uhid, first_name, last_name, gender, phone)"
                        " VALUES (:p, 'F-1', 'A', 'B', 'female', '9000000004')", p=ids["patient"])
    for facility_id in facility_ids:
        visit_id = uuid.uuid4()
        ids["visits"].append(visit_id)
        await _exec(schema, "INSERT INTO visits (id, facility_id, patient_id, uhid, status)"
                            " VALUES (:v, :f, :p, 'F-1', 'CLOSED')", v=visit_id, f=facility_id, p=ids["patient"])
    if ids["visits"]:
        await _exec(schema, "INSERT INTO lab_orders (id, visit_id, uhid) VALUES (:l, :v, 'F-1')",
                    l=ids["lab_order"], v=ids["visits"][0])
    await _exec(schema, "INSERT INTO patient_route_configurations (id, tenant_id) VALUES (:c, :t)",
                c=ids["route_config"], t=tenant_id)                       # NULL facility = tenant-wide default
    await _exec(schema, "INSERT INTO doctors (id, user_id, full_name, specialization) VALUES (:d, :u, 'Dr F', 'GM')",
                d=ids["doctor"], u=uuid.uuid4())
    await _exec(schema, "INSERT INTO doctor_schedules (id, doctor_id, weekday, start_time, end_time,"
                        " slot_duration_minutes, capacity, is_active) VALUES (:s, :d, 0, '09:00', '12:00', 15, 1, true)",
                s=ids["schedule"], d=ids["doctor"])
    await _exec(schema, "INSERT INTO appointments (id, patient_id, uhid, doctor_id, slot_time, type, status)"
                        " VALUES (:a, :p, 'F-1', :d, now(), 'phone', 'scheduled')",
                a=ids["appointment"], p=ids["patient"], d=ids["doctor"])
    return ids


# ── acceptance: existing data belongs to the default facility after migration ─

def test_migration_moves_existing_data_to_the_default_facility():
    schema = f"a06m_{uuid.uuid4().hex[:8]}"
    tenant_id = _run(_register(schema, hospital="Legacy Hospital", tz="Asia/Kolkata"))
    try:
        _alembic(schema, "upgrade", "0099")
        pharmacy_style = uuid.uuid4()                       # random UUID, as pharmacy setup used to create
        ids = _run(_seed_legacy_rows(schema, tenant_id, [tenant_id, pharmacy_style]))   # 0092 wrote tenant_id
        _alembic(schema, "upgrade", "head")

        facilities = _run(_fetch(schema, "SELECT id, code, name, timezone, is_default, is_active FROM facilities"))
        assert facilities == [{"id": tenant_id, "code": "MAIN", "name": "Legacy Hospital", "timezone": "Asia/Kolkata",
                               "is_default": True, "is_active": True}]
        assert _run(_fetch(schema, "SELECT DISTINCT facility_id FROM visits")) == [{"facility_id": tenant_id}]
        assert _run(_fetch(schema, "SELECT facility_id FROM doctor_schedules")) == [{"facility_id": tenant_id}]
        assert _run(_fetch(schema, "SELECT facility_id FROM appointments")) == [{"facility_id": tenant_id}]
        assert _run(_fetch(schema, "SELECT facility_id FROM lab_orders")) == [{"facility_id": tenant_id}]
        # NULL on configuration tables means "tenant-wide" and must stay NULL
        assert _run(_fetch(schema, "SELECT facility_id FROM patient_route_configurations")) == [{"facility_id": None}]
        # facility_id columns now reference facilities
        with pytest.raises(IntegrityError):
            _run(_exec(schema, "INSERT INTO visits (id, facility_id, patient_id, uhid, status)"
                               " VALUES (:v, :f, :p, 'F-1', 'CLOSED')", v=uuid.uuid4(), f=uuid.uuid4(), p=ids["patient"]))
        with pytest.raises(IntegrityError):
            _run(_exec(schema, "UPDATE doctor_schedules SET facility_id = NULL"))

        _alembic(schema, "downgrade", "0099")
        assert "facility_id" not in _run(_columns(schema, "doctor_schedules"))
        assert "facility_id" not in _run(_columns(schema, "appointments"))
        assert not _run(_columns(schema, "facilities"))
        assert _run(_fetch(schema, "SELECT count(*) AS n FROM visits"))[0]["n"] == 2      # data kept
        _alembic(schema, "upgrade", "head")
        assert _run(_fetch(schema, "SELECT id FROM facilities WHERE is_default")) == [{"id": tenant_id}]
    finally:
        _run(_drop(schema))


def test_migration_without_facility_data_creates_a_default_facility():
    schema = f"a06m_{uuid.uuid4().hex[:8]}"
    tenant_id = _run(_register(schema, hospital="Fresh Hospital", tz="Asia/Dubai"))
    try:
        _alembic(schema, "upgrade", "head")
        rows = _run(_fetch(schema, "SELECT id, code, name, timezone, is_default FROM facilities"))
        assert rows == [{"id": tenant_id, "code": "MAIN", "name": "Fresh Hospital", "timezone": "Asia/Dubai",
                         "is_default": True}]
    finally:
        _run(_drop(schema))


def test_migration_keeps_null_tenant_wide_configuration_and_merges_other_ids():
    schema = f"a06m_{uuid.uuid4().hex[:8]}"
    tenant_id = _run(_register(schema))
    try:
        _alembic(schema, "upgrade", "0099")
        a, b = uuid.uuid4(), uuid.uuid4()
        ids = _run(_seed_legacy_rows(schema, tenant_id, [a, b, b]))
        scoped = uuid.uuid4()                          # a facility-scoped configuration row
        _run(_exec(schema, "INSERT INTO patient_route_configurations (id, tenant_id, facility_id) VALUES (:c, :t, :f)",
                   c=scoped, t=tenant_id, f=a))
        _alembic(schema, "upgrade", "head")
        assert _run(_fetch(schema, "SELECT id FROM facilities")) == [{"id": tenant_id}]
        assert _run(_fetch(schema, "SELECT DISTINCT facility_id FROM visits")) == [{"facility_id": tenant_id}]
        configs = {r["id"]: r["facility_id"] for r in _run(_fetch(schema,
                   "SELECT id, facility_id FROM patient_route_configurations"))}
        assert configs == {ids["route_config"]: None, scoped: tenant_id}
    finally:
        _run(_drop(schema))


# ── API and services on a migrated tenant ─────────────────────────────────────

@pytest.fixture(scope="module")
def tenant():
    schema = f"a06_{uuid.uuid4().hex[:8]}"
    tenant_id = _run(_register(schema))
    try:
        run_tenant_migrations_sync(schema)
        yield schema, tenant_id
    finally:
        _run(_drop(schema))


def _admin(schema, tenant_id=None):
    return {"sub": str(uuid.uuid4()), "role": "hospital_admin", "tenant_schema": schema,
            "tenant_id": str(tenant_id or uuid.uuid4())}


async def _call(schema: str, fn, *args, **kwargs):
    engine = _engine(schema)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)() as s:
            return await fn(*args, session=s, **kwargs)
    finally:
        await engine.dispose()


def _default_facility(schema):
    return _run(_fetch(schema, "SELECT id FROM facilities WHERE is_default"))[0]["id"]


def _create_facility(schema, code, **kw):
    from app.api.v1.facilities import create_facility
    from app.schemas.facility import FacilityCreate

    payload = FacilityCreate(code=code, name=kw.pop("name", f"Facility {code}"), **kw)
    return _run(_call(schema, create_facility, payload, current_user=_admin(schema)))


def test_facility_crud_and_single_default(tenant):
    from app.api.v1.facilities import list_facilities, update_facility
    from app.schemas.facility import FacilityUpdate

    schema, _ = tenant
    created = _create_facility(schema, "CRUD1", address="12 Road", timezone="Asia/Kolkata")
    assert (created.code, created.is_active, created.is_default) == ("CRUD1", True, False)

    with pytest.raises(HTTPException) as dup:
        _create_facility(schema, "CRUD1")
    assert dup.value.status_code == 409

    renamed = _run(_call(schema, update_facility, created.id, FacilityUpdate(name="Renamed"), current_user=_admin(schema)))
    assert renamed.name == "Renamed"

    old_default = _default_facility(schema)
    with pytest.raises(HTTPException) as cant:
        _run(_call(schema, update_facility, old_default, FacilityUpdate(is_active=False), current_user=_admin(schema)))
    assert cant.value.status_code == 409

    made_default = _run(_call(schema, update_facility, created.id, FacilityUpdate(is_default=True),
                              current_user=_admin(schema)))
    assert made_default.is_default
    assert _default_facility(schema) == created.id                       # exactly one default
    _run(_call(schema, update_facility, old_default, FacilityUpdate(is_default=True), current_user=_admin(schema)))
    assert _default_facility(schema) == old_default

    _run(_call(schema, update_facility, created.id, FacilityUpdate(is_active=False), current_user=_admin(schema)))
    active = _run(_call(schema, list_facilities, include_inactive=False, current_user=_admin(schema)))
    everything = _run(_call(schema, list_facilities, include_inactive=True, current_user=_admin(schema)))
    assert created.id not in [f.id for f in active] and created.id in [f.id for f in everything]


@pytest.mark.parametrize("payload", [
    {"code": "bad code", "name": "x"},
    {"code": "OK1", "name": ""},
    {"code": "OK2", "name": "x", "timezone": "Mars/Base"},
    {"code": "OK3", "name": "x", "tenant_id": str(uuid.uuid4())},
])
def test_facility_validation(payload):
    from app.schemas.facility import FacilityCreate

    with pytest.raises(ValidationError):
        FacilityCreate(**payload)


def test_facility_writes_are_hospital_admin_only_and_reads_are_staff():
    from app.api.v1 import facilities

    with pytest.raises(HTTPException) as exc:
        _run(facilities.require_facility_admin(current_user={"role": "receptionist"}))
    assert exc.value.status_code == 403
    for role in ("receptionist", "doctor", "nurse", "hospital_admin"):
        assert _run(facilities.require_facility_reader(current_user={"role": role}))["role"] == role


# ── acceptance: availability can be filtered by facility ──────────────────────

def _future_monday() -> date:
    earliest = datetime.now(_IST).date() + timedelta(days=14)
    return earliest + timedelta(days=(0 - earliest.weekday()) % 7)


def _schedule(schema, doctor_id, start, end, facility_id=None, day=None):
    from app.api.v1.doctor_schedules import create_doctor_schedule
    from app.schemas.doctor_schedule import DoctorScheduleCreate

    payload = DoctorScheduleCreate(doctor_id=doctor_id, weekday=0, start_time=start, end_time=end,
                                   slot_duration_minutes=60, capacity=1, effective_from=day, effective_to=day,
                                   facility_id=facility_id)
    return _run(_call(schema, create_doctor_schedule, payload, current_user=_admin(schema)))


def _doctor(schema):
    doctor_id = uuid.uuid4()
    _run(_exec(schema, "INSERT INTO doctors (id, user_id, full_name, specialization) VALUES (:d, :u, 'Dr A06', 'GM')",
               d=doctor_id, u=uuid.uuid4()))
    return doctor_id


def test_schedule_defaults_to_default_facility_and_rejects_unknown_or_inactive(tenant):
    schema, _ = tenant
    doctor_id = _doctor(schema)
    schedule = _schedule(schema, doctor_id, time(9), time(10), day=_future_monday())
    assert schedule.facility_id == _default_facility(schema)

    inactive = _create_facility(schema, "INACT")
    from app.api.v1.facilities import update_facility
    from app.schemas.facility import FacilityUpdate
    _run(_call(schema, update_facility, inactive.id, FacilityUpdate(is_active=False), current_user=_admin(schema)))
    for facility_id in (inactive.id, uuid.uuid4()):
        with pytest.raises(HTTPException) as exc:
            _schedule(schema, doctor_id, time(15), time(16), facility_id=facility_id, day=_future_monday())
        assert exc.value.status_code == 422


def test_availability_is_filtered_by_facility_and_booking_takes_the_schedule_facility(tenant):
    from app.api.v1.appointments import book_appointment, get_slots
    from app.api.v1.doctor_schedules import doctor_availability
    from app.schemas.appointment import AppointmentCreate

    schema, _ = tenant
    day = _future_monday()
    doctor_id = _doctor(schema)
    main = _default_facility(schema)
    branch = _create_facility(schema, "BRANCH").id
    _schedule(schema, doctor_id, time(9), time(11), facility_id=main, day=day)      # 09:00, 10:00
    _schedule(schema, doctor_id, time(14), time(15), facility_id=branch, day=day)   # 14:00
    user = {"sub": str(uuid.uuid4()), "role": "receptionist", "tenant_schema": schema}

    def hours(slots):
        return sorted(s.slot_time.astimezone(_IST).hour for s in slots)

    everything = _run(_call(schema, get_slots, doctor_id, day, facility_id=None, _=user))
    at_branch = _run(_call(schema, get_slots, doctor_id, day, facility_id=branch, _=user))
    at_main = _run(_call(schema, get_slots, doctor_id, day, facility_id=main, _=user))
    assert hours(everything) == [9, 10, 14]
    assert hours(at_branch) == [14] and {s.facility_id for s in at_branch} == {branch}
    assert hours(at_main) == [9, 10] and {s.facility_id for s in at_main} == {main}

    [days] = _run(_call(schema, doctor_availability, doctor_id, from_date=day, to_date=day, facility_id=branch,
                        current_user=user))
    assert hours(days.slots) == [14]

    patient_id = uuid.uuid4()
    _run(_exec(schema, "INSERT INTO patients (id, uhid, first_name, last_name, gender, phone)"
                       " VALUES (:p, :u, 'A', 'B', 'female', '9000000005')", p=patient_id, u=f"F-{uuid.uuid4().hex[:6]}"))
    slot = at_branch[0].slot_time
    appt = _run(_call(schema, book_appointment, AppointmentCreate(patient_id=patient_id, doctor_id=doctor_id,
                                                                    slot_time=slot, type="phone"), current_user=user))
    assert appt.facility_id == branch
    assert _run(_fetch(schema, "SELECT facility_id FROM appointments WHERE id = :a", a=appt.id)) == [{"facility_id": branch}]


def test_pharmacy_setup_location_uses_the_default_facility(tenant):
    from app.api.v1.pharmacy import create_setup_location
    from app.schemas.inventory import PharmacyLocationCreate

    schema, tenant_id = tenant
    location = _run(_call(schema, create_setup_location, PharmacyLocationCreate(location_code="MAINPH", location_name="Main"),
                          current_user=_admin(schema, tenant_id)))
    assert location.facility_id == _default_facility(schema)
