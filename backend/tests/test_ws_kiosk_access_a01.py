"""
A-01 — Secure kiosk and display WebSocket access (real PostgreSQL + real handshakes).

Acceptance criteria:
  * ``token=kiosk`` is refused on every channel.
  * A revoked kiosk credential is refused; an active one connects only to its
    allowed channels.
  * A refresh token is refused; an access token for another tenant is refused.
Plus: admin endpoints to create (secret shown once), list and revoke kiosk devices.
"""
import asyncio
import uuid
from contextlib import asynccontextmanager
from urllib.parse import quote

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.config import settings
from app.core.security import hash_password
from app.websocket.manager import ALLOWED_EVENT_CHANNELS

PG_URL = settings.DATABASE_URL
PASSWORD = "Passw0rd!"
SCHEMA_A = f"a01_ws_a_{uuid.uuid4().hex[:6]}"
SCHEMA_B = f"a01_ws_b_{uuid.uuid4().hex[:6]}"
KIOSK_URL = "/api/v1/tenants/kiosk-devices"
ROLES = ("hospital_admin", "receptionist", "nurse", "doctor", "pharmacist", "lab_technician", "billing_officer",
         "store_manager", "operations_manager")


async def _provision() -> dict:
    from app.db.base import Base
    import app.models.tenant  # noqa: F401

    engine = create_async_engine(PG_URL, pool_pre_ping=True)
    tenant_tables = [t for t in Base.metadata.sorted_tables if t.schema is None]
    ids: dict = {}
    for schema in (SCHEMA_A, SCHEMA_B):
        tenant_id = uuid.uuid4()
        ids[schema] = {"tenant_id": tenant_id, "display_token": f"disp-{uuid.uuid4().hex}"}
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(
                text(
                    """
                    INSERT INTO public.tenants (id, schema_name, hospital_name, contact_email, plan,
                                                is_active, display_token, created_at, updated_at)
                    VALUES (:id, :s, 'A01 WS Hospital', :email, 'enterprise', true, :dt, now(), now())
                    """
                ),
                {"id": tenant_id, "s": schema, "email": f"{schema}@example.test",
                 "dt": ids[schema]["display_token"]},
            )
            for role in ROLES:
                username = f"{role[:9]}_{schema}"
                await conn.execute(
                    text(
                        """
                        INSERT INTO public.users (id, tenant_id, tenant_name, email, username, hashed_password,
                                                  full_name, role, is_active, must_change_password,
                                                  password_changed_at, created_at, updated_at)
                        VALUES (:id, :tid, :s, :email, :u, :pw, 'A01 User', :role, true, false, now(), now(), now())
                        """
                    ),
                    {"id": uuid.uuid4(), "tid": tenant_id, "s": schema, "email": f"{username}@example.test",
                     "u": username, "pw": hash_password(PASSWORD), "role": role},
                )
                ids[schema][role] = username
        async with engine.begin() as conn:
            await conn.execute(text(f'SET search_path TO "{schema}", public'))
            await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=tenant_tables, checkfirst=False))
    await engine.dispose()
    return ids


async def _cleanup() -> None:
    engine = create_async_engine(PG_URL, pool_pre_ping=True)
    async with engine.begin() as conn:
        for schema in (SCHEMA_A, SCHEMA_B):
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await conn.execute(text("DELETE FROM public.users WHERE tenant_name = :s"), {"s": schema})
            await conn.execute(text("DELETE FROM public.tenants WHERE schema_name = :s"), {"s": schema})
    await engine.dispose()


async def _scalar(sql: str, **params):
    engine = create_async_engine(PG_URL, pool_pre_ping=True)
    async with engine.connect() as conn:
        value = (await conn.execute(text(sql), params)).scalar()
    await engine.dispose()
    return value


