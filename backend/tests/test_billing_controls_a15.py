"""A-15: discount limits and approval, bill cancellation, credit notes."""
import uuid
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import DBAPIError

from app.api.v1 import billing as billing_api
from app.api.v1 import queue as queue_api
from app.api.v1.billing import (
    approve_request,
    cancel_invoice,
    create_credit_note,
    create_invoice,
    pay_invoice,
    refund_invoice,
    reject_request,
    request_invoice_discount,
    set_discount_limit,
)
from app.api.v1.queue import issue_token
from app.schemas.invoice import (
    ApprovalDecision,
    CreditNoteCreate,
    CreditNoteLineCreate,
    DiscountLimitWrite,
    DiscountRequestCreate,
    InvoiceCreate,
    InvoicePayment,
    LineItem,
    RefundCreate,
)
from app.schemas.queue import QueueTokenCreate
from app.services.tenant_provisioning import run_tenant_migrations_sync
from tests.test_facilities_a06 import _alembic, _drop, _exec, _fetch, _register, _run
from tests.test_walkins_a09 import _with_session

D = Decimal


@pytest.fixture(scope="module")
def tenant():
    schema = f"a15_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        run_tenant_migrations_sync(schema)
        yield schema
    finally:
        _run(_drop(schema))


@pytest.fixture(autouse=True)
def _no_gateway(monkeypatch):
    async def _no_keys(session, tenant_schema):
        return None

    async def _broadcast(*_a, **_k):
        return None

    async def _feature_ok(*_a, **_k):
        return None

    for module in (queue_api, billing_api):
        monkeypatch.setattr(module, "tenant_razorpay_keys", _no_keys)
        monkeypatch.setattr(module.ws_manager, "broadcast", _broadcast)
    monkeypatch.setattr(queue_api, "ensure_feature_enabled", _feature_ok)

    async def _no_shift(*_a, **_k):  # A-16 shifts are tested in test_cash_shifts_a16
        return None
    monkeypatch.setattr(billing_api, "require_open_shift", _no_shift)


def _user(schema, role="billing_officer"):
    return {"sub": str(uuid.uuid4()), "role": role, "tenant_schema": schema, "timezone": "Asia/Kolkata"}


def _call(schema, fn):
    return _run(_with_session(schema, fn))


def _bill(schema, fee=1000):
    doctor_id, patient_id = uuid.uuid4(), uuid.uuid4()
    _run(_exec(schema, "INSERT INTO doctors (id, user_id, full_name, specialization, consultation_fee)"
                       " VALUES (:d, :u, 'Dr Ctl', 'GM', :f)", d=doctor_id, u=uuid.uuid4(), f=fee))
    _run(_exec(schema, "INSERT INTO patients (id, uhid, first_name, last_name, gender, phone)"
                       " VALUES (:p, :u, 'Test', 'Ctl', 'female', '9000000015')", p=patient_id,
               u=f"CT-{uuid.uuid4().hex[:8]}"))
    payload = QueueTokenCreate(patient_id=patient_id, doctor_id=doctor_id, queue_type="registration")
    token = _call(schema, lambda s: issue_token(payload, session=s, current_user=_user(schema, "receptionist")))
    [row] = _run(_fetch(schema, "SELECT id FROM invoices WHERE visit_id = :v", v=token.visit_id))
    return row["id"], token.visit_id


def _invoice(schema, invoice_id):
    [row] = _run(_fetch(schema, "SELECT * FROM invoices WHERE id = :i", i=invoice_id))
    return row


def _limit(schema, role, pct, amount):
    _call(schema, lambda s: set_discount_limit(role, DiscountLimitWrite(max_percent=pct, max_amount=amount),
                                               session=s, current_user=_user(schema, "hospital_admin")))


def _status(exc_info):
    return exc_info.value.status_code


# ── discounts ─────────────────────────────────────────────────────────────────

