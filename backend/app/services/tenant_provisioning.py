"""Tenant schema provisioning (A-00).

Single code path that brings a newly created tenant schema up to the Alembic
head. Used by the Super Admin onboarding API and by ``app.scripts.seed``.

Alembic runs in a subprocess (its ``env.py`` calls ``asyncio.run`` and
reconfigures logging, so it must not run inside the API's event loop or
process), from the backend directory, with the same database URL as the app.
The subprocess is awaited off the event loop.
"""
import asyncio
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

from app.core.config import settings

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parents[2]
_SAFE_SCHEMA = re.compile(r"^[a-z0-9_]{1,63}$")
_ERROR_TAIL_CHARS = 2000


class TenantMigrationError(RuntimeError):
    """Alembic could not migrate the tenant schema."""


def run_tenant_migrations_sync(schema: str) -> None:
    """Blocking: run ``alembic -x tenant=<schema> upgrade head``.

    Migrates the public schema (normally a no-op) and the given tenant schema,
    which must already have an active row in ``public.tenants``.
    """
    if not _SAFE_SCHEMA.match(schema):
        raise ValueError(f"Invalid tenant schema name: {schema!r}")
    env = {**os.environ, "DATABASE_URL": settings.DATABASE_URL}
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-x", f"tenant={schema}", "upgrade", "head"],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout or "").strip()
        logger.error("Tenant schema migration failed for schema=%s (exit %s)", schema, proc.returncode)
        raise TenantMigrationError(output[-_ERROR_TAIL_CHARS:])


async def migrate_tenant_schema(schema: str) -> None:
    """Bring ``schema`` to the Alembic head without blocking the event loop."""
    await asyncio.to_thread(run_tenant_migrations_sync, schema)
