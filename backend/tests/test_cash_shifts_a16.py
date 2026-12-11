"""A-16: cashier shifts and day-end cash closing."""
import asyncio
import uuid
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1 import billing as billing_api
from app.api.v1 import queue as queue_api
from app.api.v1.billing import admit_patient_manually, pay_invoice
from app.api.v1.cash_shifts import close_shift, day_end, my_current_shift, open_shift, reopen_shift
from app.api.v1.queue import issue_token
from app.models.tenant.invoice import Invoice
from app.schemas.cash_shift import ShiftClose, ShiftOpen, ShiftReopen
from app.schemas.invoice import InvoicePayment
from app.schemas.queue import QueueTokenCreate
from app.services import cash_shifts
from app.services.invoice_payments import apply_payment
from app.services.tenant_provisioning import run_tenant_migrations_sync
from tests.test_facilities_a06 import _alembic, _drop, _engine, _exec, _fetch, _register, _run
from tests.test_walkins_a09 import _with_session

D = Decimal


@pytest.fixture(scope="module")
def tenant():
    schema = f"a16_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        run_tenant_migrations_sync(schema)
        [fac] = _run(_fetch(schema, "SELECT id FROM facilities WHERE is_default"))
        yield schema, fac["id"]
    finally:
        _run(_drop(schema))


@pytest.fixture(autouse=True)
def _no_gateway(monkeypatch):
    async def _none(*_a, **_k):
        return None

    for module in (queue_api, billing_api):
        monkeypatch.setattr(module, "tenant_razorpay_keys", _none)
        monkeypatch.setattr(module.ws_manager, "broadcast", _none)
    monkeypatch.setattr(queue_api, "ensure_feature_enabled", _none)


def _user(tenant, role="billing_officer"):
    schema, facility_id = tenant
    return {"sub": str(uuid.uuid4()), "role": role, "tenant_schema": schema, "timezone": "Asia/Kolkata",
            "facility_id": str(facility_id)}


def _call(tenant, fn):
    return _run(_with_session(tenant[0], fn))


def _bill(tenant, fee):
    schema = tenant[0]
    doctor_id, patient_id = uuid.uuid4(), uuid.uuid4()
    _run(_exec(schema, "INSERT INTO doctors (id, user_id, full_name, specialization, consultation_fee)"
                       " VALUES (:d, :u, 'Dr Shift', 'GM', :f)", d=doctor_id, u=uuid.uuid4(), f=fee))
    _run(_exec(schema, "INSERT INTO patients (id, uhid, first_name, last_name, gender, phone)"
                       " VALUES (:p, :u, 'Test', 'Shift', 'male', '9000000016')", p=patient_id,
               u=f"SH-{uuid.uuid4().hex[:8]}"))
    payload = QueueTokenCreate(patient_id=patient_id, doctor_id=doctor_id, queue_type="registration")
    token = _call(tenant, lambda s: issue_token(payload, session=s, current_user=_user(tenant, "receptionist")))
    [row] = _run(_fetch(schema, "SELECT id FROM invoices WHERE visit_id = :v", v=token.visit_id))
    return row["id"]


def _pay(tenant, invoice_id, user, method="cash", amount=None):
    return _call(tenant, lambda s: pay_invoice(invoice_id, InvoicePayment(payment_method=method, amount=amount),
                                               session=s, current_user=user))


def test_payments_need_an_open_shift_and_totals_match_the_shift(tenant):
    cashier = _user(tenant)
    invoice_a, invoice_b, invoice_c = _bill(tenant, 500), _bill(tenant, 300), _bill(tenant, 400)
    with pytest.raises(HTTPException) as exc:
        _pay(tenant, invoice_a, cashier)
    assert exc.value.status_code == 409

    shift = _call(tenant, lambda s: open_shift(ShiftOpen(opening_float=D("1000")), session=s, current_user=cashier))
    with pytest.raises(HTTPException) as exc:  # one open shift per user
        _call(tenant, lambda s: open_shift(ShiftOpen(), session=s, current_user=cashier))
    assert exc.value.status_code == 409

    _pay(tenant, invoice_a, cashier, "cash", 200)
    _pay(tenant, invoice_a, cashier, "upi")          # 300
    _pay(tenant, invoice_b, cashier, "card")         # 300
    current = _call(tenant, lambda s: my_current_shift(session=s, current_user=cashier))
    assert current["collections"] == {"card": "300.00", "cash": "200.00", "upi": "300.00"}
    payments = _run(_fetch(tenant[0], "SELECT shift_id, collected_by, amount FROM payments WHERE shift_id = :s",
                           s=shift["id"]))
    assert sum(p["amount"] for p in payments) == D("800.00") == current["collected_total"]
    assert {str(p["collected_by"]) for p in payments} == {cashier["sub"]}

    with pytest.raises(HTTPException) as exc:  # variance without remarks
        _call(tenant, lambda s: close_shift(shift["id"], ShiftClose(counted={"cash": D("1150"), "upi": D("300"),
                                                                             "card": D("300")}),
                                            session=s, current_user=cashier))
    assert exc.value.status_code == 409
    closed = _call(tenant, lambda s: close_shift(
        shift["id"], ShiftClose(counted={"cash": D("1150"), "upi": D("300"), "card": D("300")}, remarks="50 short"),
        session=s, current_user=cashier))
    assert closed["system_totals"] == {"card": "300.00", "cash": "1200.00", "upi": "300.00"}  # cash incl. float
    assert closed["variance"]["cash"] == "-50.00" and closed["total_variance"] == D("-50.00")

    # closed shift: further payments are blocked
    with pytest.raises(HTTPException) as exc:
        _pay(tenant, invoice_c, cashier)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:  # nurse desk too
        _call(tenant, lambda s: admit_patient_manually(invoice_c, session=s, current_user=cashier))
    assert exc.value.status_code == 409


