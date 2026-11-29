"""Kiosk device credentials (A-01).

Credential format: ``hmsk_<device id, 32 hex>_<secret>``. The device id lets the
WebSocket handshake find the row without scanning; only ``sha256(secret)`` is
stored and it is compared in constant time. Credentials are bound to the tenant
schema whose ``kiosk_devices`` table holds the row.
"""
import hashlib
import hmac
import re
import secrets
import uuid
from datetime import datetime, timezone

from sqlalchemy import select, text

from app.models.public.user import Tenant
from app.models.tenant.kiosk_device import KioskDevice

CREDENTIAL_PREFIX = "hmsk_"
# Only channels that carry no staff-only data may be granted to a kiosk device.
KIOSK_GRANTABLE_CHANNELS = frozenset({"pos:payment", "queue:update"})

_CREDENTIAL_RE = re.compile(r"^hmsk_([0-9a-f]{32})_([A-Za-z0-9_-]{20,128})$")


def is_kiosk_credential(token: str) -> bool:
    return token.startswith(CREDENTIAL_PREFIX)


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def new_credential(device_id: uuid.UUID) -> tuple[str, str]:
    """Return ``(credential, secret_hash)`` for a new device."""
    secret = secrets.token_urlsafe(32)
    return f"{CREDENTIAL_PREFIX}{device_id.hex}_{secret}", hash_secret(secret)


def parse_credential(token: str) -> tuple[uuid.UUID, str] | None:
    match = _CREDENTIAL_RE.match(token)
    if not match:
        return None
    return uuid.UUID(hex=match.group(1)), match.group(2)


async def kiosk_device_allows(tenant_schema: str, token: str, channel: str) -> bool:
    """True if ``token`` is an active kiosk credential of ``tenant_schema`` that
    is allowed on ``channel``. Records ``last_seen_at`` on success."""
    from app.db.engine import AsyncSessionLocal

    parsed = parse_credential(token)
    if parsed is None or channel not in KIOSK_GRANTABLE_CHANNELS:
        return False
    device_id, secret = parsed

    async with AsyncSessionLocal() as session:
        # Only ever touch the schema of an active, registered tenant.
        tenant_ok = await session.scalar(
            select(Tenant.id).where(Tenant.schema_name == tenant_schema, Tenant.is_active == True)  # noqa: E712
        )
        if tenant_ok is None:
            return False
        await session.execute(text(f'SET search_path TO "{tenant_schema}", public'))
        device = await session.get(KioskDevice, device_id)
        if device is None:
            return False
        # Check the secret first so a wrong secret learns nothing about whether
        # the device is revoked or which channels it has.
        secret_ok = hmac.compare_digest(hash_secret(secret), device.secret_hash)
        if not (secret_ok and device.is_active and channel in (device.allowed_channels or [])):
            return False
        device.last_seen_at = datetime.now(timezone.utc)
        await session.commit()
    return True
