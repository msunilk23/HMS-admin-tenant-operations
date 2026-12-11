"""A-38: audit middleware reliability and trusted client IP."""
import logging

import httpx
import pytest
from fastapi import FastAPI

from app.middleware import audit
from app.middleware.audit import AuditLogMiddleware


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(AuditLogMiddleware)

    @app.post("/thing")
    async def thing():
        return {"ok": True}

    return app


@pytest.fixture
def captured(monkeypatch):
    calls: list[dict] = []

    async def fake_write(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(audit, "_write_audit_entry", fake_write)
    return calls


async def _post(peer: str, headers: dict | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=_app(), client=(peer, 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post("/thing", headers=headers or {})


@pytest.mark.asyncio
async def test_forged_forwarding_headers_from_non_local_peer_are_ignored(captured):
    response = await _post("203.0.113.9", {"X-Forwarded-For": "10.9.9.9", "X-Real-IP": "10.8.8.8"})

    assert response.status_code == 200
    assert len(captured) == 1
    assert captured[0]["ip_address"] == "203.0.113.9"


@pytest.mark.asyncio
async def test_x_real_ip_from_local_nginx_is_recorded(captured):
    await _post("127.0.0.1", {"X-Real-IP": "198.51.100.7", "X-Forwarded-For": "10.9.9.9"})

    assert captured[0]["ip_address"] == "198.51.100.7"


@pytest.mark.asyncio
async def test_forwarded_for_alone_is_not_trusted_even_from_local_nginx(captured):
    await _post("127.0.0.1", {"X-Forwarded-For": "10.9.9.9"})

    assert captured[0]["ip_address"] == "127.0.0.1"


@pytest.mark.asyncio
async def test_audit_write_finishes_with_the_request_not_as_a_detached_task(monkeypatch):
    """The write runs as the response's background step, so nothing outlives the request
    (a detached task left `AsyncSession.close` un-awaited when the loop shut down)."""
    done: list[bool] = []

    async def slow_write(**kwargs):
        import asyncio
        await asyncio.sleep(0.05)
        done.append(True)

    monkeypatch.setattr(audit, "_write_audit_entry", slow_write)

    await _post("203.0.113.9")

    assert done == [True]


@pytest.mark.asyncio
async def test_failed_audit_write_logs_error_and_counts(monkeypatch, caplog):
    class Boom:
        def __call__(self):
            raise RuntimeError("database unavailable")

    monkeypatch.setattr("app.db.engine.AsyncSessionLocal", Boom())
    before = audit.audit_write_failures()

    with caplog.at_level(logging.DEBUG, logger="app.middleware.audit"):
        await audit._write_audit_entry(
            tenant_schema="tenant_x",
            user_id=None,
            method="POST",
            path="/api/v1/patients",
            status_code=201,
            ip_address="203.0.113.9",
            role="receptionist",
            request_id="req-1",
            request_metadata={"query": "", "user_agent": "pytest"},
        )

    assert audit.audit_write_failures() == before + 1
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert "audit" in message.lower()
    # The message identifies the request, never the payload or caller details.
    assert "203.0.113.9" not in message
    assert "/api/v1/patients" not in message
