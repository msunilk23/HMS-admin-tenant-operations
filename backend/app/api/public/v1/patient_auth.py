"""Patient OTP sign-in: ``/api/public/v1/{tenant_slug}/auth/...`` (A-08).

* ``POST otp/send``   — {phone} → 202 {challenge_id, expires_in}. Same answer whether or
  not the phone belongs to a registered patient. Limited per phone and per IP.
* ``POST otp/verify`` — {challenge_id, otp} → patient tokens + the patients registered
  with that phone (choose one per request). Limited per phone and per IP; a code
  allows ``OTP_MAX_VERIFY_ATTEMPTS`` tries.
* ``POST refresh`` / ``POST logout`` — rotate / revoke the refresh token.
* ``GET me`` — the patients this sign-in may act for.

OTP limits fail closed: if Redis is down these endpoints answer 503.
"""
from __future__ import annotations

import uuid
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.public.v1.deps import current_patient, enforce_limit, public_session, public_tenant
from app.core.config import settings
from app.core.rate_limit import client_ip
from app.models.public.user import Tenant
from app.models.tenant.client_auth import PatientOtpChallenge
from app.models.tenant.patient import Patient
from app.services import patient_auth
from app.services.patient_auth import PatientAuthError, normalise_phone, phone_key

router = APIRouter(prefix="/{tenant_slug}/auth", tags=["public-patient-auth"])

_WINDOW = settings.OTP_RATE_WINDOW_SECONDS


class OtpSendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    phone: str = Field(..., min_length=10, max_length=20)


class OtpSendResponse(BaseModel):
    challenge_id: uuid.UUID
    expires_in: int


class OtpVerifyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    challenge_id: uuid.UUID
    otp: str = Field(..., min_length=4, max_length=10, pattern=r"^\d+$")


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refresh_token: str = Field(..., min_length=20, max_length=4000)


class PatientChoice(BaseModel):
    id: uuid.UUID
    first_name: str
    uhid: str


class PatientTokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    patients: list[PatientChoice]


class PatientMe(BaseModel):
    patients: list[PatientChoice]


def _choices(patients: list[Patient]) -> list[PatientChoice]:
    return [PatientChoice(id=p.id, first_name=p.first_name, uhid=p.uhid) for p in patients]


def _response(tokens: patient_auth.IssuedTokens) -> PatientTokenResponse:
    return PatientTokenResponse(access_token=tokens.access_token, refresh_token=tokens.refresh_token,
                                expires_in=tokens.expires_in, patients=_choices(tokens.patients))


@router.post("/otp/send", response_model=OtpSendResponse, status_code=status.HTTP_202_ACCEPTED)
async def send_otp(
    payload: OtpSendRequest,
    request: Request,
    tenant: Annotated[Tenant, Depends(public_tenant)],
    session: Annotated[AsyncSession, Depends(public_session)],
) -> OtpSendResponse:
    try:
        phone = normalise_phone(payload.phone)
    except PatientAuthError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await enforce_limit("otp_send_ip", f"{tenant.id}:{client_ip(request)}", settings.OTP_SEND_LIMIT_PER_IP,
                        _WINDOW, fail_open=False)
    await enforce_limit("otp_send_phone", f"{tenant.id}:{phone_key(phone)}", settings.OTP_SEND_LIMIT_PER_PHONE,
                        _WINDOW, fail_open=False)
    challenge = patient_auth.create_challenge(session, phone)
    await session.commit()
    return OtpSendResponse(challenge_id=challenge.id, expires_in=settings.OTP_TTL_SECONDS)


@router.post("/otp/verify", response_model=PatientTokenResponse)
async def verify_otp(
    payload: OtpVerifyRequest,
    request: Request,
    tenant: Annotated[Tenant, Depends(public_tenant)],
    session: Annotated[AsyncSession, Depends(public_session)],
) -> PatientTokenResponse:
    await enforce_limit("otp_verify_ip", f"{tenant.id}:{client_ip(request)}", settings.OTP_VERIFY_LIMIT_PER_IP,
                        _WINDOW, fail_open=False)
    phone: Optional[str] = await session.scalar(
        select(PatientOtpChallenge.phone).where(PatientOtpChallenge.id == payload.challenge_id))
    if phone is None:
        raise HTTPException(status_code=400, detail="Invalid or expired code")
    await enforce_limit("otp_verify_phone", f"{tenant.id}:{phone_key(phone)}", settings.OTP_VERIFY_LIMIT_PER_PHONE,
                        _WINDOW, fail_open=False)
    try:
        challenge = await patient_auth.check_code(session, payload.challenge_id, payload.otp)
    except PatientAuthError as exc:
        await session.commit()                     # keep the failed-attempt count
        raise HTTPException(status_code=400, detail=str(exc)) from None
    tokens = await patient_auth.start_session(session, tenant, challenge.phone)
    await session.commit()
    return _response(tokens)


@router.post("/refresh", response_model=PatientTokenResponse)
async def refresh(
    payload: RefreshRequest,
    tenant: Annotated[Tenant, Depends(public_tenant)],
    session: Annotated[AsyncSession, Depends(public_session)],
) -> PatientTokenResponse:
    try:
        tokens = await patient_auth.refresh_session(session, tenant, payload.refresh_token)
    except PatientAuthError as exc:
        await session.commit()                     # a replayed token revokes the session
        raise HTTPException(status_code=401, detail=str(exc)) from None
    await session.commit()
    return _response(tokens)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    payload: RefreshRequest,
    tenant: Annotated[Tenant, Depends(public_tenant)],
    session: Annotated[AsyncSession, Depends(public_session)],
) -> Response:
    await patient_auth.revoke_session(session, tenant, payload.refresh_token)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


me_router = APIRouter(prefix="/{tenant_slug}", tags=["public-patient"])


@me_router.get("/me", response_model=PatientMe)
async def me(
    patient: Annotated[dict, Depends(current_patient)],
    session: Annotated[AsyncSession, Depends(public_session)],
) -> PatientMe:
    ids = [uuid.UUID(i) for i in patient.get("patient_ids", [])]
    rows = (await session.execute(select(Patient).where(Patient.id.in_(ids)))).scalars().all() if ids else []
    order = {pid: n for n, pid in enumerate(ids)}
    return PatientMe(patients=_choices(sorted(rows, key=lambda p: order[p.id])))
