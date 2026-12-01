"""Periodic job scheduler for the worker (A-04).

Jobs run on a fixed interval. A job with ``per_tenant=True`` is called once per
active tenant schema, with ``tenant_schema_var`` set; a failing tenant does not
stop the others. Each run holds a PostgreSQL advisory lock named after the job,
so when several workers run, a job never runs twice at the same time.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.engine import tenant_schema_var
from app.worker.outbox_consumer import active_tenant_schemas

logger = logging.getLogger(__name__)


@dataclass
class PeriodicJob:
    name: str
    interval_seconds: float
    func: Callable[..., Awaitable[object]]
    per_tenant: bool = False
    next_run_at: Optional[datetime] = field(default=None, compare=False)

    def is_due(self, now: datetime) -> bool:
        return self.next_run_at is None or now >= self.next_run_at


class Scheduler:
    def __init__(self, jobs: list[PeriodicJob], session_factory: async_sessionmaker) -> None:
        names = [job.name for job in jobs]
        if len(names) != len(set(names)):
            raise ValueError("periodic job names must be unique")
        self.jobs = jobs
        self.session_factory = session_factory

    async def _run_job(self, job: PeriodicJob) -> None:
        if not job.per_tenant:
            await job.func()
            return
        for schema in await active_tenant_schemas(self.session_factory):
            token = tenant_schema_var.set(schema)
            try:
                await job.func(schema)
            except Exception:
                logger.exception("periodic job %s failed for tenant schema=%s", job.name, schema)
            finally:
                tenant_schema_var.reset(token)

    async def _run_locked(self, job: PeriodicJob) -> bool:
        """Run ``job`` under its advisory lock; False if another worker holds it."""
        key = {"key": f"hms-worker:{job.name}"}
        engine = self.session_factory.kw["bind"]
        # A session-level advisory lock on one dedicated connection, in autocommit
        # mode so no transaction stays open while the job runs.
        async with engine.connect() as raw:
            conn = await raw.execution_options(isolation_level="AUTOCOMMIT")
            locked = (await conn.execute(text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), key)).scalar()
            if not locked:
                return False
            try:
                await self._run_job(job)
            finally:
                await conn.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), key)
        return True

    async def run_due(self, now: Optional[datetime] = None) -> list[str]:
        """Run every due job; return the names of jobs that ran here."""
        now = now or datetime.now(timezone.utc)
        ran = []
        for job in self.jobs:
            if not job.is_due(now):
                continue
            job.next_run_at = now + timedelta(seconds=job.interval_seconds)
            try:
                if await self._run_locked(job):
                    ran.append(job.name)
            except Exception:
                logger.exception("periodic job %s failed", job.name)
        return ran
