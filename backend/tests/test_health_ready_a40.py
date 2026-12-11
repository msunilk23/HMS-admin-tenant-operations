"""A-40: liveness, readiness and API docs exposure."""
import httpx
import pytest

from app.core import health


async def _get(app, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path)


def _main_app():
    from app.main import app
    return app


class FakeRedis:
    def __init__(self, *, ping_ok: bool = True, heartbeat: bool = True):
        self.ping_ok = ping_ok
        self.store: dict[str, str] = {health.WORKER_HEARTBEAT_KEY: "1"} if heartbeat else {}
        self.expiries: dict[str, int] = {}

    async def ping(self):
        if not self.ping_ok:
            raise ConnectionError("redis down")
        return True

    async def exists(self, key):
        if not self.ping_ok:
            raise ConnectionError("redis down")
        return 1 if key in self.store else 0

    async def set(self, key, value, ex=None):
        self.store[key] = value
        self.expiries[key] = ex


@pytest.fixture
def db_ok(monkeypatch):
    async def ok():
        return None
    monkeypatch.setattr(health, "_check_database", ok)


def _use_redis(monkeypatch, fake):
    monkeypatch.setattr(health, "get_redis", lambda: fake)


@pytest.mark.asyncio
async def test_liveness_stays_simple():
    response = await _get(_main_app(), "/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_ready_ok_when_db_redis_and_worker_are_up(monkeypatch, db_ok):
    _use_redis(monkeypatch, FakeRedis())

    response = await _get(_main_app(), "/health/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["checks"] == {"database": "ok", "redis": "ok", "worker": "ok"}


@pytest.mark.asyncio
async def test_ready_fails_when_database_is_down(monkeypatch):
    async def down():
        raise OSError("connection refused to postgresql://hms_user:secret@db/hms")
    monkeypatch.setattr(health, "_check_database", down)
    _use_redis(monkeypatch, FakeRedis())

    response = await _get(_main_app(), "/health/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["failing"] == ["database"]
    assert "secret" not in response.text and "postgresql" not in response.text


@pytest.mark.asyncio
async def test_ready_fails_when_redis_is_down(monkeypatch, db_ok):
    _use_redis(monkeypatch, FakeRedis(ping_ok=False))

    response = await _get(_main_app(), "/health/ready")

    assert response.status_code == 503
    # Without Redis the worker heartbeat cannot be read either.
    assert response.json()["failing"] == ["redis", "worker"]


@pytest.mark.asyncio
async def test_ready_fails_when_worker_heartbeat_is_stale(monkeypatch, db_ok):
    _use_redis(monkeypatch, FakeRedis(heartbeat=False))

    response = await _get(_main_app(), "/health/ready")

    assert response.status_code == 503
    assert response.json()["failing"] == ["worker"]


@pytest.mark.asyncio
async def test_worker_heartbeat_is_written_with_a_ttl(monkeypatch):
    fake = FakeRedis(heartbeat=False)
    _use_redis(monkeypatch, fake)

    await health.write_worker_heartbeat()

    assert health.WORKER_HEARTBEAT_KEY in fake.store
    assert fake.expiries[health.WORKER_HEARTBEAT_KEY] == health.worker_heartbeat_ttl()


@pytest.mark.asyncio
async def test_worker_loop_writes_the_heartbeat(monkeypatch):
    import asyncio
    from app.worker import runner

    beats: list[int] = []

    async def beat():
        beats.append(1)

    monkeypatch.setattr(runner, "write_worker_heartbeat", beat)
    worker = runner.Worker.__new__(runner.Worker)
    worker.poll_interval_seconds = 0.01
    stop = asyncio.Event()

    async def cycle():
        stop.set()
        return 0

    worker.run_cycle = cycle
    await worker.run(stop)

    assert beats


@pytest.mark.parametrize(
    ("environment", "expose", "expected"),
    [("production", False, 404), ("production", True, 200), ("test", False, 200), ("development", False, 200)],
)
@pytest.mark.asyncio
async def test_docs_routes_follow_environment(environment, expose, expected):
    from fastapi import FastAPI
    from app.main import api_docs_settings

    app = FastAPI(**api_docs_settings(environment, expose))
    for path in ("/api/docs", "/api/redoc", "/api/openapi.json"):
        assert (await _get(app, path)).status_code == expected, path


@pytest.mark.asyncio
async def test_openapi_is_served_by_the_app_in_test_settings():
    response = await _get(_main_app(), "/api/openapi.json")
    assert response.status_code == 200
    assert "/health/ready" in response.json()["paths"]
