"""A-06: facilities master (tenant schemas only).

Until now a facility was only a UUID copied into ``facility_id`` columns: 0092
filled ``visits.facility_id`` with the tenant id, while pharmacy location setup
generated a random UUID. Both stand for the same (single) hospital site. This
migration:

1. creates ``facilities`` (code, name, address, timezone, is_active, is_default);
2. creates the default facility ``MAIN`` with **id = tenant id** (the value 0092
   already wrote, so re-running 0092 stays valid), named after the hospital, in
   the tenant timezone;
3. rewrites every other existing ``facility_id`` value to the default facility
   ("migrate existing facility_id values to a default facility row"), and sets
   NULL values to it — except on the configuration tables where NULL means
   "tenant-wide" (``patient_route_configurations``, ``pharmacy_alert_configurations``);
4. adds ``facility_id`` (NOT NULL, default facility) to ``doctor_schedules`` and
   ``appointments``;
5. adds a foreign key to ``facilities`` on every ``facility_id`` column.

Downgrade drops the foreign keys, the two new columns and ``facilities``. Values
rewritten in step 3 keep the default facility's id (the tenant id).
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0100"
down_revision = "0099"
branch_labels = None
depends_on = None

_NULL_MEANS_TENANT_WIDE = {"patient_route_configurations", "pharmacy_alert_configurations"}
_NEW_COLUMNS = ("doctor_schedules", "appointments")


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name, schema=_schema(bind))


def _facility_columns(bind) -> list[tuple[str, str]]:
    """(table, is_nullable) for every uuid facility_id column in this schema."""
    rows = bind.execute(sa.text(
        "SELECT c.table_name, c.is_nullable FROM information_schema.columns c"
        " JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name"
        " WHERE c.table_schema = current_schema() AND c.column_name = 'facility_id' AND c.data_type = 'uuid'"
        " AND t.table_type = 'BASE TABLE' AND c.table_name <> 'facilities' ORDER BY c.table_name"
    )).all()
    return [(r[0], r[1]) for r in rows]


def _fk_name(table: str) -> str:
    return f"fk_{table}_facility_id"[:63]


def _existing_fk(bind, table: str) -> bool:
    return any(fk.get("name") == _fk_name(table)
               for fk in sa.inspect(bind).get_foreign_keys(table, schema=_schema(bind)))


def upgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or _has_table(bind, "facilities"):
        return

    op.create_table(
        "facilities",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("address", sa.Text(), nullable=True),
        sa.Column("timezone", sa.String(64), server_default="Asia/Kolkata", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_default", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("code", name="uq_facilities_code"),
        sa.CheckConstraint("is_active OR NOT is_default", name="ck_facilities_default_is_active"),
    )
    op.create_index("uq_facilities_single_default", "facilities", ["is_default"], unique=True,
                    postgresql_where=sa.text("is_default"))

    tenant = bind.execute(sa.text(
        "SELECT id, hospital_name, timezone FROM public.tenants WHERE schema_name = current_schema()"
    )).first()
    if tenant is None:
        raise RuntimeError("0100: tenant schema has no row in public.tenants")
    default_id = tenant[0]
    bind.execute(sa.text(
        "INSERT INTO facilities (id, code, name, timezone, is_active, is_default)"
        " VALUES (:id, 'MAIN', :name, :tz, true, true)"
    ), {"id": default_id, "name": (tenant[1] or "Main facility")[:200], "tz": tenant[2] or "Asia/Kolkata"})

    columns = _facility_columns(bind)
    for table, nullable in columns:
        keep_null = nullable == "YES" and table in _NULL_MEANS_TENANT_WIDE
        condition = "facility_id IS NOT NULL AND facility_id <> :d" if keep_null else \
            "facility_id IS NULL OR facility_id <> :d"
        bind.execute(sa.text(f'UPDATE "{table}" SET facility_id = :d WHERE {condition}'), {"d": default_id})

    for table in _NEW_COLUMNS:
        op.add_column(table, sa.Column("facility_id", postgresql.UUID(as_uuid=True), nullable=True))
        bind.execute(sa.text(f'UPDATE "{table}" SET facility_id = :d'), {"d": default_id})
        op.alter_column(table, "facility_id", nullable=False)
        op.create_index(f"ix_{table}_facility_id", table, ["facility_id"])
        columns.append((table, "NO"))

    for table, _ in columns:
        op.create_foreign_key(_fk_name(table), table, "facilities", ["facility_id"], ["id"])


def downgrade() -> None:
    bind = op.get_bind()
    if _schema(bind) == "public" or not _has_table(bind, "facilities"):
        return
    for table, _ in _facility_columns(bind):
        if _existing_fk(bind, table):
            op.drop_constraint(_fk_name(table), table, type_="foreignkey")
    for table in _NEW_COLUMNS:
        op.drop_index(f"ix_{table}_facility_id", table_name=table)
        op.drop_column(table, "facility_id")
    op.drop_table("facilities")
