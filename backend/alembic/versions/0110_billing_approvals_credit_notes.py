"""A-15: discount limits and approvals, bill cancellation, credit notes (tenant schemas only).

* ``billing_discount_limits`` — per role, the largest discount (percent of the bill's gross and amount) a user may
  give without approval. No row = 0 (every discount needs approval); ``hospital_admin`` is never limited.
* ``billing_approval_requests`` — discount or cancellation requests awaiting an approver; one pending request per
  invoice and kind.
* ``invoices`` gains ``cancelled_at``, ``cancelled_by``, ``cancel_reason``, ``cancel_approved_by`` and
  ``refunded_amount``. Existing refunded invoices get ``refunded_amount`` from their refunds.
* ``credit_notes`` / ``credit_note_lines`` with a per-hospital number sequence (``CN-000001``); ``refunds`` gains
  ``credit_note_id``.
* Triggers make a cancelled invoice and its lines immutable.

Downgrade drops the triggers, tables and columns (refunds keep their amounts).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0110"
down_revision = "0109"
branch_labels = None
depends_on = None


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _has_table(bind) -> bool:
    return sa.inspect(bind).has_table("credit_notes", schema=_schema(bind))


def _uuid(name: str, *fk, nullable: bool = True, **kw) -> sa.Column:
    return sa.Column(name, postgresql.UUID(as_uuid=True), *fk, nullable=nullable, **kw)


def _money(name: str) -> sa.Column:
    return sa.Column(name, sa.Numeric(12, 2), nullable=False, server_default=sa.text("0"))


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or _has_table(bind):
        return
    op.create_table(
        "billing_discount_limits",
        _uuid("id", primary_key=True, nullable=False),
        sa.Column("role", sa.String(40), nullable=False, unique=True),
        sa.Column("max_percent", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("max_amount", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        _uuid("updated_by"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("max_percent >= 0 AND max_percent <= 100", name="ck_discount_limits_percent"),
        sa.CheckConstraint("max_amount >= 0", name="ck_discount_limits_amount"),
    )
    op.create_table(
        "billing_approval_requests",
        _uuid("id", primary_key=True, nullable=False),
        _uuid("invoice_id", sa.ForeignKey("invoices.id"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("percent", sa.Numeric(5, 2), nullable=True),
        sa.Column("reason", sa.Text(), nullable=False),
        _uuid("requested_by", nullable=False),
        sa.Column("requested_role", sa.String(40), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        _uuid("decided_by"),
        sa.Column("decided_role", sa.String(40), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.CheckConstraint("kind IN ('DISCOUNT', 'CANCELLATION')", name="ck_billing_approval_kind"),
        sa.CheckConstraint("status IN ('PENDING', 'APPROVED', 'REJECTED')", name="ck_billing_approval_status"),
    )
    op.create_index("ix_billing_approval_requests_invoice_id", "billing_approval_requests", ["invoice_id"])
    op.create_index("ix_billing_approval_requests_status", "billing_approval_requests", ["status"])
    op.create_index("uq_billing_approval_pending", "billing_approval_requests", ["invoice_id", "kind"], unique=True,
                    postgresql_where=sa.text("status = 'PENDING'"))

    op.add_column("invoices", sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("invoices", _uuid("cancelled_by"))
    op.add_column("invoices", sa.Column("cancel_reason", sa.Text(), nullable=True))
    op.add_column("invoices", _uuid("cancel_approved_by"))
    op.add_column("invoices", _money("refunded_amount"))
    bind.execute(sa.text(
        "UPDATE invoices i SET refunded_amount = r.amount FROM"
        " (SELECT invoice_id, sum(amount) AS amount FROM refunds GROUP BY invoice_id) r"
        " WHERE r.invoice_id = i.id"))

    bind.execute(sa.text("CREATE SEQUENCE IF NOT EXISTS credit_note_number_seq"))
    op.create_table(
        "credit_notes",
        _uuid("id", primary_key=True, nullable=False),
        sa.Column("credit_note_number", sa.String(30), nullable=False, unique=True),
        _uuid("invoice_id", sa.ForeignKey("invoices.id"), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        _money("taxable_value"), _money("cgst"), _money("sgst"), _money("igst"), _money("total"),
        _uuid("created_by"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("total > 0", name="ck_credit_notes_total"),
    )
    op.create_index("ix_credit_notes_invoice_id", "credit_notes", ["invoice_id"])
    op.create_table(
        "credit_note_lines",
        _uuid("id", primary_key=True, nullable=False),
        _uuid("credit_note_id", sa.ForeignKey("credit_notes.id", ondelete="CASCADE"), nullable=False),
        _uuid("invoice_line_id", sa.ForeignKey("invoice_lines.id"), nullable=False),
        sa.Column("description", sa.String(300), nullable=False),
        _money("taxable_value"), _money("cgst"), _money("sgst"), _money("igst"), _money("total"),
    )
    op.create_index("ix_credit_note_lines_credit_note_id", "credit_note_lines", ["credit_note_id"])
    op.create_index("ix_credit_note_lines_invoice_line_id", "credit_note_lines", ["invoice_line_id"])
    op.add_column("refunds", _uuid("credit_note_id"))
    op.create_foreign_key("fk_refunds_credit_note", "refunds", "credit_notes", ["credit_note_id"], ["id"])

    # ── a cancelled bill and its lines cannot change ──────────────────────────
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION invoices_cancelled_immutable() RETURNS trigger AS $$
        BEGIN
            IF OLD.status = 'cancelled' THEN
                RAISE EXCEPTION 'invoice % is cancelled and cannot be changed', OLD.id USING ERRCODE = 'check_violation';
            END IF;
            RETURN NEW;
        END $$ LANGUAGE plpgsql"""))
    bind.execute(sa.text(
        "CREATE TRIGGER trg_invoices_cancelled_immutable BEFORE UPDATE OR DELETE ON invoices"
        " FOR EACH ROW EXECUTE FUNCTION invoices_cancelled_immutable()"))
    bind.execute(sa.text("""
        CREATE OR REPLACE FUNCTION invoice_lines_cancelled_immutable() RETURNS trigger AS $$
        DECLARE inv uuid := COALESCE(NEW.invoice_id, OLD.invoice_id);
        BEGIN
            IF EXISTS (SELECT 1 FROM invoices WHERE id = inv AND status = 'cancelled') THEN
                RAISE EXCEPTION 'invoice % is cancelled and its lines cannot be changed', inv USING ERRCODE = 'check_violation';
            END IF;
            RETURN COALESCE(NEW, OLD);
        END $$ LANGUAGE plpgsql"""))
    bind.execute(sa.text(
        "CREATE TRIGGER trg_invoice_lines_cancelled_immutable BEFORE INSERT OR UPDATE OR DELETE ON invoice_lines"
        " FOR EACH ROW EXECUTE FUNCTION invoice_lines_cancelled_immutable()"))


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or not _has_table(bind):
        return
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_invoice_lines_cancelled_immutable ON invoice_lines"))
    bind.execute(sa.text("DROP FUNCTION IF EXISTS invoice_lines_cancelled_immutable()"))
    bind.execute(sa.text("DROP TRIGGER IF EXISTS trg_invoices_cancelled_immutable ON invoices"))
    bind.execute(sa.text("DROP FUNCTION IF EXISTS invoices_cancelled_immutable()"))
    op.drop_constraint("fk_refunds_credit_note", "refunds", type_="foreignkey")
    op.drop_column("refunds", "credit_note_id")
    op.drop_table("credit_note_lines")
    op.drop_table("credit_notes")
    bind.execute(sa.text("DROP SEQUENCE IF EXISTS credit_note_number_seq"))
    for column in ("refunded_amount", "cancel_approved_by", "cancel_reason", "cancelled_by", "cancelled_at"):
        op.drop_column("invoices", column)
    op.drop_index("uq_billing_approval_pending", table_name="billing_approval_requests")
    op.drop_table("billing_approval_requests")
    op.drop_table("billing_discount_limits")
