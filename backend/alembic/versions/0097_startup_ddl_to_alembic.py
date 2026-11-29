"""A-02: move the remaining startup DDL (app/scripts/ensure_schema.py) into Alembic.

Before A-02, `ensure_schema` ran at every container start. Measured against
`alembic upgrade head` (0096), it added only:
  * six indexes, and
  * NOT NULL on `uhid` in ten tables (after backfilling it from patients and
    stamping rows that cannot be linked as 'UNKNOWN').
Every column it listed and everything `init_db()` added to public.users already
come from earlier migrations.

Idempotent: on databases where ensure_schema already ran this is a no-op.
Tenant schemas only. The backfill is data-changing and is not undone by downgrade.
"""
from __future__ import annotations

import logging

import sqlalchemy as sa
from alembic import op

revision = "0097"
down_revision = "0096"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")

_INDEXES = (
    ("appointments", "ix_appointments_slot_time", "slot_time"),
    ("consultations", "ix_consultations_visit_id", "visit_id"),
    ("indents", "ix_indents_requested_by_id", "requested_by_id"),
    ("indents", "ix_indents_status", "status"),
    ("lab_results", "ix_lab_results_lab_order_id", "lab_order_id"),
    ("pharmacy_queue", "ix_pharmacy_queue_prescription_id", "prescription_id"),
)

_UHID_TABLES = (
    "appointments", "visits", "queue_tokens", "consultations", "vitals",
    "prescriptions", "lab_orders", "lab_results", "pharmacy_queue", "invoices",
)

# Backfill sources, as in ensure_schema, plus visits (ensure_schema stamped those
# 'UNKNOWN' even though visits.patient_id identifies the patient).
_BACKFILL_SQL = {
    "appointments": "UPDATE appointments t SET uhid = p.uhid FROM patients p "
                    "WHERE t.patient_id = p.id AND t.uhid IS NULL",
    "queue_tokens": "UPDATE queue_tokens t SET uhid = p.uhid FROM patients p "
                    "WHERE t.patient_id = p.id AND t.uhid IS NULL",
    "visits": "UPDATE visits t SET uhid = p.uhid FROM patients p "
              "WHERE t.patient_id = p.id AND t.uhid IS NULL",
    **{
        table: f"UPDATE {table} t SET uhid = p.uhid FROM visits v JOIN patients p ON v.patient_id = p.id "
               f"WHERE t.visit_id = v.id AND t.uhid IS NULL"
        for table in ("consultations", "vitals", "prescriptions", "lab_orders", "invoices")
    },
    "lab_results": "UPDATE lab_results t SET uhid = p.uhid FROM lab_orders lo "
                   "JOIN visits v ON lo.visit_id = v.id JOIN patients p ON v.patient_id = p.id "
                   "WHERE t.lab_order_id = lo.id AND t.uhid IS NULL",
    "pharmacy_queue": "UPDATE pharmacy_queue t SET uhid = p.uhid FROM prescriptions rx "
                      "JOIN visits v ON rx.visit_id = v.id JOIN patients p ON v.patient_id = p.id "
                      "WHERE t.prescription_id = rx.id AND t.uhid IS NULL",
}


def _schema(bind) -> str:
    return bind.execute(sa.text("SELECT current_schema()")).scalar()


def _tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names(schema=_schema(bind)))


def _has_uhid(bind, table: str) -> bool:
    return any(c["name"] == "uhid" for c in sa.inspect(bind).get_columns(table, schema=_schema(bind)))


def upgrade() -> None:
    bind = op.get_bind()
    schema = _schema(bind)
    if schema == "public":
        return
    tables = _tables(bind)

    for table, name, column in _INDEXES:
        if table in tables:
            op.execute(f'CREATE INDEX IF NOT EXISTS "{name}" ON "{table}" ("{column}")')

    for table in _UHID_TABLES:
        if table not in tables or not _has_uhid(bind, table):
            continue
        if table in _BACKFILL_SQL:
            op.execute(_BACKFILL_SQL[table])
        stamped = bind.execute(sa.text(f"UPDATE \"{table}\" SET uhid = 'UNKNOWN' WHERE uhid IS NULL")).rowcount
        if stamped:
            log.warning("0097: %s.%s: %d row(s) had no uhid and no linked patient; set to 'UNKNOWN'",
                        schema, table, stamped)
        op.execute(f'ALTER TABLE "{table}" ALTER COLUMN uhid SET NOT NULL')


def downgrade() -> None:
    """Restore the 0096 schema definition (indexes dropped, uhid nullable).
    Backfilled/stamped uhid values are kept."""
    bind = op.get_bind()
    if _schema(bind) == "public":
        return
    tables = _tables(bind)
    for table, name, _column in _INDEXES:
        if table in tables:
            op.execute(f'DROP INDEX IF EXISTS "{name}"')
    for table in _UHID_TABLES:
        if table in tables and _has_uhid(bind, table):
            op.execute(f'ALTER TABLE "{table}" ALTER COLUMN uhid DROP NOT NULL')