@pytest.fixture(scope="module")
def env():
    """One TestClient portal (single event loop) for the whole module, without
    the app lifespan (no Redis subscriber / background loops needed here)."""
    import app.core.redis_client as redis_client_module
    from app.db.engine import engine as app_engine
    from app.main import app

    redis_client_module._client = None
    ids = asyncio.run(_provision())

    async def _dispose():
        await app_engine.dispose()

    asyncio.run(_dispose())

    @asynccontextmanager
    async def _no_lifespan(_app):
        yield

    original_lifespan = app.router.lifespan_context
    app.router.lifespan_context = _no_lifespan
    try:
        with TestClient(app) as client:
            tokens = {}
            for schema in (SCHEMA_A, SCHEMA_B):
                for role in ROLES:
                    resp = client.post("/api/v1/auth/login",
                                       json={"login_id": ids[schema][role], "password": PASSWORD})
                    assert resp.status_code == 200, resp.text
                    tokens[(schema, role)] = resp.json()
            yield {"client": client, "ids": ids, "tokens": tokens}
            client.portal.call(app_engine.dispose)
            if redis_client_module._client is not None:
                client.portal.call(redis_client_module._client.aclose)
                redis_client_module._client = None
    finally:
        app.router.lifespan_context = original_lifespan
        asyncio.run(_cleanup())


def _auth(env, schema=SCHEMA_A, role="hospital_admin") -> dict:
    return {"Authorization": f"Bearer {env['tokens'][(schema, role)]['access_token']}"}


def _ws(client, schema: str, channel: str, token: str) -> int | None:
    """Return None if the handshake is accepted, else the close code."""
    try:
        with client.websocket_connect(f"/ws/{schema}/{channel}?token={quote(token, safe='')}"):
            return None
    except WebSocketDisconnect as exc:
        return exc.code


def _create_device(env, channels, name="Front desk POS", schema=SCHEMA_A) -> dict:
    resp = env["client"].post(KIOSK_URL, json={"name": name, "allowed_channels": channels},
                              headers=_auth(env, schema))
    assert resp.status_code == 201, resp.text
    return resp.json()


# ── token=kiosk ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("channel", sorted(ALLOWED_EVENT_CHANNELS))
def test_literal_kiosk_token_is_refused_on_every_channel(env, channel):
    assert _ws(env["client"], SCHEMA_A, channel, "kiosk") is not None


# ── Kiosk device admin endpoints ─────────────────────────────────────────────

def test_create_returns_credential_once_and_list_never_shows_it(env):
    created = _create_device(env, ["pos:payment"])
    assert created["credential"].startswith("hmsk_")
    assert created["allowed_channels"] == ["pos:payment"]
    assert created["is_active"] is True
    assert created["credential"] in created["pos_url_path"]

    listed = env["client"].get(KIOSK_URL, headers=_auth(env)).json()
    row = next(d for d in listed if d["id"] == created["id"])
    assert "credential" not in row and "secret_hash" not in row
    assert created["credential"] not in str(listed)

    stored_hash = asyncio.run(_scalar(
        f'SELECT secret_hash FROM "{SCHEMA_A}".kiosk_devices WHERE id = :id', id=created["id"]))
    assert stored_hash and stored_hash not in created["credential"]


def test_kiosk_device_cannot_be_granted_a_staff_channel(env):
    resp = env["client"].post(KIOSK_URL, json={"name": "Bad", "allowed_channels": ["visit:update"]},
                              headers=_auth(env))
    assert resp.status_code == 422, resp.text
    resp = env["client"].post(KIOSK_URL, json={"name": "Empty", "allowed_channels": []}, headers=_auth(env))
    assert resp.status_code == 422, resp.text


def test_non_admin_cannot_manage_kiosk_devices(env):
    client = env["client"]
    headers = _auth(env, role="receptionist")
    assert client.post(KIOSK_URL, json={"name": "X", "allowed_channels": ["pos:payment"]},
                       headers=headers).status_code == 403
    assert client.get(KIOSK_URL, headers=headers).status_code == 403


