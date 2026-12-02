"""A-12: doctor disruptions (tenant schemas only).

* New table ``schedule_disruptions`` (doctor, facility, type delay|block|leave, start/end, delay_minutes,
  reason_internal, created_by, schedule_exception_id, cancelled_at/by).
* ``appointments.disruption_id`` (added in 0101 without a key) now references it (ON DELETE SET NULL).
* ``appointments.disruption_reply``, ``disruption_notified_at``, ``delay_notified_at``,
  ``delay_notified_expected_time`` (reply / resolution and the delay-message throttle).

Downgrade drops the new columns, the key and the table (``disruption_id`` values are cleared first).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0106"
down_revision = "0105"
branch_labels = None
depends_on = None

_NEW_COLUMNS = ("disruption_reply", "disruption_notified_at", "delay_notified_at", "delay_notified_expected_time")


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _has_table(bind) -> bool:
    return sa.inspect(bind).has_table("schedule_disruptions", schema=_schema(bind))


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or _has_table(bind):
        return
    op.create_table(
        "schedule_disruptions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("doctor_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("doctors.id"), nullable=False),
        sa.Column("facility_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("facilities.id"), nullable=False),
        sa.Column("disruption_type", sa.String(10), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("delay_minutes", sa.Integer(), nullable=True),
        sa.Column("reason_internal", sa.Text(), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("schedule_exception_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("doctor_schedule_exceptions.id", ondelete="SET NULL"), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("disruption_type IN ('delay', 'block', 'leave')", name="ck_schedule_disruptions_type"),
        sa.CheckConstraint("end_at > start_at", name="ck_schedule_disruptions_period"),
        sa.CheckConstraint("(disruption_type = 'delay') = (delay_minutes IS NOT NULL)",
                           name="ck_schedule_disruptions_delay_minutes"),
    )
    op.create_index("ix_schedule_disruptions_doctor_period", "schedule_disruptions", ["doctor_id", "start_at", "end_at"])
    op.create_index("ix_schedule_disruptions_facility_id", "schedule_disruptions", ["facility_id"])
    op.add_column("appointments", sa.Column("disruption_reply", sa.String(20), nullable=True))
    for name in ("disruption_notified_at", "delay_notified_at", "delay_notified_expected_time"):
        op.add_column("appointments", sa.Column(name, sa.DateTime(timezone=True), nullable=True))
    # 0101 added disruption_id without a key; nothing could have set it, but clear strays before adding the key.
    bind.execute(sa.text("UPDATE appointments SET disruption_id = NULL WHERE disruption_id IS NOT NULL"))
    op.create_foreign_key("fk_appointments_disruption", "appointments", "schedule_disruptions",
                          ["disruption_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or not _has_table(bind):
        return
    op.drop_constraint("fk_appointments_disruption", "appointments", type_="foreignkey")
    bind.execute(sa.text("UPDATE appointments SET disruption_id = NULL"))
    for name in _NEW_COLUMNS:
        op.drop_column("appointments", name)
    op.drop_index("ix_schedule_disruptions_facility_id", table_name="schedule_disruptions")
    op.drop_index("ix_schedule_disruptions_doctor_period", table_name="schedule_disruptions")
    op.drop_table("schedule_disruptions")