def test_discount_within_limit_is_applied_and_over_limit_waits_for_approval(tenant):
    _limit(tenant, "receptionist", D("10"), D("150"))
    invoice_id, _ = _bill(tenant, 1000)
    clerk = _user(tenant, "receptionist")

    req = _call(tenant, lambda s: request_invoice_discount(
        invoice_id, DiscountRequestCreate(amount=D("100"), reason="staff family"), session=s, current_user=clerk))
    assert req.status == "APPROVED"
    inv = _invoice(tenant, invoice_id)
    assert (inv["discount"], inv["total"]) == (D("100.00"), D("900.00"))

    # cumulative 100 + 100 = 20 % > 10 %: blocked until approved
    req = _call(tenant, lambda s: request_invoice_discount(
        invoice_id, DiscountRequestCreate(amount=D("100"), reason="hardship"), session=s, current_user=clerk))
    assert req.status == "PENDING"
    assert _invoice(tenant, invoice_id)["total"] == D("900.00")
    with pytest.raises(HTTPException) as exc:  # one pending request at a time
        _call(tenant, lambda s: request_invoice_discount(
            invoice_id, DiscountRequestCreate(percent=D("1"), reason="again"), session=s, current_user=clerk))
    assert _status(exc) == 409
    with pytest.raises(HTTPException) as exc:  # the requester cannot approve, nor an approver below the amount
        _call(tenant, lambda s: approve_request(req.id, ApprovalDecision(), session=s, current_user={**clerk, "role": "billing_officer"}))
    assert _status(exc) == 403
    with pytest.raises(HTTPException) as exc:  # billing_officer has no limit configured (0)
        _call(tenant, lambda s: approve_request(req.id, ApprovalDecision(), session=s, current_user=_user(tenant)))
    assert _status(exc) == 403

    approved = _call(tenant, lambda s: approve_request(req.id, ApprovalDecision(note="ok"), session=s,
                                                       current_user=_user(tenant, "hospital_admin")))
    assert approved.status == "APPROVED"
    inv = _invoice(tenant, invoice_id)
    assert (inv["discount"], inv["total"]) == (D("200.00"), D("800.00"))
    audit = _run(_fetch(tenant, "SELECT action FROM audit_logs WHERE resource_id = :i", i=str(invoice_id)))
    assert {"DISCOUNT", "REQUEST_DISCOUNT", "APPROVE_DISCOUNT"} <= {a["action"] for a in audit}


def test_rejected_discount_changes_nothing(tenant):
    invoice_id, _ = _bill(tenant, 500)
    req = _call(tenant, lambda s: request_invoice_discount(
        invoice_id, DiscountRequestCreate(percent=D("50"), reason="asked"), session=s,
        current_user=_user(tenant, "receptionist")))
    assert req.status == "PENDING"
    out = _call(tenant, lambda s: reject_request(req.id, ApprovalDecision(note="no"), session=s,
                                                 current_user=_user(tenant, "hospital_admin")))
    assert out.status == "REJECTED"
    assert _invoice(tenant, invoice_id)["total"] == D("500.00")


def test_inline_discount_over_limit_is_blocked(tenant):
    invoice_id, visit_id = _bill(tenant, 400)
    with pytest.raises(HTTPException) as exc:
        _call(tenant, lambda s: create_invoice(
            InvoiceCreate(visit_id=visit_id, discount=50, line_items=[LineItem(description="Dressing", amount=D("200"))]),
            session=s, current_user=_user(tenant)))  # billing_officer: no limit configured = 0
    assert _status(exc) == 403
    assert _invoice(tenant, invoice_id)["total"] == D("400.00")
    # a hospital admin is not limited
    bill = _call(tenant, lambda s: create_invoice(
        InvoiceCreate(visit_id=visit_id, discount=50, line_items=[LineItem(description="Dressing", amount=D("200"))]),
        session=s, current_user=_user(tenant, "hospital_admin")))
    assert D(str(bill.total)) == D("550.00")


def test_discount_with_gst_recomputes_tax_on_the_discounted_value(tenant):
    invoice_id, visit_id = _bill(tenant, 100)
    _call(tenant, lambda s: create_invoice(
        InvoiceCreate(visit_id=visit_id, line_items=[LineItem(description="Procedure", amount=D("1000"), gst_rate=D("18"))]),
        session=s, current_user=_user(tenant, "hospital_admin")))
    _call(tenant, lambda s: request_invoice_discount(
        invoice_id, DiscountRequestCreate(amount=D("110"), reason="corporate"), session=s,
        current_user=_user(tenant, "hospital_admin")))
    lines = _run(_fetch(tenant, "SELECT discount, taxable_value, cgst, sgst, total FROM invoice_lines"
                                " WHERE invoice_id = :i ORDER BY line_no", i=invoice_id))
    assert [li["discount"] for li in lines] == [D("10.00"), D("100.00")]
    assert (lines[1]["taxable_value"], lines[1]["cgst"], lines[1]["total"]) == (D("900.00"), D("81.00"), D("1062.00"))
    inv = _invoice(tenant, invoice_id)
    assert inv["total"] == sum(li["total"] for li in lines) == inv["subtotal"] - inv["discount"] + inv["tax"]


