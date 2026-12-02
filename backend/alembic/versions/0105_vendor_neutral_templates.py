"""A-05b: message templates per vendor (tenant schemas only).

``notification_templates`` gains ``provider`` (msg91 | twilio) and ``provider_template_ref`` (MSG91 SMS flow id
or WhatsApp template name; Twilio Content SID) plus an optional ``dlt_template_id`` (Indian SMS DLT
registration, kept for reference). Existing rows become MSG91 rows: the ref comes from ``msg91_template_id``
(SMS) or ``whatsapp_template_name`` (WhatsApp), which are then dropped. One template per
(key, channel, language, vendor).

Downgrade: Twilio rows cannot be represented before A-05b and are deleted; MSG91 rows get their old columns back.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0105"
down_revision = "0104"
branch_labels = None
depends_on = None

_TABLE = "notification_templates"
_OLD_UNIQUE = "uq_notification_templates_key_channel_lang"
_NEW_UNIQUE = "uq_notification_templates_key_channel_lang_provider"
_OLD_REF_CHECK = "ck_notification_templates_provider_ref"
_PROVIDER_CHECK = "ck_notification_templates_provider"


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _columns(bind) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(_TABLE, schema=_schema(bind))}


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or "provider" in _columns(bind):
        return
    op.add_column(_TABLE, sa.Column("provider", sa.String(20), nullable=False, server_default="msg91"))
    op.add_column(_TABLE, sa.Column("provider_template_ref", sa.String(100), nullable=True))
    op.add_column(_TABLE, sa.Column("dlt_template_id", sa.String(30), nullable=True))
    bind.execute(sa.text(
        f"UPDATE {_TABLE} SET provider_template_ref = CASE channel WHEN 'sms' THEN msg91_template_id"
        " ELSE whatsapp_template_name END"
    ))
    op.alter_column(_TABLE, "provider_template_ref", nullable=False)
    op.drop_constraint(_OLD_REF_CHECK, _TABLE, type_="check")
    op.drop_constraint(_OLD_UNIQUE, _TABLE, type_="unique")
    op.create_unique_constraint(_NEW_UNIQUE, _TABLE, ["template_key", "channel", "language", "provider"])
    op.create_check_constraint(_PROVIDER_CHECK, _TABLE, "provider IN ('msg91', 'twilio')")
    op.drop_column(_TABLE, "msg91_template_id")
    op.drop_column(_TABLE, "whatsapp_template_name")


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or "provider" not in _columns(bind):
        return
    op.add_column(_TABLE, sa.Column("msg91_template_id", sa.String(100), nullable=True))
    op.add_column(_TABLE, sa.Column("whatsapp_template_name", sa.String(100), nullable=True))
    bind.execute(sa.text(f"DELETE FROM {_TABLE} WHERE provider <> 'msg91'"))
    bind.execute(sa.text(
        f"UPDATE {_TABLE} SET msg91_template_id = CASE WHEN channel = 'sms' THEN provider_template_ref END,"
        " whatsapp_template_name = CASE WHEN channel = 'whatsapp' THEN provider_template_ref END"
    ))
    op.drop_constraint(_PROVIDER_CHECK, _TABLE, type_="check")
    op.drop_constraint(_NEW_UNIQUE, _TABLE, type_="unique")
    op.create_unique_constraint(_OLD_UNIQUE, _TABLE, ["template_key", "channel", "language"])
    op.create_check_constraint(
        _OLD_REF_CHECK, _TABLE,
        "(channel = 'sms' AND msg91_template_id IS NOT NULL) OR (channel = 'whatsapp' AND whatsapp_template_name IS NOT NULL)",
    )
    op.drop_column(_TABLE, "dlt_template_id")
    op.drop_column(_TABLE, "provider_template_ref")
    op.drop_column(_TABLE, "provider")
