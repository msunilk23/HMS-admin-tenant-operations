"""A-05 — MSG91 webhook endpoint: tenant from the route, shared-secret check, then report processing."""
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1 import integrations

URL = "/api/v1/integrations/webhooks/msg91/ep-123"
SECRET = "webhook-shared-secret-value"


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(integrations.webhook_router, prefix="/api/v1/integrations")
    return TestClient(app)


def _resolved():
    return AsyncMock(return_value=integrations.MSG91WebhookTarget(tenant_schema="a05_tenant", webhook_secret=SECRET))


def test_valid_secret_applies_reports_in_the_routed_tenant(client):
    apply = AsyncMock(return_value=1)
    with patch.object(integrations, "_resolve_msg91_webhook", _resolved()) as resolve, \
         patch.object(integrations, "_apply_msg91_webhook", apply):
        response = client.post(URL, json=[{"requestId": "r1", "status": "delivered"}],
                               headers={"X-HMS-Webhook-Secret": SECRET})
    assert response.status_code == 200 and response.json() == {"status": "ok", "processed": 1}
    resolve.assert_awaited_once_with("ep-123")
    schema, items = apply.await_args.args
    assert schema == "a05_tenant" and items == [{"requestId": "r1", "status": "delivered"}]


def test_single_object_body_is_accepted(client):
    apply = AsyncMock(return_value=1)
    with patch.object(integrations, "_resolve_msg91_webhook", _resolved()), \
         patch.object(integrations, "_apply_msg91_webhook", apply):
        response = client.post(URL, json={"requestId": "r1", "status": "read"}, headers={"X-HMS-Webhook-Secret": SECRET})
    assert response.status_code == 200
    assert apply.await_args.args[1] == [{"requestId": "r1", "status": "read"}]


@pytest.mark.parametrize("headers", [{}, {"X-HMS-Webhook-Secret": "wrong"}, {"X-HMS-Webhook-Secret": ""}])
def test_missing_or_invalid_secret_is_rejected(client, headers):
    apply = AsyncMock()
    with patch.object(integrations, "_resolve_msg91_webhook", _resolved()), \
         patch.object(integrations, "_apply_msg91_webhook", apply):
        response = client.post(URL, json=[{"requestId": "r1", "status": "delivered"}], headers=headers)
    assert response.status_code == 401
    apply.assert_not_awaited()


def test_unknown_endpoint_is_rejected(client):
    apply = AsyncMock()
    with patch.object(integrations, "_resolve_msg91_webhook", AsyncMock(return_value=None)), \
         patch.object(integrations, "_apply_msg91_webhook", apply):
        response = client.post(URL, json=[], headers={"X-HMS-Webhook-Secret": SECRET})
    assert response.status_code == 404
    apply.assert_not_awaited()


def test_endpoint_without_configured_secret_is_rejected(client):
    target = AsyncMock(return_value=integrations.MSG91WebhookTarget(tenant_schema="a05_tenant", webhook_secret=None))
    apply = AsyncMock()
    with patch.object(integrations, "_resolve_msg91_webhook", target), \
         patch.object(integrations, "_apply_msg91_webhook", apply):
        response = client.post(URL, json=[], headers={"X-HMS-Webhook-Secret": ""})
    assert response.status_code == 401
    apply.assert_not_awaited()


def test_invalid_json_is_rejected(client):
    with patch.object(integrations, "_resolve_msg91_webhook", _resolved()), \
         patch.object(integrations, "_apply_msg91_webhook", AsyncMock()):
        response = client.post(URL, content=b"not json", headers={"X-HMS-Webhook-Secret": SECRET,
                                                                  "Content-Type": "application/json"})
    assert response.status_code == 400