# ── cancellation ──────────────────────────────────────────────────────────────

def test_cancellation_needs_reason_and_admin_approval_and_the_bill_is_then_immutable(tenant):
    invoice_id, visit_id = _bill(tenant, 300)
    officer = _user(tenant)
    resp = _call(tenant, lambda s: cancel_invoice(invoice_id, RefundCreate(reason="registered twice"), session=s,
                                                  current_user=officer))
    assert resp.status_code == 202
    assert _invoice(tenant, invoice_id)["status"] == "draft"
    [req] = _run(_fetch(tenant, "SELECT id FROM billing_approval_requests WHERE invoice_id = :i AND kind = 'CANCELLATION'",
                        i=invoice_id))
    admin = _user(tenant, "hospital_admin")
    _call(tenant, lambda s: approve_request(req["id"], ApprovalDecision(), session=s, current_user=admin))
    inv = _invoice(tenant, invoice_id)
    assert inv["status"] == "cancelled" and inv["cancel_reason"] == "registered twice"
    assert str(inv["cancelled_by"]) == officer["sub"] and str(inv["cancel_approved_by"]) == admin["sub"]

    with pytest.raises(HTTPException):  # no payments
        _call(tenant, lambda s: pay_invoice(invoice_id, InvoicePayment(payment_method="cash"), session=s,
                                            current_user=officer))
    with pytest.raises(DBAPIError):  # database refuses any change to a cancelled bill or its lines
        _run(_exec(tenant, "UPDATE invoices SET total = 1 WHERE id = :i", i=invoice_id))
    with pytest.raises(DBAPIError):
        _run(_exec(tenant, "UPDATE invoice_lines SET total = 1 WHERE invoice_id = :i", i=invoice_id))
    # a new charge for the visit opens a new bill
    bill = _call(tenant, lambda s: create_invoice(
        InvoiceCreate(visit_id=visit_id, line_items=[LineItem(description="Re-billed", amount=D("300"))]),
        session=s, current_user=admin))
    assert bill.id != invoice_id
    audit = {a["action"] for a in _run(_fetch(tenant, "SELECT action FROM audit_logs WHERE resource_id = :i", i=str(invoice_id)))}
    assert {"REQUEST_CANCEL", "APPROVE_CANCELLATION"} <= audit


def test_admin_cancels_directly_and_paid_bills_cannot_be_cancelled(tenant):
    invoice_id, _ = _bill(tenant, 200)
    admin = _user(tenant, "hospital_admin")
    with pytest.raises(HTTPException) as exc:
        _call(tenant, lambda s: cancel_invoice(invoice_id, RefundCreate(reason="  "), session=s, current_user=admin))
    assert _status(exc) == 422
    inv = _call(tenant, lambda s: cancel_invoice(invoice_id, RefundCreate(reason="duplicate"), session=s, current_user=admin))
    assert inv.status == "cancelled" and str(inv.cancel_approved_by) == admin["sub"]

    paid_id, _ = _bill(tenant, 200)
    _call(tenant, lambda s: pay_invoice(paid_id, InvoicePayment(payment_method="cash", amount=50), session=s,
                                        current_user=admin))
    with pytest.raises(HTTPException) as exc:  # partially paid: money collected
        _call(tenant, lambda s: cancel_invoice(paid_id, RefundCreate(reason="x y z"), session=s, current_user=admin))
    assert _status(exc) == 409


# ── credit notes ──────────────────────────────────────────────────────────────

def _paid_bill_with_gst(schema):
    invoice_id, visit_id = _bill(schema, 500)
    admin = _user(schema, "hospital_admin")
    _call(schema, lambda s: create_invoice(
        InvoiceCreate(visit_id=visit_id, line_items=[LineItem(description="Procedure", amount=D("999.99"), gst_rate=D("18"))]),
        session=s, current_user=admin))
    _call(schema, lambda s: pay_invoice(invoice_id, InvoicePayment(payment_method="cash"), session=s, current_user=admin))
    lines = _run(_fetch(schema, "SELECT id, total, cgst FROM invoice_lines WHERE invoice_id = :i ORDER BY line_no",
                        i=invoice_id))
    return invoice_id, lines


