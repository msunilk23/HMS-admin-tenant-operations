"""Compare tenant ORM models with a migrated tenant schema (A-05a schema guard helper)."""
from __future__ import annotations

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import MetaData, text
from sqlalchemy.ext.asyncio import create_async_engine

import app.models.tenant  # noqa: F401  (registers every tenant model on Base.metadata)


def _flatten(diffs):
    for item in diffs:
        if isinstance(item, list):
            yield from _flatten(item)
        else:
            yield item


def _summarise(diffs, metadata: MetaData) -> dict[str, list[str]]:
    tenant_tables = {t.name for t in metadata.tables.values() if t.schema is None}
    missing_tables, missing_columns, column_differences = [], [], []
    for diff in _flatten(diffs):
        kind = diff[0]
        if kind == "add_table" and diff[1].name in tenant_tables:
            missing_tables.append(diff[1].name)
        elif kind == "add_column" and diff[2] in tenant_tables:
            missing_columns.append(f"{diff[2]}.{diff[3].name}")
        elif kind in ("modify_type", "modify_nullable") and diff[2] in tenant_tables:
            what = "type" if kind == "modify_type" else "nullable"
            column_differences.append(f"{diff[2]}.{diff[3]}: {what} {diff[5]} -> {diff[6]}")
    return {"missing_tables": sorted(missing_tables), "missing_columns": sorted(missing_columns),
            "column_differences": sorted(column_differences)}


async def schema_differences(url: str, schema: str, metadata: MetaData) -> dict[str, list[str]]:
    """Differences between ``metadata``'s tenant tables and the PostgreSQL schema ``schema``."""
    tenant_only = MetaData()
    for table in metadata.tables.values():
        if table.schema is None:
            table.to_metadata(tenant_only)
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'SET search_path TO "{schema}"'))
            diffs = await conn.run_sync(
                lambda sync: compare_metadata(MigrationContext.configure(sync, opts={"compare_type": True}), tenant_only)
            )
    finally:
        await engine.dispose()
    return _summarise(diffs, tenant_only)
