"""
A-13 — Service/tariff master and rate plans.

Acceptance criteria:
  * price lookup by plan and date;
  * fallback to the general plan;
  * the migration preserves current prices (doctor consultation fee, lab test price).

Also: patient and visit carry a rate plan; consultation fee (walk-in token, appointment check-in) and lab
order prices are read from the tariff; editing the legacy doctor fee / lab price keeps the general price in
step; overlapping price periods are refused; staff tariff endpoints are role-checked.
"""
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1 import queue as queue_api
from app.api.v1 import tariff as tariff_api
from app.api.v1.queue import issue_token
from app.models.tenant.doctor import Doctor
from app.models.tenant.lab_test_master import LabTestMaster
from app.schemas.queue import QueueTokenCreate
from app.schemas.tariff import RatePlanCreate, ServiceCreate, ServicePriceCreate
from app.services import tariff
from app.services.lab_order_service import snapshot_lab_test
from app.services.tenant_provisioning import run_tenant_migrations_sync
from tests.test_facilities_a06 import _alembic, _columns, _drop, _engine, _exec, _fetch, _register, _run

D = Decimal
LONG_AGO = date(2000, 1, 1)


# ── migration ─────────────────────────────────────────────────────────────────

def test_migration_moves_current_prices_into_the_tariff_and_is_reversible():
    schema = f"a13m_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        _alembic(schema, "upgrade", "0107")
        doctor, free_doctor, lab = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        _run(_exec(schema, "INSERT INTO doctors (id, user_id, full_name, specialization, consultation_fee)"
                           " VALUES (:d, :u, 'Dr M', 'GM', 450.50), (:f, :u2, 'Dr Free', 'GM', 0)",
                   d=doctor, u=uuid.uuid4(), f=free_doctor, u2=uuid.uuid4()))
        _run(_exec(schema, "INSERT INTO lab_test_master (id, code, name, price, is_active)"
                           " VALUES (:l, 'CBC', 'Complete Blood Count', 320.00, true)", l=lab))
        _alembic(schema, "upgrade", "head")

        plans = _run(_fetch(schema, "SELECT code, plan_type, is_default, is_active FROM rate_plans"))
        assert plans == [{"code": "GENERAL", "plan_type": "general", "is_default": True, "is_active": True}]
        rows = _run(_fetch(schema, "SELECT s.code, s.category, s.doctor_id, s.lab_test_id, s.gst_rate, p.price,"
                                   " p.effective_from, p.effective_to, p.facility_id, r.code AS plan"
                                   " FROM services s JOIN service_prices p ON p.service_id = s.id"
                                   " JOIN rate_plans r ON r.id = p.rate_plan_id ORDER BY s.code"))
        by_source = {r["doctor_id"] or r["lab_test_id"]: r for r in rows}
        assert by_source[doctor]["price"] == D("450.50")
        assert by_source[doctor]["category"] == "consultation"
        assert by_source[free_doctor]["price"] == D("0.00")
        assert by_source[lab]["price"] == D("320.00")
        assert by_source[lab]["category"] == "lab"
        assert by_source[lab]["code"] == "LAB-CBC"
        for r in rows:
            assert (r["plan"], r["effective_from"], r["effective_to"], r["facility_id"]) == (
                "GENERAL", LONG_AGO, None, None)
            assert r["gst_rate"] == D("0.00")
        assert {"rate_plan_id"} <= _run(_columns(schema, "patients"))
        assert {"rate_plan_id"} <= _run(_columns(schema, "visits"))

        with pytest.raises(IntegrityError):  # category is constrained
            _run(_exec(schema, "INSERT INTO services (id, code, name, category, gst_rate, is_active)"
                               " VALUES (:i, 'X', 'X', 'bogus', 0, true)", i=uuid.uuid4()))
        with pytest.raises(IntegrityError):  # only one default plan
            _run(_exec(schema, "INSERT INTO rate_plans (id, code, name, plan_type, is_default, is_active)"
                               " VALUES (:i, 'G2', 'G2', 'general', true, true)", i=uuid.uuid4()))

        _alembic(schema, "downgrade", "0107")
        assert "rate_plan_id" not in _run(_columns(schema, "patients"))
        assert _run(_fetch(schema, "SELECT consultation_fee FROM doctors WHERE id = :d", d=doctor)) == [
            {"consultation_fee": D("450.50")}]
        _alembic(schema, "upgrade", "head")
    finally:
        _run(_drop(schema))


