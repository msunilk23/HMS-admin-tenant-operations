"""A-16: cashier shifts and day-end closing (tenant schemas only).

* New table ``cashier_shifts`` (one OPEN shift per user, partial unique index).
* ``payments`` gains ``shift_id`` (FK) and ``collected_by``. Existing payments keep NULL: they predate shifts and
  appear in the day-end report under "not in a shift".

Downgrade drops the columns and the table.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0111"
down_revision = "0110"
branch_labels = None
depends_on = None


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _has_table(bind) -> bool:
    return sa.inspect(bind).has_table("cashier_shifts", schema=_schema(bind))


def _uuid(name: str, nullable: bool = True, **kw) -> sa.Column:
    return sa.Column(name, postgresql.UUID(as_uuid=True), nullable=nullable, **kw)


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or _has_table(bind):
        return
    op.create_table(
        "cashier_shifts",
        _uuid("id", primary_key=True, nullable=False),
        _uuid("user_id", nullable=False),
        sa.Column("user_role", sa.String(40), nullable=False),
        _uuid("facility_id"),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("opening_float", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        _uuid("closed_by"),
        sa.Column("counted", postgresql.JSONB(), nullable=True),
        sa.Column("system_totals", postgresql.JSONB(), nullable=True),
        sa.Column("variance", postgresql.JSONB(), nullable=True),
        sa.Column("total_counted", sa.Numeric(12, 2), nullable=True),
        sa.Column("total_system", sa.Numeric(12, 2), nullable=True),
        sa.Column("total_variance", sa.Numeric(12, 2), nullable=True),
        sa.Column("remarks", sa.Text(), nullable=True),
        sa.Column("reopened_at", sa.DateTime(timezone=True), nullable=True),
        _uuid("reopened_by"),
        sa.Column("reopen_reason", sa.Text(), nullable=True),
        sa.Column("close_history", postgresql.JSONB(), nullable=True),
        sa.CheckConstraint("status IN ('OPEN', 'CLOSED')", name="ck_cashier_shifts_status"),
        sa.CheckConstraint("opening_float >= 0", name="ck_cashier_shifts_float"),
    )
    op.create_index("ix_cashier_shifts_user_id", "cashier_shifts", ["user_id"])
    op.create_index("ix_cashier_shifts_facility_id", "cashier_shifts", ["facility_id"])
    op.create_index("uq_cashier_shifts_one_open_per_user", "cashier_shifts", ["user_id"], unique=True,
                    postgresql_where=sa.text("status = 'OPEN'"))
    op.add_column("payments", _uuid("shift_id"))
    op.add_column("payments", _uuid("collected_by"))
    op.create_foreign_key("fk_payments_shift", "payments", "cashier_shifts", ["shift_id"], ["id"])
    op.create_index("ix_payments_shift_id", "payments", ["shift_id"])
    op.create_index("ix_payments_collected_by", "payments", ["collected_by"])


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or not _has_table(bind):
        return
    op.drop_index("ix_payments_collected_by", table_name="payments")
    op.drop_index("ix_payments_shift_id", table_name="payments")
    op.drop_constraint("fk_payments_shift", "payments", type_="foreignkey")
    op.drop_column("payments", "collected_by")
    op.drop_column("payments", "shift_id")
    op.drop_table("cashier_shifts")