def test_admin_cannot_see_or_revoke_another_tenants_device(env):
    device_b = _create_device(env, ["pos:payment"], schema=SCHEMA_B)
    client = env["client"]
    listed_a = client.get(KIOSK_URL, headers=_auth(env, SCHEMA_A)).json()
    assert device_b["id"] not in {d["id"] for d in listed_a}
    resp = client.post(f"{KIOSK_URL}/{device_b['id']}/revoke", headers=_auth(env, SCHEMA_A))
    assert resp.status_code == 404


def test_create_and_revoke_are_audited(env):
    device = _create_device(env, ["pos:payment"])
    env["client"].post(f"{KIOSK_URL}/{device['id']}/revoke", headers=_auth(env))
    actions = asyncio.run(_scalar(
        f"""SELECT string_agg(action, ',' ORDER BY action) FROM "{SCHEMA_A}".audit_logs
            WHERE resource_type = 'kiosk_device' AND resource_id = :id""", id=device["id"]))
    assert actions == "CREATE,REVOKE"
    leaked = asyncio.run(_scalar(
        f"""SELECT count(*) FROM "{SCHEMA_A}".audit_logs
            WHERE resource_type = 'kiosk_device' AND new_value::text LIKE :secret""",
        secret=f"%{device['credential'].rsplit('_', 1)[-1]}%"))
    assert leaked == 0


# ── Kiosk credential on the WebSocket ────────────────────────────────────────

def test_active_kiosk_connects_only_to_its_allowed_channels(env):
    client = env["client"]
    device = _create_device(env, ["pos:payment"])
    assert _ws(client, SCHEMA_A, "pos:payment", device["credential"]) is None
    assert _ws(client, SCHEMA_A, "queue:update", device["credential"]) is not None
    assert _ws(client, SCHEMA_A, "visit:update", device["credential"]) is not None

    both = _create_device(env, ["pos:payment", "queue:update"], name="Lobby kiosk")
    assert _ws(client, SCHEMA_A, "queue:update", both["credential"]) is None
    assert _ws(client, SCHEMA_A, "pharmacy:update", both["credential"]) is not None


def test_connect_records_last_seen(env):
    device = _create_device(env, ["pos:payment"])
    assert device["last_seen_at"] is None
    assert _ws(env["client"], SCHEMA_A, "pos:payment", device["credential"]) is None
    listed = env["client"].get(KIOSK_URL, headers=_auth(env)).json()
    assert next(d for d in listed if d["id"] == device["id"])["last_seen_at"] is not None


def test_revoked_kiosk_credential_is_refused(env):
    client = env["client"]
    device = _create_device(env, ["pos:payment"])
    assert _ws(client, SCHEMA_A, "pos:payment", device["credential"]) is None

    resp = client.post(f"{KIOSK_URL}/{device['id']}/revoke", headers=_auth(env))
    assert resp.status_code == 200, resp.text
    assert resp.json()["is_active"] is False

    assert _ws(client, SCHEMA_A, "pos:payment", device["credential"]) is not None


def test_tampered_kiosk_secret_is_refused(env):
    device = _create_device(env, ["pos:payment"])
    prefix, secret = device["credential"].rsplit("_", 1)
    tampered = f"{prefix}_{'A' if secret[0] != 'A' else 'B'}{secret[1:]}"
    assert _ws(env["client"], SCHEMA_A, "pos:payment", tampered) is not None
    assert _ws(env["client"], SCHEMA_A, "pos:payment", f"hmsk_{uuid.uuid4().hex}_{secret}") is not None
    assert _ws(env["client"], SCHEMA_A, "pos:payment", "hmsk_not-a-credential") is not None


def test_kiosk_credential_is_bound_to_its_tenant(env):
    device = _create_device(env, ["pos:payment"])
    assert _ws(env["client"], SCHEMA_B, "pos:payment", device["credential"]) is not None


# ── Staff JWTs on the WebSocket ──────────────────────────────────────────────

def test_staff_access_token_connects_to_own_tenant(env):
    token = env["tokens"][(SCHEMA_A, "receptionist")]["access_token"]
    assert _ws(env["client"], SCHEMA_A, "visit:update", token) is None
    assert _ws(env["client"], SCHEMA_A, "pos:payment", token) is None