# ── fixtures and helpers ──────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def tenant():
    schema = f"a13_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        run_tenant_migrations_sync(schema)
        yield schema
    finally:
        _run(_drop(schema))


def _user(schema, role="hospital_admin"):
    return {"sub": str(uuid.uuid4()), "role": role, "tenant_schema": schema, "timezone": "Asia/Kolkata"}


async def _with_session(schema, fn):
    engine = _engine(schema)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)() as s:
            return await fn(s)
    finally:
        await engine.dispose()


def _s(schema, fn):
    return _run(_with_session(schema, fn))


def _one(schema, sql, **params):
    rows = _run(_fetch(schema, sql, **params))
    return rows[0] if rows else None


def _facility(schema):
    return _one(schema, "SELECT id FROM facilities WHERE is_default")["id"]


def _plan(schema, code, plan_type="corporate"):
    async def go(s):
        plan = await tariff_api.create_rate_plan(RatePlanCreate(code=code, name=code.title(), plan_type=plan_type),
                                                 session=s, current_user=_user(schema))
        return plan.id
    return _s(schema, go)


def _service(schema, code, category="procedure"):
    async def go(s):
        svc = await tariff_api.create_service(ServiceCreate(code=code, name=code, category=category),
                                              session=s, current_user=_user(schema))
        return svc.id
    return _s(schema, go)


def _price(schema, service_id, plan_id, amount, start=LONG_AGO, end=None, facility_id=None):
    async def go(s):
        return await tariff_api.add_service_price(
            service_id,
            ServicePriceCreate(rate_plan_id=plan_id, facility_id=facility_id, price=D(amount),
                               effective_from=start, effective_to=end),
            session=s, current_user=_user(schema))
    return _s(schema, go)


def _general(schema):
    return _one(schema, "SELECT id FROM rate_plans WHERE is_default")["id"]


def _lookup(schema, service_id, plan_id, on, facility_id=None):
    return _s(schema, lambda s: tariff.resolve_price(s, service_id, rate_plan_id=plan_id,
                                                      facility_id=facility_id, on=on))


# ── price lookup ──────────────────────────────────────────────────────────────

def test_lookup_by_plan_and_date(tenant):
    svc = _service(tenant, f"ECG-{uuid.uuid4().hex[:6]}")
    general, corp = _general(tenant), _plan(tenant, f"CORP{uuid.uuid4().hex[:6]}")
    _price(tenant, svc, general, "300.00")
    _price(tenant, svc, corp, "250.00", start=date(2026, 1, 1), end=date(2026, 6, 30))
    _price(tenant, svc, corp, "275.00", start=date(2026, 7, 1))

    q = _lookup(tenant, svc, corp, date(2026, 3, 15))
    assert (q.amount, q.rate_plan_id, q.fell_back_to_general) == (D("250.00"), corp, False)
    assert _lookup(tenant, svc, corp, date(2026, 6, 30)).amount == D("250.00")
    assert _lookup(tenant, svc, corp, date(2026, 7, 1)).amount == D("275.00")
    assert _lookup(tenant, svc, general, date(2026, 3, 15)).amount == D("300.00")
    assert isinstance(q.amount, Decimal)


def test_falls_back_to_general_plan(tenant):
    svc = _service(tenant, f"XRAY-{uuid.uuid4().hex[:6]}")
    general, staff = _general(tenant), _plan(tenant, f"STAFF{uuid.uuid4().hex[:6]}", "staff")
    _price(tenant, svc, general, "500.00")
    _price(tenant, svc, staff, "100.00", start=date(2026, 1, 1), end=date(2026, 1, 31))

    q = _lookup(tenant, svc, staff, date(2026, 2, 1))  # staff price has ended
    assert (q.amount, q.rate_plan_id, q.fell_back_to_general) == (D("500.00"), general, True)
    q = _lookup(tenant, svc, None, date(2026, 2, 1))  # no plan at all
    assert (q.amount, q.rate_plan_id) == (D("500.00"), general)


