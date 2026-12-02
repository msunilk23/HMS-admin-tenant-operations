"""A-11: reminder markers and the hold-expiry index (tenant schemas only).

* ``appointments.reminder_day_before_at`` / ``reminder_hours_before_at`` — when each reminder was
  queued; NULL = not sent. A reschedule clears them.
* Partial index ``ix_appointments_held_expiry`` on ``hold_expires_at`` for held appointments, used by
  the worker that releases expired holds.

Downgrade drops both columns and the index.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0104"
down_revision = "0103"
branch_labels = None
depends_on = None

_INDEX = "ix_appointments_held_expiry"


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table, schema=_schema(bind))}


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or "reminder_day_before_at" in _columns(bind, "appointments"):
        return
    op.add_column("appointments", sa.Column("reminder_day_before_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("appointments", sa.Column("reminder_hours_before_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(_INDEX, "appointments", ["hold_expires_at"], postgresql_where=sa.text("status = 'held'"))


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or "reminder_day_before_at" not in _columns(bind, "appointments"):
        return
    op.drop_index(_INDEX, table_name="appointments")
    op.drop_column("appointments", "reminder_hours_before_at")
    op.drop_column("appointments", "reminder_day_before_at")
