"""A-05: notification template registry and notifications (tenant schemas only).

Also repairs pre-existing drift found during A-05: the ORM model ``Prescription``
declares ``consultation_id``, ``doctor_id`` and ``status`` but no migration ever
added them, so loading a prescription failed on migrated databases. They are
added only where missing (additive; no data is moved). Existing rows get
``status = 'finalized'``, the model's default.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0099"
down_revision = "0098"
branch_labels = None
depends_on = None


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name, schema=_schema(bind))


def _columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table, schema=_schema(bind))}


_PRESCRIPTION_COLUMNS = ("consultation_id", "doctor_id", "status")


def _repair_prescriptions(bind) -> None:
    if not _has_table(bind, "prescriptions"):
        return
    existing = _columns(bind, "prescriptions")
    if "consultation_id" not in existing:
        op.add_column("prescriptions", sa.Column("consultation_id", postgresql.UUID(as_uuid=True), nullable=True))
        op.create_foreign_key("fk_prescriptions_consultation_id", "prescriptions", "consultations",
                              ["consultation_id"], ["id"])
        op.create_index("ix_prescriptions_consultation_id", "prescriptions", ["consultation_id"])
    if "doctor_id" not in existing:
        op.add_column("prescriptions", sa.Column("doctor_id", postgresql.UUID(as_uuid=True), nullable=True))
        op.create_foreign_key("fk_prescriptions_doctor_id", "prescriptions", "doctors", ["doctor_id"], ["id"])
        op.create_index("ix_prescriptions_doctor_id", "prescriptions", ["doctor_id"])
    if "status" not in existing:
        op.add_column("prescriptions", sa.Column("status", sa.String(30), server_default="finalized", nullable=False))


def _timestamps():
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public":
        return
    _repair_prescriptions(bind)
    if not _has_table(bind, "notification_templates"):
        op.create_table(
            "notification_templates",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("template_key", sa.String(64), nullable=False),
            sa.Column("channel", sa.String(16), nullable=False),
            sa.Column("language", sa.String(10), server_default="en", nullable=False),
            sa.Column("msg91_template_id", sa.String(100), nullable=True),
            sa.Column("whatsapp_template_name", sa.String(100), nullable=True),
            sa.Column("variables", postgresql.JSONB(), server_default=sa.text("'[]'"), nullable=False),
            sa.Column("buttons", postgresql.JSONB(), server_default=sa.text("'[]'"), nullable=False),
            sa.Column("has_document", sa.Boolean(), server_default=sa.text("false"), nullable=False),
            sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
            *_timestamps(),
            sa.UniqueConstraint("template_key", "channel", "language",
                                name="uq_notification_templates_key_channel_lang"),
            sa.CheckConstraint("channel IN ('whatsapp', 'sms')", name="ck_notification_templates_channel"),
            sa.CheckConstraint(
                "(channel = 'sms' AND msg91_template_id IS NOT NULL)"
                " OR (channel = 'whatsapp' AND whatsapp_template_name IS NOT NULL)",
                name="ck_notification_templates_provider_ref",
            ),
        )
    if not _has_table(bind, "notifications"):
        op.create_table(
            "notifications",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
            sa.Column("patient_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("patients.id"), nullable=False),
            sa.Column("appointment_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("appointments.id"),
                      nullable=True),
            sa.Column("template_key", sa.String(64), nullable=False),
            sa.Column("language", sa.String(10), server_default="en", nullable=False),
            sa.Column("channels", postgresql.JSONB(), nullable=False),
            sa.Column("channel", sa.String(16), nullable=True),
            sa.Column("status", sa.String(16), server_default="queued", nullable=False),
            sa.Column("variables", postgresql.JSONB(), nullable=False),
            sa.Column("attachment", postgresql.JSONB(), nullable=True),
            sa.Column("provider_message_id", sa.String(128), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("whatsapp_attempted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("sms_attempted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("fallback_due_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("reply", sa.String(64), nullable=True),
            sa.Column("replied_at", sa.DateTime(timezone=True), nullable=True),
            *_timestamps(),
            sa.CheckConstraint("status IN ('queued', 'sent', 'delivered', 'read', 'failed')",
                               name="ck_notifications_status"),
            sa.CheckConstraint("channel IS NULL OR channel IN ('whatsapp', 'sms')", name="ck_notifications_channel"),
        )
        op.create_index("ix_notifications_patient_id", "notifications", ["patient_id"])
        op.create_index("ix_notifications_appointment_id", "notifications", ["appointment_id"])
        op.create_index("ix_notifications_provider_message_id", "notifications", ["provider_message_id"])
        op.create_index("ix_notifications_fallback_due", "notifications", ["fallback_due_at"],
                        postgresql_where=sa.text("fallback_due_at IS NOT NULL"))


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public":
        return
    if _has_table(bind, "notifications"):
        op.drop_table("notifications")
    if _has_table(bind, "notification_templates"):
        op.drop_table("notification_templates")
    # Undo the prescriptions repair. Note: this also drops the columns on databases
    # that already had them before 0099 (e.g. created from the models).
    if _has_table(bind, "prescriptions"):
        existing = _columns(bind, "prescriptions")
        for column in _PRESCRIPTION_COLUMNS:
            if column in existing:
                op.drop_column("prescriptions", column)