def test_facility_price_beats_all_facility_price_and_missing_price_is_reported(tenant):
    svc = _service(tenant, f"USG-{uuid.uuid4().hex[:6]}")
    general, facility = _general(tenant), _facility(tenant)
    _price(tenant, svc, general, "800.00")
    _price(tenant, svc, general, "900.00", facility_id=facility)
    assert _lookup(tenant, svc, general, date(2026, 5, 1), facility_id=facility).amount == D("900.00")
    assert _lookup(tenant, svc, general, date(2026, 5, 1), facility_id=uuid.uuid4()).amount == D("800.00")
    assert _lookup(tenant, svc, general, date(1999, 12, 31)) is None  # before any price


def test_overlapping_price_periods_are_refused(tenant):
    svc = _service(tenant, f"PKG-{uuid.uuid4().hex[:6]}", "package")
    general = _general(tenant)
    _price(tenant, svc, general, "1000.00", start=date(2026, 1, 1), end=date(2026, 12, 31))
    with pytest.raises(HTTPException) as exc:
        _price(tenant, svc, general, "1100.00", start=date(2026, 12, 1))
    assert exc.value.status_code == 409
    _price(tenant, svc, general, "1100.00", start=date(2027, 1, 1))  # adjacent is fine
    with pytest.raises(HTTPException) as exc:
        _price(tenant, svc, general, "1.00", start=date(2026, 5, 1), end=date(2026, 4, 1))
    assert exc.value.status_code == 422


def test_inactive_plan_falls_back_and_cannot_be_assigned(tenant):
    svc = _service(tenant, f"DRS-{uuid.uuid4().hex[:6]}")
    general, ins = _general(tenant), _plan(tenant, f"INS{uuid.uuid4().hex[:6]}", "insurance")
    _price(tenant, svc, general, "200.00")
    _price(tenant, svc, ins, "180.00")
    _run(_exec(tenant, "UPDATE rate_plans SET is_active = false WHERE id = :p", p=ins))
    assert _lookup(tenant, svc, ins, date(2026, 5, 1)).amount == D("200.00")
    with pytest.raises(HTTPException) as exc:
        _s(tenant, lambda s: tariff.require_assignable_plan(s, ins))
    assert exc.value.status_code == 422


def test_default_plan_cannot_be_deactivated(tenant):
    from app.schemas.tariff import RatePlanUpdate
    general = _general(tenant)
    with pytest.raises(HTTPException) as exc:
        _s(tenant, lambda s: tariff_api.update_rate_plan(general, RatePlanUpdate(is_active=False),
                                                         session=s, current_user=_user(tenant)))
    assert exc.value.status_code == 422


# ── legacy masters stay in step ───────────────────────────────────────────────

def test_doctor_fee_edit_starts_a_new_general_price_from_today(tenant):
    doctor_id = uuid.uuid4()
    _run(_exec(tenant, "INSERT INTO doctors (id, user_id, full_name, specialization, consultation_fee)"
                       " VALUES (:d, :u, 'Dr Sync', 'GM', 0)", d=doctor_id, u=uuid.uuid4()))
    today = date(2026, 12, 3)

    async def set_fee(s, amount, on):
        doctor = await s.get(Doctor, doctor_id)
        doctor.consultation_fee = amount
        await tariff.sync_doctor_fee(s, doctor, on=on)
        await s.commit()

    _s(tenant, lambda s: set_fee(s, D("400.00"), today))
    _s(tenant, lambda s: set_fee(s, D("450.00"), today + timedelta(days=10)))
    _s(tenant, lambda s: set_fee(s, D("460.00"), today + timedelta(days=10)))  # same day: amended

    async def fee(s, on):
        return await tariff.consultation_fee(s, await s.get(Doctor, doctor_id), rate_plan_id=None,
                                             facility_id=None, on=on)
    assert _s(tenant, lambda s: fee(s, today)) == D("400.00")
    assert _s(tenant, lambda s: fee(s, today + timedelta(days=9))) == D("400.00")
    assert _s(tenant, lambda s: fee(s, today + timedelta(days=10))) == D("460.00")
    rows = _run(_fetch(tenant, "SELECT p.effective_from, p.effective_to FROM service_prices p JOIN services s"
                               " ON s.id = p.service_id WHERE s.doctor_id = :d ORDER BY p.effective_from",
                       d=doctor_id))
    assert [(r["effective_from"], r["effective_to"]) for r in rows] == [
        (today, today + timedelta(days=9)), (today + timedelta(days=10), None)]


