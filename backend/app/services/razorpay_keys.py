"""The hospital's own Razorpay keys, from its tenant integration (not from server settings).

Razorpay keys moved from ``Settings`` (``RAZORPAY_KEY_ID``/``RAZORPAY_KEY_SECRET``, removed in e54c9da) to each
hospital's provider connection (provider ``razorpay``, capability ``payment``, secrets ``key_secret`` and
``webhook_secret``). Order creation, the POS payment request and payment sync read them through
``tenant_razorpay_keys``.

The hospital's enabled connection (status ``LIVE``) is used; when it has both, the LIVE environment wins over TEST.
``None`` means Razorpay is not set up for the hospital: callers skip the online payment step (the invoice stays
open for payment at the counter) or answer that the gateway is not configured. Secrets are never logged.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.public.tenant_integration import TenantProviderConnection
from app.models.public.user import Tenant
from app.services.tenant_integration_service import get_razorpay_credentials

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RazorpayKeys:
    key_id: str
    key_secret: str

    def __repr__(self) -> str:  # never show the secret
        return f"RazorpayKeys(key_id={self.key_id!r}, key_secret='***')"


async def tenant_razorpay_keys(session: AsyncSession, tenant_schema: str | None) -> RazorpayKeys | None:
    if not tenant_schema:
        return None
    tenant_id = await session.scalar(select(Tenant.id).where(Tenant.schema_name == tenant_schema))
    if tenant_id is None:
        return None
    environment = await session.scalar(
        select(TenantProviderConnection.environment).where(
            TenantProviderConnection.tenant_id == tenant_id,
            TenantProviderConnection.provider == "razorpay",
            TenantProviderConnection.capability == "payment",
            TenantProviderConnection.status == "LIVE",
        ).order_by(case((TenantProviderConnection.environment == "LIVE", 0), else_=1)).limit(1)
    )
    if environment is None:
        return None
    try:
        key_id, secrets, _ = await get_razorpay_credentials(session=session, tenant_id=tenant_id,
                                                            environment=environment)
    except (KeyError, ValueError) as exc:
        logger.warning("Razorpay connection for tenant %s is incomplete: %s", tenant_schema, exc)
        return None
    key_secret = str(secrets.get("key_secret", "")).strip()
    if not (key_id.strip() and key_secret):
        logger.warning("Razorpay connection for tenant %s has no key ID or key secret", tenant_schema)
        return None
    return RazorpayKeys(key_id=key_id.strip(), key_secret=key_secret)