@pytest.mark.parametrize("channel", ["visit:update", "pos:payment", "queue:update"])
def test_refresh_token_is_refused(env, channel):
    refresh = env["tokens"][(SCHEMA_A, "receptionist")]["refresh_token"]
    assert _ws(env["client"], SCHEMA_A, channel, refresh) is not None


@pytest.mark.parametrize("channel", ["visit:update", "pos:payment", "queue:update"])
def test_access_token_for_another_tenant_is_refused(env, channel):
    other = env["tokens"][(SCHEMA_B, "receptionist")]["access_token"]
    assert _ws(env["client"], SCHEMA_A, channel, other) is not None


# ── Display token (regression) ───────────────────────────────────────────────

# ── Staff channels are filtered by role ──────────────────────────────────────

def test_every_channel_has_a_staff_role_list():
    from app.websocket.manager import STAFF_CHANNEL_ROLES
    assert set(STAFF_CHANNEL_ROLES) == set(ALLOWED_EVENT_CHANNELS)


def test_payments_channel_is_only_for_front_desk_and_billing():
    from app.websocket.manager import STAFF_CHANNEL_ROLES
    assert STAFF_CHANNEL_ROLES["pos:payment"] == {"hospital_admin", "receptionist", "billing_officer"}


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("channel", sorted(ALLOWED_EVENT_CHANNELS))
def test_staff_token_reaches_only_the_channels_of_its_role(env, role, channel):
    from app.websocket.manager import STAFF_CHANNEL_ROLES
    token = env["tokens"][(SCHEMA_A, role)]["access_token"]
    code = _ws(env["client"], SCHEMA_A, channel, token)
    if role in STAFF_CHANNEL_ROLES[channel]:
        assert code is None
    else:
        assert code == 4003


def test_display_token_still_limited_to_queue_update(env):
    display = env["ids"][SCHEMA_A]["display_token"]
    assert _ws(env["client"], SCHEMA_A, "queue:update", display) is None
    assert _ws(env["client"], SCHEMA_A, "pos:payment", display) is not None
    assert _ws(env["client"], SCHEMA_B, "queue:update", display) is not None


# ── Migration 0096 ────────────────────────────────────────────────────────────

def test_migration_creates_kiosk_devices_in_a_new_tenant_schema():
    """Run the real Alembic path (A-00 provisioning service) for a brand-new tenant
    and check the table matches the model."""
    from app.models.tenant.kiosk_device import KioskDevice
    from app.services.tenant_provisioning import run_tenant_migrations_sync

    schema = f"a01_mig_{uuid.uuid4().hex[:8]}"

    async def _register():
        engine = create_async_engine(PG_URL, pool_pre_ping=True)
        async with engine.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            await conn.execute(
                text("""INSERT INTO public.tenants (id, schema_name, hospital_name, contact_email, is_active,
                                                    display_token, created_at, updated_at)
                        VALUES (:id, :s, 'A01 Migration', :e, true, :dt, now(), now())"""),
                {"id": uuid.uuid4(), "s": schema, "e": f"{schema}@example.test", "dt": uuid.uuid4().hex},
            )
        await engine.dispose()

    async def _columns():
        engine = create_async_engine(PG_URL, pool_pre_ping=True)
        async with engine.connect() as conn:
            rows = (await conn.execute(
                text("SELECT column_name FROM information_schema.columns "
                     "WHERE table_schema = :s AND table_name = 'kiosk_devices'"), {"s": schema})).scalars().all()
        await engine.dispose()
        return set(rows)

    async def _drop():
        engine = create_async_engine(PG_URL, pool_pre_ping=True)
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await conn.execute(text("DELETE FROM public.tenants WHERE schema_name = :s"), {"s": schema})
        await engine.dispose()

    asyncio.run(_register())
    try:
        run_tenant_migrations_sync(schema)
        assert asyncio.run(_columns()) == {c.name for c in KioskDevice.__table__.columns}
    finally:
        asyncio.run(_drop())