# ── billing reads the tariff ──────────────────────────────────────────────────

def _patient(schema, plan_id=None):
    patient_id = uuid.uuid4()
    _run(_exec(schema, "INSERT INTO patients (id, uhid, first_name, last_name, gender, phone, rate_plan_id)"
                       " VALUES (:p, :u, 'Test', 'Tariff', 'female', '9000000013', :r)",
               p=patient_id, u=f"A13-{uuid.uuid4().hex[:8]}", r=plan_id))
    return patient_id


def _doctor_with_fee(schema, fee):
    doctor_id = uuid.uuid4()
    _run(_exec(schema, "INSERT INTO doctors (id, user_id, full_name, specialization, consultation_fee)"
                       " VALUES (:d, :u, 'Dr Tariff', 'GM', :f)", d=doctor_id, u=uuid.uuid4(), f=fee))

    async def go(s):
        await tariff.sync_doctor_fee(s, await s.get(Doctor, doctor_id), on=LONG_AGO)
        await s.commit()
    _s(schema, go)
    return doctor_id


def _doctor_service(schema, doctor_id):
    return _one(schema, "SELECT id FROM services WHERE doctor_id = :d", d=doctor_id)["id"]


@pytest.fixture
def no_payment_side_effects(monkeypatch):
    from app.api.v1 import appointments as appointments_api
    from app.core import config as config_module

    class _SettingsWithRazorpayKey:
        # Settings lost RAZORPAY_KEY_ID in e54c9da but check-in still reads it (pre-existing; reported, not A-13).
        RAZORPAY_KEY_ID = "rzp_test_dummy"

        def __getattr__(self, name):
            return getattr(real_settings, name)
    real_settings = config_module.settings
    monkeypatch.setattr(config_module, "settings", _SettingsWithRazorpayKey())

    async def _feature_ok(*args, **kwargs):
        return None

    async def _no_broadcast(*args, **kwargs):
        return None
    monkeypatch.setattr(queue_api, "ensure_feature_enabled", _feature_ok)
    for module in (queue_api, appointments_api):
        monkeypatch.setattr(module, "create_razorpay_order", lambda **kwargs: None)
        monkeypatch.setattr(module.ws_manager, "broadcast", _no_broadcast)


def _appointment(schema, doctor_id, patient_id):
    appt_id = uuid.uuid4()
    _run(_exec(schema, "INSERT INTO appointments (id, patient_id, uhid, doctor_id, slot_time, status, type, channel,"
                       " appt_type, slot_kind, facility_id) VALUES (:a, :p, (SELECT uhid FROM patients WHERE id = :p),"
                       " :d, now(), 'scheduled', 'phone', 'phone', 'opd', 'slot',"
                       " (SELECT id FROM facilities WHERE is_default))", a=appt_id, p=patient_id, d=doctor_id))
    return appt_id


def _check_in(schema, appt_id):
    from app.api.v1.appointments import checkin_appointment
    from app.schemas.appointment import CheckInBody
    return _s(schema, lambda s: checkin_appointment(appt_id, body=CheckInBody(), session=s,
                                                    current_user=_user(schema, "receptionist"),
                                                    facility_id=_facility_id))


