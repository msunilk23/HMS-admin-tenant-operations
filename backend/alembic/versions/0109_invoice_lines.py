"""A-14: invoice lines with GST breakup and one open bill per visit (tenant schemas only).

* New table ``invoice_lines`` (see ``app.models.tenant.invoice.InvoiceLine``).
* Partial unique index ``uq_invoices_open_visit_bill``: at most one live (not cancelled/refunded) invoice with
  ``source = 'visit'`` per visit.
* Data:
  - For each visit, its latest live consultation invoice (``source`` 'consultation' or NULL) becomes the visit's
    consolidated bill (``source = 'visit'``). If such a bill is ``paid`` but ``paid_amount`` was never recorded
    (older desk/sync paths set only the status), ``paid_amount`` is set to ``total`` so that later lines are
    billed as a balance and the consultation is not charged twice.
  - Every invoice's JSON ``line_items`` is copied into ``invoice_lines``. Invoice headers (subtotal, discount,
    tax, total) are not changed. Consultation/lab/manual lines: qty 1, rate = amount, GST 0 %; a header discount
    is spread over the lines in proportion to their amounts (a waived follow-up keeps rate = fee and
    discount = fee); a header tax on a non-pharmacy invoice becomes one "Tax (no GST breakup)" line.
    Pharmacy lines are tax-inclusive at MRP with the product GST rate captured at billing (``gst_pct``).
    After the copy, the sum of line totals equals the header total for every invoice whose header was
    internally consistent.

Downgrade drops the table and the index and turns visit bills back into consultation invoices. The JSON
``line_items`` column is kept up to date by the application, so nothing is lost.
"""
from __future__ import annotations

import json
import uuid
from decimal import ROUND_HALF_UP, Decimal

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0109"
down_revision = "0108"
branch_labels = None
depends_on = None

CENT = Decimal("0.01")
PHARMACY_SOURCES = ("pharmacy", "pharmacy_dispense")


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _has_table(bind) -> bool:
    return sa.inspect(bind).has_table("invoice_lines", schema=_schema(bind))


