from collections.abc import AsyncGenerator
from contextvars import ContextVar

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from app.core.config import settings

# ContextVar holding the current tenant's schema name (set by TenantMiddleware)
tenant_schema_var: ContextVar[str] = ContextVar("tenant_schema", default="public")


class _TenantSession(AsyncSession):
    """
    AsyncSession subclass that re-applies SET search_path after every commit.

    After session.commit(), asyncpg may start a new implicit transaction on a
    connection whose search_path has been reset (e.g. pool re-acquisition or
    asyncpg internals). Re-setting it here means every route handler gets a
    consistent search_path without any per-handler boilerplate.
    """

    async def commit(self) -> None:
        await super().commit()
        schema = tenant_schema_var.get()
        await self.execute(text(f'SET search_path TO "{schema}", public'))

engine_kwargs = {
    "echo": settings.DEBUG,
    "pool_pre_ping": True,
}
if settings.DATABASE_URL.startswith("sqlite"):
    engine_kwargs.update({
        "poolclass": StaticPool,
        "connect_args": {"check_same_thread": False},
    })
else:
    engine_kwargs.update({
        "pool_size": 10,
        "max_overflow": 20,
    })

engine = create_async_engine(
    settings.DATABASE_URL,
    **engine_kwargs,
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    expire_on_commit=False,
    class_=_TenantSession,
)


async def init_db() -> None:
    """Startup connectivity check.

    Runs no DDL: the schema is managed only by Alembic (`alembic upgrade head`).
    The column/index changes this function and app/scripts/ensure_schema.py used
    to apply at startup now come from migrations (see 0097, A-02).
    """
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency that yields a DB session with the correct
    tenant search_path already set.
    """
    schema = tenant_schema_var.get()
    async with AsyncSessionLocal() as session:
        # Set PostgreSQL search_path for this session so all queries
        # are scoped to the tenant schema without explicit schema prefixes.
        await session.execute(
            __import__("sqlalchemy").text(f'SET search_path TO "{schema}", public')
        )
        yield session