def test_check_in_invoice_uses_patient_plan_price_and_visit_records_plan(tenant, no_payment_side_effects):
    global _facility_id
    _facility_id = _facility(tenant)
    doctor_id = _doctor_with_fee(tenant, 600)
    staff = _plan(tenant, f"STF{uuid.uuid4().hex[:6]}", "staff")
    _price(tenant, _doctor_service(tenant, doctor_id), staff, "150.00")
    _run(_exec(tenant, "UPDATE doctors SET consultation_fee = 999 WHERE id = :d", d=doctor_id))  # not read

    result = _check_in(tenant, _appointment(tenant, doctor_id, _patient(tenant, staff)))
    assert _one(tenant, "SELECT rate_plan_id FROM visits WHERE id = :v", v=result.visit_id)["rate_plan_id"] == staff
    invoice = _one(tenant, "SELECT total, line_items FROM invoices WHERE visit_id = :v", v=result.visit_id)
    assert D(str(invoice["total"])) == D("150.00")
    assert D(str(invoice["line_items"][0]["amount"])) == D("150.00")

    result = _check_in(tenant, _appointment(tenant, doctor_id, _patient(tenant)))
    assert _one(tenant, "SELECT rate_plan_id FROM visits WHERE id = :v", v=result.visit_id)["rate_plan_id"] == \
        _general(tenant)
    invoice = _one(tenant, "SELECT total FROM invoices WHERE visit_id = :v", v=result.visit_id)
    assert D(str(invoice["total"])) == D("600.00")


def test_walkin_token_visit_records_patient_plan(tenant, no_payment_side_effects):
    """Fee-free doctor: a paid walk-in currently fails on main (Invoice has no billing_started_at; reported)."""
    doctor_id = _doctor_with_fee(tenant, 0)
    corp = _plan(tenant, f"WLK{uuid.uuid4().hex[:6]}")
    payload = QueueTokenCreate(patient_id=_patient(tenant, corp), queue_type="registration", doctor_id=doctor_id)
    token = _s(tenant, lambda s: issue_token(payload, session=s, current_user=_user(tenant, "receptionist")))
    assert _one(tenant, "SELECT rate_plan_id FROM visits WHERE id = :v", v=token.visit_id)["rate_plan_id"] == corp
    assert _one(tenant, "SELECT count(*) AS n FROM invoices WHERE visit_id = :v", v=token.visit_id)["n"] == 0


_facility_id = None


def test_lab_order_snapshot_uses_visit_plan_price(tenant):
    lab_id = uuid.uuid4()
    code = f"T{uuid.uuid4().hex[:6]}".upper()
    _run(_exec(tenant, "INSERT INTO lab_test_master (id, code, name, price, is_active)"
                       " VALUES (:l, :c, 'Lipid', 700, true)", l=lab_id, c=code))

    async def sync(s):
        await tariff.sync_lab_test_price(s, await s.get(LabTestMaster, lab_id), on=LONG_AGO)
        await s.commit()
    _s(tenant, sync)
    corp = _plan(tenant, f"LAB{uuid.uuid4().hex[:6]}")
    service_id = _one(tenant, "SELECT id FROM services WHERE lab_test_id = :l", l=lab_id)["id"]
    _price(tenant, service_id, corp, "560.00")

    snap = _s(tenant, lambda s: snapshot_lab_test(s, lab_id, rate_plan_id=corp, facility_id=None,
                                                  on=date(2026, 12, 3)))
    assert D(str(snap["price"])) == D("560.00")
    assert snap["rate_plan_id"] == str(corp)
    snap = _s(tenant, lambda s: snapshot_lab_test(s, lab_id))
    assert D(str(snap["price"])) == D("700.00")


# ── API ───────────────────────────────────────────────────────────────────────

def test_write_endpoints_are_admin_only():
    from app.api.v1.tariff import READ_ROLES, WRITE_ROLES
    assert WRITE_ROLES == ("hospital_admin",)
    assert "operations_manager" not in READ_ROLES  # no billing figures for that role
    assert {"receptionist", "billing_officer", "hospital_admin"} <= set(READ_ROLES)


def test_price_quote_endpoint(tenant):
    svc = _service(tenant, f"NEB-{uuid.uuid4().hex[:6]}")
    _price(tenant, svc, _general(tenant), "120.00")
    quote = _s(tenant, lambda s: tariff_api.price_quote(service_id=svc, rate_plan_id=None, facility_id=None,
                                                        on=date(2026, 12, 3), session=s,
                                                        current_user=_user(tenant, "receptionist")))
    assert quote.price == D("120.00")
    with pytest.raises(HTTPException) as exc:
        _s(tenant, lambda s: tariff_api.price_quote(service_id=svc, rate_plan_id=None, facility_id=None,
                                                    on=date(1990, 1, 1), session=s,
                                                    current_user=_user(tenant, "receptionist")))
    assert exc.value.status_code == 404
