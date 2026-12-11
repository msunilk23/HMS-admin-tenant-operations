"""A-13: service/tariff master and rate plans (tenant schemas only).

* New tables ``rate_plans``, ``services``, ``service_prices`` (see ``app.models.tenant.tariff``).
* ``patients.rate_plan_id`` and ``visits.rate_plan_id`` (nullable, reference ``rate_plans``).
* Data: seeds the default ``GENERAL`` plan; creates one ``consultation`` service per doctor
  (``CONS-<doctor id prefix>``) and one ``lab`` service per Lab Test Master row (``LAB-<test code>``), each with
  a GENERAL, all-facility price equal to today's ``doctors.consultation_fee`` / ``lab_test_master.price``,
  effective from 2000-01-01 with no end, so every existing and back-dated lookup returns the current price.
  Seeded services get SAC 9993 (human health services) and GST 0 %, the clinical-establishment exemption;
  the hospital reviews these in the tariff master.

The legacy fee/price columns are not touched. Downgrade drops the new columns and tables (no data loss:
the legacy columns still hold the prices).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0108"
down_revision = "0107"
branch_labels = None
depends_on = None

_SINCE = "2000-01-01"


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _has_table(bind) -> bool:
    return sa.inspect(bind).has_table("rate_plans", schema=_schema(bind))


def _uuid(name: str, *fk, nullable: bool = True, **kw) -> sa.Column:
    return sa.Column(name, postgresql.UUID(as_uuid=True), *fk, nullable=nullable, **kw)


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    ]


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or _has_table(bind):
        return
    op.create_table(
        "rate_plans",
        _uuid("id", primary_key=True, nullable=False),
        sa.Column("code", sa.String(32), nullable=False, unique=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("plan_type", sa.String(20), nullable=False),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("notes", sa.Text(), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("plan_type IN ('general', 'corporate', 'staff', 'senior', 'insurance', 'other')",
                           name="ck_rate_plans_type"),
        sa.CheckConstraint("is_active OR NOT is_default", name="ck_rate_plans_default_is_active"),
    )
    op.create_index("uq_rate_plans_single_default", "rate_plans", ["is_default"], unique=True,
                    postgresql_where=sa.text("is_default"))
    op.create_table(
        "services",
        _uuid("id", primary_key=True, nullable=False),
        sa.Column("code", sa.String(60), nullable=False, unique=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("category", sa.String(20), nullable=False),
        sa.Column("sac_hsn", sa.String(10), nullable=True),
        sa.Column("gst_rate", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        _uuid("doctor_id", sa.ForeignKey("doctors.id"), unique=True),
        _uuid("lab_test_id", sa.ForeignKey("lab_test_master.id"), unique=True),
        *_timestamps(),
        sa.CheckConstraint("category IN ('consultation', 'lab', 'procedure', 'package', 'pharmacy')",
                           name="ck_services_category"),
        sa.CheckConstraint("gst_rate >= 0 AND gst_rate <= 100", name="ck_services_gst_rate"),
        sa.CheckConstraint("doctor_id IS NULL OR category = 'consultation'", name="ck_services_doctor_category"),
        sa.CheckConstraint("lab_test_id IS NULL OR category = 'lab'", name="ck_services_lab_category"),
    )
    op.create_index("ix_services_category", "services", ["category"])
    op.create_table(
        "service_prices",
        _uuid("id", primary_key=True, nullable=False),
        _uuid("service_id", sa.ForeignKey("services.id"), nullable=False),
        _uuid("rate_plan_id", sa.ForeignKey("rate_plans.id"), nullable=False),
        _uuid("facility_id", sa.ForeignKey("facilities.id")),
        sa.Column("price", sa.Numeric(12, 2), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date(), nullable=True),
        _uuid("created_by"),
        *_timestamps(),
        sa.CheckConstraint("price >= 0", name="ck_service_prices_price"),
        sa.CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="ck_service_prices_period"),
    )
    op.create_index("ix_service_prices_lookup", "service_prices",
                    ["service_id", "rate_plan_id", "facility_id", "effective_from"])
    op.create_index("ix_service_prices_rate_plan_id", "service_prices", ["rate_plan_id"])
    op.add_column("patients", _uuid("rate_plan_id"))
    op.create_foreign_key("fk_patients_rate_plan", "patients", "rate_plans", ["rate_plan_id"], ["id"])
    op.create_index("ix_patients_rate_plan_id", "patients", ["rate_plan_id"])
    op.add_column("visits", _uuid("rate_plan_id"))
    op.create_foreign_key("fk_visits_rate_plan", "visits", "rate_plans", ["rate_plan_id"], ["id"])

    # ── data: default plan and current prices ─────────────────────────────────
    bind.execute(sa.text(
        "INSERT INTO rate_plans (id, code, name, plan_type, is_default, is_active)"
        " VALUES (gen_random_uuid(), 'GENERAL', 'General', 'general', true, true)"))
    bind.execute(sa.text(
        "INSERT INTO services (id, code, name, category, sac_hsn, gst_rate, is_active, doctor_id)"
        " SELECT gen_random_uuid(), 'CONS-' || upper(substr(replace(d.id::text, '-', ''), 1, 12)),"
        "        left('Consultation — ' || d.full_name, 200), 'consultation', '9993', 0, d.is_active, d.id"
        " FROM doctors d"))
    bind.execute(sa.text(
        "INSERT INTO services (id, code, name, category, sac_hsn, gst_rate, is_active, lab_test_id)"
        " SELECT gen_random_uuid(), 'LAB-' || l.code, l.name, 'lab', '9993', 0, l.is_active, l.id"
        " FROM lab_test_master l"))
    bind.execute(sa.text(
        "INSERT INTO service_prices (id, service_id, rate_plan_id, facility_id, price, effective_from)"
        " SELECT gen_random_uuid(), s.id, (SELECT id FROM rate_plans WHERE is_default),"
        "        NULL, COALESCE(d.consultation_fee, l.price, 0), DATE '" + _SINCE + "'"
        " FROM services s"
        " LEFT JOIN doctors d ON d.id = s.doctor_id"
        " LEFT JOIN lab_test_master l ON l.id = s.lab_test_id"))


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or not _has_table(bind):
        return
    op.drop_constraint("fk_visits_rate_plan", "visits", type_="foreignkey")
    op.drop_column("visits", "rate_plan_id")
    op.drop_index("ix_patients_rate_plan_id", table_name="patients")
    op.drop_constraint("fk_patients_rate_plan", "patients", type_="foreignkey")
    op.drop_column("patients", "rate_plan_id")
    op.drop_table("service_prices")
    op.drop_table("services")
    op.drop_index("uq_rate_plans_single_default", table_name="rate_plans")
    op.drop_table("rate_plans")
