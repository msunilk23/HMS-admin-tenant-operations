"""Field-staff sign-in with device binding (A-08).

Field staff are ``public.users`` rows with ``role = field_staff``. They cannot sign in on
the staff app (``/api/v1/auth/login``) and their tokens only work on ``/api/field/v1``.
The first successful login registers the device; later logins from another device are
refused until a hospital admin releases the binding. Only a SHA-256 of the device id
is stored. Releasing the device or changing the password ends existing sessions
(``session_version``).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client_tokens import FIELD, ClientTokenError, decode_client_token, encode_client_token
from app.core.config import settings
from app.core.security import verify_password
from app.models.public.user import Tenant, User
from app.models.tenant.client_auth import FieldStaffDevice

FIELD_ROLE = "field_staff"


class FieldAuthError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


def _now() -> datetime:
    return datetime.now(timezone.utc)


def device_hash(device_id: str) -> str:
    return hashlib.sha256(device_id.strip().encode()).hexdigest()


@dataclass
class FieldTokens:
    access_token: str
    refresh_token: str
    expires_in: int
    must_change_password: bool
    device_registered: bool = False


def _claims(user: User, tenant: Tenant, device: FieldStaffDevice) -> dict[str, Any]:
    return {
        "role": FIELD_ROLE,
        "tenant_id": str(tenant.id),
        "tenant_schema": tenant.schema_name,
        "session_version": user.session_version,
        "tenant_session_version": tenant.session_version,
        "device": str(device.id),
    }


def issue_tokens(user: User, tenant: Tenant, device: FieldStaffDevice, *, registered: bool = False) -> FieldTokens:
    claims = _claims(user, tenant, device)
    access, _ = encode_client_token(FIELD, str(user.id), "access",
                                    timedelta(minutes=settings.FIELD_ACCESS_TOKEN_MINUTES),
                                    {**claims, "must_change_password": bool(user.must_change_password)})
    refresh, _ = encode_client_token(FIELD, str(user.id), "refresh",
                                     timedelta(days=settings.FIELD_REFRESH_TOKEN_DAYS), claims)
    return FieldTokens(access, refresh, settings.FIELD_ACCESS_TOKEN_MINUTES * 60,
                       bool(user.must_change_password), registered)


async def active_device(session: AsyncSession, user_id: uuid.UUID, *, lock: bool = False) -> Optional[FieldStaffDevice]:
    query = select(FieldStaffDevice).where(FieldStaffDevice.user_id == user_id, FieldStaffDevice.released_at.is_(None))
    if lock:
        query = query.with_for_update()
    return (await session.execute(query)).scalar_one_or_none()


async def find_user(session: AsyncSession, login_id: str, password: str) -> tuple[User, Tenant]:
    invalid = FieldAuthError(401, "Invalid username or password")
    user = (await session.execute(select(User).where(
        or_(User.username == login_id, User.email == login_id), User.is_active == True,  # noqa: E712
    ))).scalar_one_or_none()
    if user is None or not await asyncio.to_thread(verify_password, password, user.hashed_password):
        raise invalid
    if user.role != FIELD_ROLE:
        raise FieldAuthError(403, "This account cannot sign in on the field app")
    tenant = await session.get(Tenant, user.tenant_id) if user.tenant_id else None
    if tenant is None or not tenant.is_active:
        raise FieldAuthError(403, "Hospital account is inactive")
    return user, tenant


async def bind_device(session: AsyncSession, user: User, tenant: Tenant, device_id: str) -> FieldTokens:
    """Second step of login, in the tenant schema: register or check the device, then issue tokens."""
    hashed = device_hash(device_id)
    device = await active_device(session, user.id, lock=True)
    registered = False
    if device is None:
        device = FieldStaffDevice(id=uuid.uuid4(), user_id=user.id, device_hash=hashed, registered_at=_now())
        session.add(device)
        try:
            await session.flush()
        except IntegrityError:
            raise FieldAuthError(409, "Another device was registered at the same time; try again") from None
        registered = True
    elif not hmac.compare_digest(device.device_hash, hashed):
        raise FieldAuthError(403, "This account is registered to another device. Ask your hospital admin to release it.")
    device.last_seen_at = _now()
    return issue_tokens(user, tenant, device, registered=registered)


async def validate_claims(session: AsyncSession, payload: dict[str, Any]) -> tuple[User, Tenant, FieldStaffDevice]:
    """Current user, tenant and device for a decoded field token (search_path = tenant, public)."""
    expired = FieldAuthError(401, "Your session has ended. Please sign in again.")
    try:
        user_id = uuid.UUID(str(payload["sub"]))
        device_row = uuid.UUID(str(payload["device"]))
    except (KeyError, ValueError):
        raise expired from None
    user = await session.get(User, user_id)
    if user is None or not user.is_active or user.role != FIELD_ROLE:
        raise expired
    if payload.get("session_version") != user.session_version:
        raise expired
    iat = payload.get("iat")
    if user.tokens_valid_after and iat is not None and iat < int(user.tokens_valid_after.timestamp()):
        raise expired
    tenant = await session.get(Tenant, user.tenant_id) if user.tenant_id else None
    if (tenant is None or not tenant.is_active or str(tenant.id) != payload.get("tenant_id")
            or payload.get("tenant_session_version") != tenant.session_version):
        raise expired
    device = await active_device(session, user.id)
    if device is None or device.id != device_row:
        raise expired
    return user, tenant, device


async def refresh(session: AsyncSession, refresh_token: str) -> FieldTokens:
    try:
        payload = decode_client_token(FIELD, refresh_token, "refresh")
    except ClientTokenError:
        raise FieldAuthError(401, "Invalid refresh token") from None
    user, tenant, device = await validate_claims(session, payload)
    device.last_seen_at = _now()
    return issue_tokens(user, tenant, device)


async def release_device(session: AsyncSession, user: User, released_by: Optional[uuid.UUID]) -> bool:
    """Release the user's device binding and end their sessions. False if none was registered."""
    device = await active_device(session, user.id, lock=True)
    user.session_version += 1
    user.tokens_valid_after = _now()
    if device is None:
        return False
    device.released_at, device.released_by = _now(), released_by
    return True
