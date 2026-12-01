"""
A-05a — schema guard: the tenant models must match a tenant schema migrated to head.

Why: SQLite tests build tables from the models, so a model column that no migration
creates (A-05 found three on `prescriptions`) passes every test and fails in production.

Rules:
  * a model table or column missing from the migrated schema always fails;
  * a column type / nullability difference fails unless it is in KNOWN_DIFFERENCES,
    the baseline recorded on 1 Dec 2026 (fixing those is a planned follow-up —
    remove an entry here when it is fixed);
  * index / constraint naming is out of scope.
"""
import asyncio
import uuid

import pytest
from sqlalchemy import Column, MetaData, String, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings
from app.db.base import Base
from app.services.tenant_provisioning import run_tenant_migrations_sync
from schema_guard import schema_differences  # tests/schema_guard.py

PG_URL = settings.DATABASE_URL

# Recorded 1 Dec 2026 (A-05a). "table.column: db -> model".
KNOWN_DIFFERENCES = {
    "count_details.classifications: type JSONB -> JSON",
    "pharmacy_alert_configurations.high_value_thresholds: type JSONB -> JSON",
    "pharmacy_alerts.subject_data: type JSONB -> JSON",
    "pharmacy_alerts.condition_data: type JSONB -> JSON",
    "pharmacy_dashboard_operations.response_payload: type JSONB -> JSON",
    "stock_count_operations.response_payload: type JSONB -> JSON",
    "stock_counts.selected_batch_ids: type JSONB -> JSON",
    "pharmacy_queue.status: type VARCHAR(20) -> VARCHAR(30)",
    "visits.status: type VARCHAR(30) -> VARCHAR(40)",
    "feedback.channel: nullable True -> False",
    "nurse_roster.department_id: nullable True -> False",
    "nurse_roster.is_active: nullable True -> False",
    "visits.facility_id: nullable False -> True",
}


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def migrated_schema():
    schema = f"guard_{uuid.uuid4().hex[:8]}"

    async def create():
        engine = create_async_engine(PG_URL)
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(text(
                "INSERT INTO public.tenants (id, schema_name, hospital_name, contact_email, is_active, display_token,"
                " created_at, updated_at) VALUES (:i, :s, 'Guard', :e, true, :d, now(), now())"),
                {"i": uuid.uuid4(), "s": schema, "e": f"{schema}@example.test", "d": uuid.uuid4().hex})
        await engine.dispose()

    async def drop():
        engine = create_async_engine(PG_URL)
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await conn.execute(text("DELETE FROM public.tenants WHERE schema_name = :s"), {"s": schema})
        await engine.dispose()

    _run(create())
    try:
        run_tenant_migrations_sync(schema)
        yield schema
    finally:
        _run(drop())


def _diff(schema, metadata=Base.metadata):
    return _run(schema_differences(PG_URL, schema, metadata))


def test_every_model_table_and_column_exists_after_migrations(migrated_schema):
    found = _diff(migrated_schema)
    assert found["missing_tables"] == [], "model tables no migration creates: " + ", ".join(found["missing_tables"])
    assert found["missing_columns"] == [], "model columns no migration creates: " + ", ".join(found["missing_columns"])


def test_type_and_nullability_differences_match_the_recorded_baseline(migrated_schema):
    found = set(_diff(migrated_schema)["column_differences"])
    new = sorted(found - KNOWN_DIFFERENCES)
    fixed = sorted(KNOWN_DIFFERENCES - found)
    assert not new, "new model/migration differences (fix the model or add a migration):\n" + "\n".join(new)
    assert not fixed, "these differences are fixed — remove them from KNOWN_DIFFERENCES:\n" + "\n".join(fixed)


def _copy_with(change) -> MetaData:
    metadata = MetaData()
    for table in Base.metadata.tables.values():
        table.to_metadata(metadata)
    change(metadata)
    return metadata


def test_guard_detects_a_model_column_without_migration(migrated_schema):
    metadata = _copy_with(lambda m: m.tables["notifications"].append_column(Column("not_migrated", String(10))))
    assert "notifications.not_migrated" in _diff(migrated_schema, metadata)["missing_columns"]


def test_guard_detects_a_model_table_without_migration(migrated_schema):
    from sqlalchemy import Table

    metadata = _copy_with(lambda m: Table("never_migrated", m, Column("id", String(10), primary_key=True)))
    assert "never_migrated" in _diff(migrated_schema, metadata)["missing_tables"]


def test_guard_detects_a_new_type_or_nullability_difference(migrated_schema):
    def change(m):
        m.tables["notifications"].c.template_key.type = String(10)
        m.tables["notifications"].c.error.nullable = False

    found = set(_diff(migrated_schema, _copy_with(change))["column_differences"])
    assert "notifications.template_key: type VARCHAR(64) -> VARCHAR(10)" in found
    assert "notifications.error: nullable True -> False" in found
