"""Patient OTP sign-in (A-08).

HMS generates the code, stores only an HMAC of it, and hands an encrypted copy to the
worker through the outbox (``patient.otp_requested``, payload = challenge id only). The
worker sends it with the tenant's MSG91 OTP template and erases the encrypted copy.
Verification is local: no MSG91 call from a request handler.

A verified phone gets a short-lived patient access token and a rotating refresh token.
The access token lists the patients registered with that phone (a family may share one).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client_tokens import PATIENT, ClientTokenError, decode_client_token, encode_client_token
from app.core.config import settings
from app.models.public.user import Tenant
from app.models.tenant.client_auth import PatientOtpChallenge, PatientSession
from app.models.tenant.patient import Patient
from app.services.outbox import EventType, emit_event

OTP_REQUESTED = EventType.PATIENT_OTP_REQUESTED
_PHONE_RE = re.compile(r"^(?:\+?91|0)?([6-9]\d{9})$")


class PatientAuthError(ValueError):
    """Generic sign-in failure. Messages are safe to show and never reveal which check failed."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def normalise_phone(raw: str) -> str:
    """10-digit Indian mobile number, or PatientAuthError."""
    digits = re.sub(r"[\s\-()]", "", raw or "")
    match = _PHONE_RE.match(digits)
    if not match:
        raise PatientAuthError("Enter a valid 10-digit mobile number")
    return match.group(1)


def phone_key(phone: str) -> str:
    """Non-reversible key for rate limiting and logs (never the number itself)."""
    return hmac.new(settings.SECRET_KEY.encode(), b"hms-phone-key:" + phone.encode(), hashlib.sha256).hexdigest()[:32]


def _secret(purpose: bytes) -> bytes:
    return hmac.new(settings.SECRET_KEY.encode(), purpose, hashlib.sha256).digest()