def test_partial_credit_note_carries_proportional_gst_and_reconciles(tenant):
    invoice_id, lines = _paid_bill_with_gst(tenant)
    officer = _user(tenant)
    proc = lines[1]  # 999.99 + 18 % = 1179.99
    note = _call(tenant, lambda s: create_credit_note(invoice_id, CreditNoteCreate(
        reason="procedure not done in full", lines=[CreditNoteLineCreate(invoice_line_id=proc["id"], amount=D("500"))]),
        session=s, current_user=officer))
    assert note["credit_note_number"].startswith("CN-")
    [line] = note["lines"]
    assert line.cgst == line.sgst == D("38.14")  # 90.00 × 500 / 1179.99
    assert line.taxable_value + line.cgst + line.sgst + line.igst == line.total == note["total"] == D("500.00")
    refund = _run(_fetch(tenant, "SELECT amount, credit_note_id FROM refunds WHERE invoice_id = :i", i=invoice_id))
    assert refund == [{"amount": D("500.00"), "credit_note_id": note["id"]}]
    inv = _invoice(tenant, invoice_id)
    assert (inv["status"], inv["refunded_amount"]) == ("paid", D("500.00"))

    with pytest.raises(HTTPException) as exc:  # more than is left on the line
        _call(tenant, lambda s: create_credit_note(invoice_id, CreditNoteCreate(
            reason="again", lines=[CreditNoteLineCreate(invoice_line_id=proc["id"], amount=D("680"))]),
            session=s, current_user=officer))
    assert _status(exc) == 400

    # the rest in full: everything credited equals everything paid, line by line
    _call(tenant, lambda s: refund_invoice(invoice_id, RefundCreate(reason="patient left"), session=s, _=officer))
    inv = _invoice(tenant, invoice_id)
    assert (inv["status"], inv["refunded_amount"]) == ("refunded", inv["paid_amount"])
    notes = _run(_fetch(tenant, "SELECT sum(total) AS total, sum(taxable_value + cgst + sgst + igst) AS parts"
                                " FROM credit_notes WHERE invoice_id = :i", i=invoice_id))[0]
    assert notes["total"] == notes["parts"] == inv["paid_amount"]
    per_line = _run(_fetch(tenant, "SELECT l.total, sum(c.total) AS credited FROM invoice_lines l"
                                   " JOIN credit_note_lines c ON c.invoice_line_id = l.id WHERE l.invoice_id = :i"
                                   " GROUP BY l.id, l.total", i=invoice_id))
    assert all(r["total"] == r["credited"] for r in per_line)
    refunds = _run(_fetch(tenant, "SELECT sum(amount) AS s FROM refunds WHERE invoice_id = :i", i=invoice_id))[0]
    assert refunds["s"] == inv["paid_amount"]


def test_credit_notes_only_on_paid_bills(tenant):
    invoice_id, _ = _bill(tenant, 100)
    with pytest.raises(HTTPException) as exc:
        _call(tenant, lambda s: create_credit_note(invoice_id, CreditNoteCreate(reason="not paid"), session=s,
                                                   current_user=_user(tenant)))
    assert _status(exc) == 409


# ── migration ─────────────────────────────────────────────────────────────────

def test_migration_backfills_refunded_amount_and_is_reversible():
    schema = f"a15m_{uuid.uuid4().hex[:8]}"
    _run(_register(schema))
    try:
        _alembic(schema, "upgrade", "0109")
        patient, visit, inv = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        _run(_exec(schema, "INSERT INTO patients (id, uhid, first_name, last_name, gender, phone)"
                           " VALUES (:p, 'M15', 'M', 'G', 'male', '9000000098')", p=patient))
        _run(_exec(schema, "INSERT INTO visits (id, patient_id, uhid, status, facility_id)"
                           " VALUES (:v, :p, 'M15', 'closed', (SELECT id FROM facilities WHERE is_default))", v=visit, p=patient))
        _run(_exec(schema, "INSERT INTO invoices (id, visit_id, uhid, subtotal, discount, tax, total, paid_amount, status,"
                           " source, created_at, updated_at) VALUES (:i, :v, 'M15', 300, 0, 0, 300, 300, 'refunded',"
                           " 'visit', now(), now())", i=inv, v=visit))
        _run(_exec(schema, "INSERT INTO refunds (id, invoice_id, amount, reason, status, refunded_at)"
                           " VALUES (gen_random_uuid(), :i, 300, 'r', 'completed', now())", i=inv))
        _alembic(schema, "upgrade", "head")
        assert _invoice(schema, inv)["refunded_amount"] == D("300.00")
        _alembic(schema, "downgrade", "0109")
        assert "refunded_amount" not in _invoice(schema, inv)
        _alembic(schema, "upgrade", "head")
    finally:
        _run(_drop(schema))