def test_only_an_admin_reopens_a_shift_and_the_earlier_close_is_kept(tenant):
    cashier = _user(tenant, "receptionist")
    shift = _call(tenant, lambda s: open_shift(ShiftOpen(), session=s, current_user=cashier))
    _call(tenant, lambda s: close_shift(shift["id"], ShiftClose(counted={}), session=s, current_user=cashier))
    with pytest.raises(cash_shifts.ShiftForbidden):
        _run(_with_session(tenant[0], lambda s: cash_shifts.reopen_shift(s, shift["id"], cashier, "forgot one")))
    reopened = _call(tenant, lambda s: reopen_shift(shift["id"], ShiftReopen(reason="late card slip"), session=s,
                                                    current_user=_user(tenant, "hospital_admin")))
    assert reopened["status"] == "OPEN" and len(reopened["close_history"]) == 1
    invoice_id = _bill(tenant, 100)
    _pay(tenant, invoice_id, cashier, "card")
    closed = _call(tenant, lambda s: close_shift(shift["id"], ShiftClose(counted={"card": D("100")}), session=s,
                                                 current_user=cashier))
    assert closed["variance"] == {"card": "0.00", "cash": "0.00"}


def test_concurrent_close_and_payment_never_lose_a_payment(tenant):
    """A payment racing the close is either in the closed shift's totals or refused — never outside both."""
    schema = tenant[0]
    for _ in range(4):
        cashier = _user(tenant)
        shift = _call(tenant, lambda s: open_shift(ShiftOpen(), session=s, current_user=cashier))
        invoice_id = _bill(tenant, 250)

        async def go():
            engine = _engine(schema)
            maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

            async def pay():
                async with maker() as s:
                    try:
                        sh = await cash_shifts.require_open_shift(s, cashier)
                        inv = await s.get(Invoice, invoice_id, with_for_update=True)
                        await asyncio.sleep(0.05)
                        await apply_payment(s, inv, amount=inv.balance, payment_method="cash", shift=sh)
                        await s.commit()
                        return "paid"
                    except cash_shifts.ShiftError:
                        return "refused"

            async def close():
                async with maker() as s:
                    await asyncio.sleep(0.02)
                    await cash_shifts.close_shift(s, shift["id"], cashier, counted={"cash": D("0")}, remarks="race")
                    await s.commit()
            try:
                outcome, _ = await asyncio.gather(pay(), close())
                return outcome
            finally:
                await engine.dispose()

        outcome = _run(go())
        [row] = _run(_fetch(schema, "SELECT system_totals FROM cashier_shifts WHERE id = :i", i=shift["id"]))
        paid = _run(_fetch(schema, "SELECT count(*) AS n FROM payments WHERE shift_id = :i", i=shift["id"]))[0]["n"]
        if outcome == "paid":
            assert paid == 1 and row["system_totals"]["cash"] == "250.00"
        else:
            assert paid == 0 and row["system_totals"]["cash"] == "0.00"


def test_day_end_report_totals_by_user_and_mode(tenant):
    a, b = _user(tenant), _user(tenant, "receptionist")
    for user in (a, b):
        _call(tenant, lambda s, u=user: open_shift(ShiftOpen(), session=s, current_user=u))
    _pay(tenant, _bill(tenant, 120), a, "cash")
    _pay(tenant, _bill(tenant, 80), b, "upi")
    _pay(tenant, _bill(tenant, 40), b, "cash")
    report = _call(tenant, lambda s: day_end(day=None, facility_id=None, session=s, current_user=_user(tenant, "hospital_admin")))
    mine = {k: v for k, v in report["collections_by_user"].items() if k in (a["sub"], b["sub"])}
    assert mine == {a["sub"]: {"cash": "120.00"}, b["sub"]: {"cash": "40.00", "upi": "80.00"}}
    shifts = _run(_fetch(tenant[0], "SELECT id FROM cashier_shifts"))
    totals = _run(_fetch(tenant[0], "SELECT payment_method, sum(amount) AS s FROM payments WHERE shift_id IS NOT NULL"
                                    " GROUP BY payment_method"))
    assert report["collections_by_mode"] == {t["payment_method"]: str(t["s"]) for t in totals}
    assert report["collections_total"] == sum(t["s"] for t in totals)
    assert len(report["shifts"]) == len(shifts)


def test_migration_is_reversible():
    schema = f"a16m_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        _alembic(schema, "upgrade", "head")
        _alembic(schema, "downgrade", "0110")
        assert _run(_fetch(schema, "SELECT to_regclass('cashier_shifts') AS t")) == [{"t": None}]
        _alembic(schema, "upgrade", "head")
    finally:
        _run(_drop(schema))