def _code_hash(challenge_id: uuid.UUID, code: str) -> str:
    return hmac.new(_secret(b"hms-otp-hash-v1"), f"{challenge_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _encrypt(challenge_id: uuid.UUID, code: str) -> str:
    nonce = os.urandom(12)
    sealed = AESGCM(_secret(b"hms-otp-seal-v1")).encrypt(nonce, code.encode(), challenge_id.bytes)
    return base64.b64encode(nonce + sealed).decode()


def decrypt_code(challenge: PatientOtpChallenge) -> str:
    raw = base64.b64decode(challenge.code_ciphertext or "")
    return AESGCM(_secret(b"hms-otp-seal-v1")).decrypt(raw[:12], raw[12:], challenge.id.bytes).decode()


def create_challenge(session: AsyncSession, phone: str) -> PatientOtpChallenge:
    """Add a challenge and its outbox event to ``session`` (caller commits)."""
    code = "".join(secrets.choice("0123456789") for _ in range(settings.OTP_LENGTH))
    challenge_id = uuid.uuid4()
    challenge = PatientOtpChallenge(
        id=challenge_id, phone=phone, code_hash=_code_hash(challenge_id, code),
        code_ciphertext=_encrypt(challenge_id, code), attempts=0,
        expires_at=_now() + timedelta(seconds=settings.OTP_TTL_SECONDS), created_at=_now(),
    )
    session.add(challenge)
    emit_event(session, OTP_REQUESTED, ("patient_otp", challenge_id), {"challenge_id": challenge_id})
    return challenge


async def check_code(session: AsyncSession, challenge_id: uuid.UUID, code: str) -> PatientOtpChallenge:
    """Verify ``code`` (row-locked); counts failed attempts. Raises PatientAuthError (caller commits)."""
    challenge = await session.get(PatientOtpChallenge, challenge_id, with_for_update=True)
    invalid = PatientAuthError("Invalid or expired code")
    if challenge is None or challenge.verified_at is not None or challenge.expires_at <= _now():
        raise invalid
    if challenge.attempts >= settings.OTP_MAX_VERIFY_ATTEMPTS:
        raise invalid
    if not hmac.compare_digest(challenge.code_hash, _code_hash(challenge.id, (code or "").strip())):
        challenge.attempts += 1
        raise invalid
    challenge.verified_at = _now()
    challenge.code_ciphertext = None
    return challenge


async def patients_for_phone(session: AsyncSession, phone: str) -> list[Patient]:
    digits = func.right(func.regexp_replace(Patient.phone, "[^0-9]", "", "g"), 10)
    rows = await session.execute(select(Patient).where(digits == phone).order_by(Patient.created_at, Patient.id))
    return list(rows.scalars())


@dataclass
class IssuedTokens:
    access_token: str
    refresh_token: str
    expires_in: int
    patients: list[Patient]


async def _issue(session: AsyncSession, tenant: Tenant, patient_session: PatientSession) -> IssuedTokens:
    patients = await patients_for_phone(session, patient_session.phone)
    claims: dict[str, Any] = {
        "role": "patient",
        "tenant_id": str(tenant.id),
        "tenant_schema": tenant.schema_name,
        "patient_ids": [str(p.id) for p in patients],
    }
    access, _ = encode_client_token(PATIENT, str(patient_session.id), "access",
                                    timedelta(minutes=settings.PATIENT_ACCESS_TOKEN_MINUTES), claims)
    refresh, jti = encode_client_token(PATIENT, str(patient_session.id), "refresh",
                                       patient_session.expires_at - _now(),
                                       {"tenant_id": str(tenant.id), "tenant_schema": tenant.schema_name})
    patient_session.refresh_jti = jti
    return IssuedTokens(access, refresh, settings.PATIENT_ACCESS_TOKEN_MINUTES * 60, patients)


async def start_session(session: AsyncSession, tenant: Tenant, phone: str) -> IssuedTokens:
    patient_session = PatientSession(id=uuid.uuid4(), phone=phone, refresh_jti="",
                                     expires_at=_now() + timedelta(days=settings.PATIENT_REFRESH_TOKEN_DAYS),
                                     created_at=_now())
    session.add(patient_session)
    return await _issue(session, tenant, patient_session)


async def _session_from_refresh(session: AsyncSession, tenant: Tenant, refresh_token: str) -> PatientSession:
    invalid = PatientAuthError("Invalid refresh token")
    try:
        payload = decode_client_token(PATIENT, refresh_token, "refresh")
        session_id = uuid.UUID(str(payload["sub"]))
    except (ClientTokenError, KeyError, ValueError):
        raise invalid from None
    if payload.get("tenant_id") != str(tenant.id):
        raise invalid
    patient_session = await session.get(PatientSession, session_id, with_for_update=True)
    if patient_session is None or patient_session.revoked_at is not None or patient_session.expires_at <= _now():
        raise invalid
    if not hmac.compare_digest(patient_session.refresh_jti, str(payload.get("jti", ""))):
        patient_session.revoked_at = _now()      # an old refresh token was replayed: end the session
        raise invalid
    return patient_session


async def refresh_session(session: AsyncSession, tenant: Tenant, refresh_token: str) -> IssuedTokens:
    patient_session = await _session_from_refresh(session, tenant, refresh_token)
    patient_session.last_refreshed_at = _now()
    return await _issue(session, tenant, patient_session)


async def revoke_session(session: AsyncSession, tenant: Tenant, refresh_token: str) -> None:
    try:
        patient_session = await _session_from_refresh(session, tenant, refresh_token)
    except PatientAuthError:
        return
    patient_session.revoked_at = _now()


async def active_session(session: AsyncSession, session_id: uuid.UUID) -> Optional[PatientSession]:
    patient_session = await session.get(PatientSession, session_id)
    if patient_session is None or patient_session.revoked_at is not None or patient_session.expires_at <= _now():
        return None
    return patient_session
