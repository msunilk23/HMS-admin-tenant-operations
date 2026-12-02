"""A-09: overflow capacity per schedule session (tenant schemas only).

``doctor_schedules.overflow_capacity`` — how many walk-ins a session takes beyond its slots
(``appointments.slot_kind = 'overflow'``). Existing sessions get 0: once their slots are full,
walk-ins need a receptionist override with a reason until an admin sets a value.

Downgrade drops the column.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0103"
down_revision = "0102"
branch_labels = None
depends_on = None

_CHECK = "ck_doctor_schedules_overflow_capacity"


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table, schema=_schema(bind))}


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or "overflow_capacity" in _columns(bind, "doctor_schedules"):
        return
    op.add_column("doctor_schedules", sa.Column("overflow_capacity", sa.Integer(), nullable=False,
                                                server_default=sa.text("0")))
    op.create_check_constraint(_CHECK, "doctor_schedules", "overflow_capacity >= 0")


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or "overflow_capacity" not in _columns(bind, "doctor_schedules"):
        return
    op.drop_constraint(_CHECK, "doctor_schedules", type_="check")
    op.drop_column("doctor_schedules", "overflow_capacity")
