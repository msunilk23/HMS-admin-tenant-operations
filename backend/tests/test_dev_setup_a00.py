"""
A-00 — Developer setup fixes (real PostgreSQL).

Covers the backlog acceptance criteria:
  1. Test runs are refused against any database whose name does not end in ``_test``.
  2. ``pytest`` works from ``backend/`` without ``PYTHONPATH``.
  3. Alembic takes its URL from ``app.core.config.settings`` (``.env``), not from
     credentials in ``alembic.ini``.
  4. Onboarding a second tenant through the API creates a fully migrated schema.
  5. ``python -m app.scripts.seed`` succeeds after ``alembic upgrade head``, is
     idempotent on re-run, and never prints passwords for an uncommitted seed.
"""
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from _db_guard import TestDatabaseRefused, resolve_test_database_url
from app.core.config import settings
from app.core.security import hash_password

BACKEND_DIR = Path(__file__).resolve().parents[1]
PG_URL = settings.DATABASE_URL
SEED_SCHEMA = "shankar"
SEED_USERNAMES = ("hospitaladmin", "superadmin")
SEED_EMAILS = ("admin@shankar-hospital.in", "superadmin@smarthosp.in")


def _alembic_head() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    return ScriptDirectory.from_config(cfg).get_current_head()


def _clean_env(**overrides: str) -> dict[str, str]:
    """Subprocess env with no test-DB/PYTHONPATH hints unless explicitly given."""
    env = {k: v for k, v in os.environ.items() if k not in {"DATABASE_URL", "TEST_DATABASE_URL", "PYTHONPATH"}}
    env.update(overrides)
    return env


def _url_with_database(name: str) -> str:
    return make_url(PG_URL).set(database=name).render_as_string(hide_password=False)


# ── 1. Test-database guard ────────────────────────────────────────────────────

def test_guard_accepts_test_database_url():
    url = _url_with_database("anything_test")
    assert resolve_test_database_url({"TEST_DATABASE_URL": url}) == url


def test_guard_prefers_test_database_url_over_database_url():
    test_url = _url_with_database("hms_test")
    dev_url = _url_with_database("hms")
    assert resolve_test_database_url({"TEST_DATABASE_URL": test_url, "DATABASE_URL": dev_url}) == test_url


def test_guard_accepts_database_url_named_test():
    url = _url_with_database("hms_test")
    assert resolve_test_database_url({"DATABASE_URL": url}) == url


@pytest.mark.parametrize("env", [
    {},
    {"DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5432/hms"},
    {"TEST_DATABASE_URL": "postgresql+asyncpg://u:p@localhost:5432/hospital"},
    {"DATABASE_URL": "sqlite+aiosqlite:///:memory:"},
])
def test_guard_refuses_other_databases(env):
    with pytest.raises(TestDatabaseRefused) as exc:
        resolve_test_database_url(env)
    message = str(exc.value)
    assert "_test" in message
    assert "TEST_DATABASE_URL" in message
    # Never echo credentials back.
    assert ":p@" not in message


def test_pytest_run_against_non_test_database_is_refused():
    env = _clean_env(DATABASE_URL=_url_with_database("hms_not_a_scratch_db"))
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_dev_setup_a00.py", "-q", "-p", "no:cacheprovider",
         "-k", "test_guard_accepts_test_database_url"],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=120,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0, output
    assert "Refusing to run tests" in output
    assert "hms_not_a_scratch_db" in output
    assert " passed" not in output


def test_pytest_runs_from_backend_without_pythonpath():
    # Use the ``pytest`` console script, not ``python -m pytest``: the latter puts
    # the cwd on sys.path and would hide a missing ``pythonpath`` setting.
    env = _clean_env(TEST_DATABASE_URL=PG_URL)
    proc = subprocess.run(
        [str(Path(sys.executable).parent / "pytest"), "tests/test_dev_setup_a00.py", "-q", "-p", "no:cacheprovider",
         "-k", "test_guard_accepts_test_database_url"],
        cwd=BACKEND_DIR, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout


# ── 2. Alembic reads the URL from app settings ───────────────────────────────

def test_alembic_ini_has_no_embedded_credentials():
    ini = (BACKEND_DIR / "alembic.ini").read_text()
    url_lines = [line for line in ini.splitlines() if line.strip().startswith("sqlalchemy.url")]
    assert url_lines == [], f"alembic.ini must not carry a database URL: {url_lines}"


def test_alembic_takes_database_url_from_settings_dotenv(tmp_path):
    """No DATABASE_URL in the environment: Alembic must still find the DB via
    the app settings' ``.env`` (here a temporary one pointing at the test DB)."""
    (tmp_path / ".env").write_text(f"SECRET_KEY=a00-test-only\nDATABASE_URL={PG_URL}\n")
    proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(BACKEND_DIR / "alembic.ini"), "current"],
        cwd=tmp_path, env=_clean_env(), capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _alembic_head() in proc.stdout


