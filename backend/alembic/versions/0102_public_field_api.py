"""A-08: public and field API foundation.

Public schema: ``tenants.slug`` (unique; format ``^[a-z0-9][a-z0-9-]{1,62}$``), back-filled
from ``schema_name`` (lower case, ``_`` → ``-``). Nullable: a tenant without a slug is
simply not reachable on ``/api/public/v1/{slug}``.

Tenant schemas: ``patient_otp_challenges``, ``patient_sessions``, ``field_staff_devices``.
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0102"
down_revision = "0101"
branch_labels = None
depends_on = None

_SLUG_CHECK = "slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'"


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name, schema=_schema(bind))


def _tenant_columns(bind) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns("tenants", schema="public")}


def _uuid(name: str, **kw) -> sa.Column:
    return sa.Column(name, postgresql.UUID(as_uuid=True), **kw)


def _ts(name: str, **kw) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), **kw)


def _upgrade_public(bind) -> None:
    if "slug" in _tenant_columns(bind):
        return
    op.add_column("tenants", sa.Column("slug", sa.String(63), nullable=True), schema="public")
    bind.execute(sa.text(
        "UPDATE public.tenants SET slug = btrim(replace(lower(schema_name), '_', '-'), '-')"
    ))
    bind.execute(sa.text(f"UPDATE public.tenants SET slug = NULL WHERE NOT ({_SLUG_CHECK})"))
    op.create_unique_constraint("uq_tenants_slug", "tenants", ["slug"], schema="public")
    op.create_check_constraint("ck_tenants_slug_format", "tenants", _SLUG_CHECK, schema="public")


def _upgrade_tenant() -> None:
    op.create_table(
        "patient_otp_challenges",
        _uuid("id", primary_key=True, nullable=False),
        sa.Column("phone", sa.String(15), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("code_ciphertext", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        _ts("expires_at", nullable=False),
        _ts("sent_at", nullable=True),
        sa.Column("send_error", sa.String(200), nullable=True),
        _ts("verified_at", nullable=True),
        _ts("created_at", server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_patient_otp_challenges_phone_created", "patient_otp_challenges", ["phone", "created_at"])
    op.create_table(
        "patient_sessions",
        _uuid("id", primary_key=True, nullable=False),
        sa.Column("phone", sa.String(15), nullable=False),
        sa.Column("refresh_jti", sa.String(32), nullable=False),
        _ts("expires_at", nullable=False),
        _ts("revoked_at", nullable=True),
        _ts("created_at", server_default=sa.func.now(), nullable=False),
        _ts("last_refreshed_at", nullable=True),
    )
    op.create_index("ix_patient_sessions_phone", "patient_sessions", ["phone"])
    op.create_table(
        "field_staff_devices",
        _uuid("id", primary_key=True, nullable=False),
        _uuid("user_id", nullable=False),
        sa.Column("device_hash", sa.String(64), nullable=False),
        _ts("registered_at", server_default=sa.func.now(), nullable=False),
        _ts("last_seen_at", nullable=True),
        _ts("released_at", nullable=True),
        _uuid("released_by", nullable=True),
    )
    op.create_index("ix_field_staff_devices_user_id", "field_staff_devices", ["user_id"])
    op.create_index("uq_field_staff_devices_active_user", "field_staff_devices", ["user_id"], unique=True,
                    postgresql_where=sa.text("released_at IS NULL"))


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public":
        _upgrade_public(bind)
    elif not _has_table(bind, "patient_otp_challenges"):
        _upgrade_tenant()


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public":
        if "slug" in _tenant_columns(bind):
            op.drop_constraint("ck_tenants_slug_format", "tenants", type_="check", schema="public")
            op.drop_constraint("uq_tenants_slug", "tenants", type_="unique", schema="public")
            op.drop_column("tenants", "slug", schema="public")
        return
    if _has_table(bind, "patient_otp_challenges"):
        op.drop_table("field_staff_devices")
        op.drop_table("patient_sessions")
        op.drop_table("patient_otp_challenges")
