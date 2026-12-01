"""Field-staff API: ``/api/field/v1`` (A-08).

Only field-staff tokens are accepted here (the middleware rejects staff and patient
tokens with 403). The tenant comes from the verified token.

* ``POST auth/login``           — {login_id, password, device_id}; first login registers the device.
* ``POST auth/refresh``         — {refresh_token}.
* ``POST auth/change-password`` — {current_password, new_password}; returns new tokens.
* ``GET me``                    — the signed-in field-staff user.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Annotated, AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.public.v1.deps import enforce_limit
from app.core.client_tokens import FIELD, ClientTokenError, decode_client_token
from app.core.config import settings
from app.core.rate_limit import client_ip
from app.core.security import hash_password, verify_password
from app.db.engine import AsyncSessionLocal
from app.models.public.user import Tenant, User
from app.services import field_auth
from app.services.field_auth import FieldAuthError, FieldTokens
from app.services.patient_auth import phone_key
from app.worker.outbox_consumer import quoted_schema

field_router = APIRouter(tags=["field"])
_bearer = HTTPBearer(auto_error=False)


class FieldLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    login_id: str = Field(..., min_length=1, max_length=255)
    password: str = Field(..., min_length=1, max_length=200)
    device_id: str = Field(..., min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")


class FieldRefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refresh_token: str = Field(..., min_length=20, max_length=4000)


class FieldChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(..., min_length=1, max_length=200)
    new_password: str = Field(..., min_length=8, max_length=200)


class FieldTokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    must_change_password: bool
    device_registered: bool = False


class FieldMe(BaseModel):
    id: str
    full_name: str
    username: str
    role: str
    hospital_name: str
    must_change_password: bool


def _response(tokens: FieldTokens) -> FieldTokenResponse:
    return FieldTokenResponse(**tokens.__dict__)


async def _session(schema: str = "public") -> AsyncSession:
    session = AsyncSessionLocal()
    path = "public" if schema == "public" else f"{quoted_schema(schema)}, public"
    await session.execute(text(f"SET search_path TO {path}"))
    return session


async def current_field_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> AsyncGenerator[tuple[User, Tenant, AsyncSession], None]:
    """(user, tenant, tenant-scoped session) for a valid field access token."""
    unauthorized = HTTPException(status_code=401, detail="Sign in required", headers={"WWW-Authenticate": "Bearer"})
    if credentials is None:
        raise unauthorized
    try:
        payload = decode_client_token(FIELD, credentials.credentials, "access")
    except ClientTokenError:
        raise unauthorized from None
    session = await _session(str(payload.get("tenant_schema", "")))
    try:
        try:
            user, tenant, _device = await field_auth.validate_claims(session, payload)
        except FieldAuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail,
                                headers={"WWW-Authenticate": "Bearer"}) from None
        yield user, tenant, session
    finally:
        await session.close()


@field_router.post("/auth/login", response_model=FieldTokenResponse)
async def field_login(payload: FieldLoginRequest, request: Request) -> FieldTokenResponse:
    window = settings.OTP_RATE_WINDOW_SECONDS
    await enforce_limit("field_login_ip", client_ip(request), settings.FIELD_LOGIN_LIMIT_PER_IP, window,
                        fail_open=False)
    await enforce_limit("field_login_user", phone_key(payload.login_id.lower()),
                        settings.FIELD_LOGIN_LIMIT_PER_USERNAME, window, fail_open=False)
    session = await _session()
    try:
        try:
            user, tenant = await field_auth.find_user(session, payload.login_id, payload.password)
            await session.execute(text(f"SET search_path TO {quoted_schema(tenant.schema_name)}, public"))
            tokens = await field_auth.bind_device(session, user, tenant, payload.device_id)
        except FieldAuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
        await session.commit()
    finally:
        await session.close()
    return _response(tokens)


@field_router.post("/auth/refresh", response_model=FieldTokenResponse)
async def field_refresh(payload: FieldRefreshRequest) -> FieldTokenResponse:
    try:
        claims = decode_client_token(FIELD, payload.refresh_token, "refresh")
    except ClientTokenError:
        raise HTTPException(status_code=401, detail="Invalid refresh token") from None
    session = await _session(str(claims.get("tenant_schema", "")))
    try:
        try:
            tokens = await field_auth.refresh(session, payload.refresh_token)
        except FieldAuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
        await session.commit()
    finally:
        await session.close()
    return _response(tokens)


@field_router.post("/auth/change-password", response_model=FieldTokenResponse)
async def field_change_password(
    payload: FieldChangePasswordRequest,
    ctx: Annotated[tuple[User, Tenant, AsyncSession], Depends(current_field_user)],
) -> FieldTokenResponse:
    user, tenant, session = ctx
    if not await asyncio.to_thread(verify_password, payload.current_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    user.hashed_password = await asyncio.to_thread(hash_password, payload.new_password)
    user.must_change_password = False
    user.password_changed_at = datetime.now(timezone.utc)
    user.session_version += 1
    user.tokens_valid_after = datetime.now(timezone.utc)
    device = await field_auth.active_device(session, user.id)
    tokens = field_auth.issue_tokens(user, tenant, device)
    await session.commit()
    return _response(tokens)


@field_router.get("/me", response_model=FieldMe)
async def field_me(ctx: Annotated[tuple[User, Tenant, AsyncSession], Depends(current_field_user)]) -> FieldMe:
    user, tenant, _ = ctx
    return FieldMe(id=str(user.id), full_name=user.full_name, username=user.username, role=user.role,
                   hospital_name=tenant.hospital_name, must_change_password=bool(user.must_change_password))