# ── 3. Onboarding a second tenant through the API ────────────────────────────

@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def super_admin_client():
    import app.core.redis_client as redis_client_module
    from app.db.engine import engine as app_engine
    from app.main import app

    redis_client_module._client = None
    await app_engine.dispose()

    engine = create_async_engine(PG_URL, pool_pre_ping=True)
    user_id = uuid.uuid4()
    username = f"sa_a00_{user_id.hex[:8]}"
    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO public.users
                    (id, tenant_id, tenant_name, email, username, hashed_password, full_name, role,
                     is_active, must_change_password, password_changed_at, created_at, updated_at)
                VALUES (:id, NULL, NULL, :email, :username, :pw, 'A00 Super Admin', 'super_admin',
                        true, false, now(), now(), now())
                """
            ),
            {"id": user_id, "email": f"{username}@example.test", "username": username,
             "pw": hash_password("Passw0rd!")},
        )

    created_tenants: list[tuple[str, str]] = []
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/auth/login", json={"login_id": username, "password": "Passw0rd!"})
        assert resp.status_code == 200, resp.text
        client.headers["Authorization"] = f"Bearer {resp.json()['access_token']}"
        yield {"client": client, "engine": engine, "created": created_tenants}

    async with engine.begin() as conn:
        for tenant_id, schema in created_tenants:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await conn.execute(text("DELETE FROM public.tenant_features WHERE tenant_id = :id"), {"id": tenant_id})
            await conn.execute(text("DELETE FROM public.users WHERE tenant_id = :id"), {"id": tenant_id})
            await conn.execute(text("DELETE FROM public.tenants WHERE id = :id"), {"id": tenant_id})
        await conn.execute(text("DELETE FROM public.users WHERE id = :id"), {"id": user_id})
    await engine.dispose()
    await app_engine.dispose()
    if redis_client_module._client is not None:
        await redis_client_module._client.aclose()
        redis_client_module._client = None


@pytest.mark.asyncio(loop_scope="module")
async def test_onboarding_second_tenant_creates_fully_migrated_schema(super_admin_client):
    client = super_admin_client["client"]
    engine = super_admin_client["engine"]
    schema = f"a00_onboard_{uuid.uuid4().hex[:8]}"

    resp = await client.post(
        "/api/v1/super/hospitals",
        json={"hospital_name": "A00 Onboarding Hospital", "schema_name": schema,
              "contact_email": f"{schema}@example.test", "plan": "starter"},
    )
    if resp.status_code == 201:
        super_admin_client["created"].append((resp.json()["id"], schema))
    assert resp.status_code == 201, resp.text

    async with engine.connect() as conn:
        version = (await conn.execute(text(f'SELECT version_num FROM "{schema}".alembic_version'))).scalar_one()
        tables = set((await conn.execute(
            text("SELECT table_name FROM information_schema.tables WHERE table_schema = :s"), {"s": schema}
        )).scalars().all())
        admin_count = (await conn.execute(
            text("SELECT count(*) FROM public.users WHERE tenant_name = :s AND role = 'hospital_admin'"),
            {"s": schema},
        )).scalar_one()

    assert version == _alembic_head()
    assert {"patients", "visits", "appointments", "queue_tokens", "medicine_products"} <= tables
    assert admin_count == 1


# ── 4. Seed script ────────────────────────────────────────────────────────────

async def _reset_seed_state():
    engine = create_async_engine(PG_URL, pool_pre_ping=True)
    async with engine.begin() as conn:
        tenant_ids = (await conn.execute(
            text("SELECT id FROM public.tenants WHERE schema_name = :s"), {"s": SEED_SCHEMA}
        )).scalars().all()
        await conn.execute(text(f'DROP SCHEMA IF EXISTS "{SEED_SCHEMA}" CASCADE'))
        await conn.execute(
            text("DELETE FROM public.users WHERE username = ANY(:u) OR email = ANY(:e)"),
            {"u": list(SEED_USERNAMES), "e": list(SEED_EMAILS)},
        )
        for tenant_id in tenant_ids:
            await conn.execute(text("DELETE FROM public.tenant_features WHERE tenant_id = :id"), {"id": tenant_id})
            await conn.execute(text("DELETE FROM public.users WHERE tenant_id = :id"), {"id": tenant_id})
            await conn.execute(text("DELETE FROM public.tenants WHERE id = :id"), {"id": tenant_id})
    await engine.dispose()


async def _seed_counts() -> dict[str, int]:
    engine = create_async_engine(PG_URL, pool_pre_ping=True)
    async with engine.connect() as conn:
        counts = {
            "tenants": (await conn.execute(
                text("SELECT count(*) FROM public.tenants WHERE schema_name = :s"), {"s": SEED_SCHEMA}
            )).scalar_one(),
            "users": (await conn.execute(
                text("SELECT count(*) FROM public.users WHERE username = ANY(:u)"), {"u": list(SEED_USERNAMES)}
            )).scalar_one(),
            "super_admin_tenant_bound": (await conn.execute(
                text("SELECT count(*) FROM public.users WHERE username = 'superadmin' AND tenant_id IS NOT NULL")
            )).scalar_one(),
            "must_change_password": (await conn.execute(
                text("SELECT count(*) FROM public.users WHERE username = ANY(:u) AND must_change_password"),
                {"u": list(SEED_USERNAMES)},
            )).scalar_one(),
        }
        schema_exists = (await conn.execute(
            text("SELECT count(*) FROM information_schema.schemata WHERE schema_name = :s"), {"s": SEED_SCHEMA}
        )).scalar_one()
        if schema_exists:
            counts["version"] = (await conn.execute(
                text(f'SELECT version_num FROM "{SEED_SCHEMA}".alembic_version')
            )).scalar_one()
            for table in ("departments", "medicine_products", "hospital_formulary", "generic_medicines"):
                counts[table] = (await conn.execute(text(f'SELECT count(*) FROM "{SEED_SCHEMA}"."{table}"'))).scalar_one()
    await engine.dispose()
    return counts


def _run_seed(code: str | None = None) -> subprocess.CompletedProcess:
    args = [sys.executable, "-m", "app.scripts.seed"] if code is None else [sys.executable, "-c", code]
    return subprocess.run(
        args, cwd=BACKEND_DIR, env=_clean_env(DATABASE_URL=PG_URL),
        capture_output=True, text=True, timeout=600,
    )


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def clean_seed_state():
    await _reset_seed_state()
    yield
    await _reset_seed_state()


@pytest.mark.asyncio(loop_scope="module")
async def test_seed_failure_prints_no_passwords_and_commits_no_users(clean_seed_state):
    proc = _run_seed(
        "import asyncio, app.scripts.seed as s\n"
        "async def boom(session):\n"
        "    raise RuntimeError('simulated pharmacy seed failure')\n"
        "s.seed_pharmacy_data = boom\n"
        "asyncio.run(s.seed())\n"
    )
    assert proc.returncode != 0
    assert "simulated pharmacy seed failure" in proc.stderr
    assert "Password" not in proc.stdout and "password:" not in proc.stdout.lower()
    assert (await _seed_counts())["users"] == 0


@pytest.mark.asyncio(loop_scope="module")
async def test_seed_succeeds_after_upgrade_and_is_idempotent(clean_seed_state):
    first = _run_seed()
    assert first.returncode == 0, first.stdout + first.stderr
    assert "Seed complete" in first.stdout
    after_first = await _seed_counts()

    assert after_first["tenants"] == 1
    assert after_first["users"] == 2
    assert after_first["must_change_password"] == 2
    assert after_first["super_admin_tenant_bound"] == 0
    assert after_first["version"] == _alembic_head()
    assert after_first["medicine_products"] == 12
    assert after_first["departments"] >= 2

    second = _run_seed()
    assert second.returncode == 0, second.stdout + second.stderr
    assert "already exists" in second.stdout
    assert await _seed_counts() == after_first
