"""A-07: appointment model extension (tenant schemas only).

1. New ``appointments`` columns: ``channel`` (desk|phone|web|app|home), ``appt_type``
   (opd|walkin|home|tele), ``slot_kind`` (slot|overflow, default slot), ``hold_expires_at``,
   ``original_slot_time``, ``expected_time``, ``disruption_id``, ``cancel_reason``,
   ``cancelled_by``, ``cancelled_at``. ``status`` gains the value ``held`` (no DB constraint
   on status, so no DDL for it). ``facility_id`` was already added by 0100.
2. Data: old ``type`` is mapped — walkin → desk/walkin, phone → phone/opd, online → web/opd
   (anything else → desk/walkin, the old column default) — and ``original_slot_time`` is set
   to ``slot_time``. ``type`` itself is kept for existing clients.
3. New table ``appointment_status_history`` (from, to, actor, reason, at). Existing
   appointments get no back-filled history: who changed them and when is unknown.

Downgrade drops the history table and the new columns; ``type`` still holds the old value.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0101"
down_revision = "0100"
branch_labels = None
depends_on = None

_CHECKS = {
    "ck_appointments_channel": "channel IN ('desk', 'phone', 'web', 'app', 'home')",
    "ck_appointments_appt_type": "appt_type IN ('opd', 'walkin', 'home', 'tele')",
    "ck_appointments_slot_kind": "slot_kind IN ('slot', 'overflow')",
}
_NEW_COLUMNS = ("channel", "appt_type", "slot_kind", "hold_expires_at", "original_slot_time", "expected_time",
                "disruption_id", "cancel_reason", "cancelled_by", "cancelled_at")


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table, schema=_schema(bind))}


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or "channel" in _columns(bind, "appointments"):
        return

    op.add_column("appointments", sa.Column("channel", sa.String(10), nullable=True))
    op.add_column("appointments", sa.Column("appt_type", sa.String(10), nullable=True))
    op.add_column("appointments", sa.Column("slot_kind", sa.String(10), server_default="slot", nullable=False))
    for name in ("hold_expires_at", "original_slot_time", "expected_time", "cancelled_at"):
        op.add_column("appointments", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    op.add_column("appointments", sa.Column("disruption_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("appointments", sa.Column("cancel_reason", sa.Text(), nullable=True))
    op.add_column("appointments", sa.Column("cancelled_by", postgresql.UUID(as_uuid=True), nullable=True))

    bind.execute(sa.text(
        "UPDATE appointments SET"
        " channel = CASE type WHEN 'phone' THEN 'phone' WHEN 'online' THEN 'web' ELSE 'desk' END,"
        " appt_type = CASE type WHEN 'phone' THEN 'opd' WHEN 'online' THEN 'opd' ELSE 'walkin' END,"
        " original_slot_time = slot_time"
    ))
    op.alter_column("appointments", "channel", nullable=False)
    op.alter_column("appointments", "appt_type", nullable=False)
    for name, condition in _CHECKS.items():
        op.create_check_constraint(name, "appointments", condition)

    op.create_table(
        "appointment_status_history",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("appointment_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("appointments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("from_status", sa.String(20), nullable=True),
        sa.Column("to_status", sa.String(20), nullable=False),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("changed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_appointment_status_history_appointment", "appointment_status_history",
                    ["appointment_id", "changed_at"])


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or "channel" not in _columns(bind, "appointments"):
        return
    op.drop_index("ix_appointment_status_history_appointment", table_name="appointment_status_history")
    op.drop_table("appointment_status_history")
    for name in _CHECKS:
        op.drop_constraint(name, "appointments", type_="check")
    for name in _NEW_COLUMNS:
        op.drop_column("appointments", name)