def _q(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _d(value) -> Decimal:
    try:
        return Decimal(str(value if value is not None else 0))
    except Exception:  # noqa: BLE001 — malformed legacy JSON amount
        return Decimal("0")


def _line(invoice_id, line_no, *, source, source_ref, description, qty, rate, discount, gst, inclusive, details):
    qty, rate, discount, gst = _d(qty) or Decimal("1"), _q(_d(rate)), _q(_d(discount)), _d(gst)
    if qty <= 0:
        qty = Decimal("1")
    net = _q(qty * rate) - discount
    if inclusive:
        taxable = _q(net * 100 / (100 + gst))
        half = _q(taxable * gst / 200)
        taxable = net - 2 * half
    else:
        taxable = net
        half = _q(taxable * gst / 200)
    return {
        "id": uuid.uuid4(), "invoice_id": invoice_id, "line_no": line_no, "source": source, "source_ref": source_ref,
        "description": (description or "Charge")[:300], "hsn_sac": None, "qty": qty, "rate": rate,
        "discount": discount, "taxable_value": taxable, "gst_rate": _q(gst), "cgst": half, "sgst": half,
        "igst": Decimal("0"), "total": taxable + 2 * half, "tax_inclusive": inclusive,
        "details": json.dumps(details) if details else None,
    }


def _lines_for(row) -> list[dict]:
    items = row.line_items or []
    if isinstance(items, str):
        items = json.loads(items)
    items = [li for li in items if isinstance(li, dict)]
    source = row.source or "consultation"
    out: list[dict] = []
    if source in PHARMACY_SOURCES:
        seen: set[str] = set()
        for n, li in enumerate(items, start=1):
            qty = _d(li.get("qty", 1))
            mrp = _d(li.get("mrp", 0))
            total = _d(li.get("total", qty * mrp))
            rate = mrp if qty > 0 and _q(qty * mrp) >= _q(total) else total
            line_qty = qty if rate == mrp else Decimal("1")
            discount = _q(line_qty * _q(rate)) - _q(total)
            ref = str(li.get("dispense_item_id") or "")
            ref = ref if ref and ref not in seen else f"legacy-{n}"
            seen.add(ref)
            out.append(_line(row.id, n, source="pharmacy", source_ref=str(ref), description=li.get("name"),
                             qty=line_qty, rate=rate, discount=max(discount, Decimal("0")),
                             gst=li.get("gst_pct", 0), inclusive=True,
                             details={k: v for k, v in li.items() if k in (
                                 "dispense_item_id", "prescription_item_id", "name", "mfr", "batch", "expiry",
                                 "mrp", "gst_pct", "dis_pct")}))
        return out

    line_source = {"lab": "lab", "consultation": "consultation", "visit": "consultation"}.get(source, "other")
    amounts = [_q(_d(li.get("amount", 0))) for li in items]
    header_discount = _q(_d(row.discount))
    discounts = [Decimal("0")] * len(items)
    rates = list(amounts)
    gross = sum(amounts, Decimal("0"))
    if header_discount > 0 and items:
        if gross == 0 and len(items) == 1:  # waived follow-up: ₹0 line, the fee recorded as the discount
            rates[0] = header_discount
            discounts[0] = header_discount
        elif header_discount <= gross:
            paise = int(header_discount * 100)
            shares = [a * paise / gross for a in amounts]
            floors = [int(s) for s in shares]
            for i in sorted(range(len(items)), key=lambda i: shares[i] - floors[i], reverse=True)[:paise - sum(floors)]:
                floors[i] += 1
            discounts = [Decimal(f) / 100 for f in floors]
    for n, (li, rate, discount) in enumerate(zip(items, rates, discounts), start=1):
        if line_source == "lab" and row.lab_order_id:
            ref = f"{row.lab_order_id}:{n}"
        else:
            ref = f"legacy-{n}"
        details = {k: v for k, v in li.items() if k in ("test_id", "test_code")}
        out.append(_line(row.id, n, source=line_source, source_ref=ref, description=li.get("description"),
                         qty=1, rate=rate, discount=discount, gst=0, inclusive=False, details=details))
    header_tax = _q(_d(row.tax))
    if header_tax > 0:
        out.append(_line(row.id, len(out) + 1, source="other", source_ref="legacy-tax",
                         description="Tax (no GST breakup)", qty=1, rate=header_tax, discount=0, gst=0,
                         inclusive=False, details=None))
    return out


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or _has_table(bind):
        return
    op.create_table(
        "invoice_lines",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("invoice_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("invoices.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("line_no", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("source_ref", sa.String(120), nullable=True),
        sa.Column("service_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("services.id"), nullable=True),
        sa.Column("description", sa.String(300), nullable=False),
        sa.Column("hsn_sac", sa.String(20), nullable=True),
        sa.Column("qty", sa.Numeric(12, 3), nullable=False),
        sa.Column("rate", sa.Numeric(12, 2), nullable=False),
        sa.Column("discount", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("taxable_value", sa.Numeric(12, 2), nullable=False),
        sa.Column("gst_rate", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("cgst", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("sgst", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("igst", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("total", sa.Numeric(12, 2), nullable=False),
        sa.Column("tax_inclusive", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("details", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("invoice_id", "line_no", name="uq_invoice_lines_invoice_line_no"),
        sa.UniqueConstraint("invoice_id", "source", "source_ref", name="uq_invoice_lines_source_ref"),
        sa.CheckConstraint("qty > 0", name="ck_invoice_lines_qty"),
        sa.CheckConstraint("rate >= 0 AND discount >= 0", name="ck_invoice_lines_amounts"),
        sa.CheckConstraint("gst_rate >= 0 AND gst_rate <= 100", name="ck_invoice_lines_gst_rate"),
    )
    op.create_index("ix_invoice_lines_invoice_id", "invoice_lines", ["invoice_id"])
    op.create_index("ix_invoice_lines_source_ref", "invoice_lines", ["source_ref"])
    op.create_index("ix_invoice_lines_service_id", "invoice_lines", ["service_id"])

    # ── data: visit bills ─────────────────────────────────────────────────────
    bind.execute(sa.text(
        "UPDATE invoices SET source = 'visit',"
        "  paid_amount = CASE WHEN status = 'paid' AND paid_amount < total THEN total ELSE paid_amount END"
        " WHERE id IN (SELECT DISTINCT ON (visit_id) id FROM invoices"
        "   WHERE COALESCE(source, 'consultation') = 'consultation' AND status NOT IN ('cancelled', 'refunded')"
        "   ORDER BY visit_id, created_at DESC, id)"))
    op.create_index("uq_invoices_open_visit_bill", "invoices", ["visit_id"], unique=True,
                    postgresql_where=sa.text("source = 'visit' AND status NOT IN ('cancelled', 'refunded')"))

    # ── data: JSON line_items → invoice_lines ─────────────────────────────────
    lines_table = sa.table("invoice_lines", *[sa.column(c) for c in (
        "id", "invoice_id", "line_no", "source", "source_ref", "description", "hsn_sac", "qty", "rate", "discount",
        "taxable_value", "gst_rate", "cgst", "sgst", "igst", "total", "tax_inclusive")],
        sa.column("details", postgresql.JSONB()))
    rows = bind.execute(sa.text(
        "SELECT id, source, line_items, discount, tax, lab_order_id FROM invoices"
        " WHERE line_items IS NOT NULL ORDER BY created_at, id")).fetchall()
    batch: list[dict] = []
    for row in rows:
        for line in _lines_for(row):
            line["details"] = json.loads(line["details"]) if line["details"] else None
            batch.append(line)
        if len(batch) >= 500:
            op.bulk_insert(lines_table, batch)
            batch = []
    if batch:
        op.bulk_insert(lines_table, batch)


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or not _has_table(bind):
        return
    op.drop_index("uq_invoices_open_visit_bill", table_name="invoices")
    bind.execute(sa.text("UPDATE invoices SET source = 'consultation' WHERE source = 'visit'"))
    op.drop_table("invoice_lines")
